from __future__ import annotations

import concurrent.futures
import os
import threading
from typing import TYPE_CHECKING, Iterable, Optional

from manga_translator.utils.path_manager import (
    find_json_path,
    find_work_image_path,
    resolve_original_image_path,
)
from PyQt6.QtWidgets import QApplication
from qfluentwidgets import Dialog, PushButton

from services import get_render_parameter_service

from .document_load_worker import DocumentLoadWorker
from .document_state import DocumentLoadFailure, DocumentSnapshot

if TYPE_CHECKING:
    from .editor_controller import EditorController


class EditorControllerDocumentService:
    """文档加载/清理流程。"""

    def __init__(self, controller: "EditorController"):
        self.controller = controller

        # 常驻单 worker 线程池：max_workers=1 保证加载请求严格按提交顺序执行。
        # 不随 clear_editor_state 销毁——每次切图重建线程池会打破"单 worker
        # 按序"的前提，导致旧图结果晚于新图到达（画面与选中文件错位）。
        self._load_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="editor-doc-load"
        )
        self._prefetch_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="editor-prefetch"
        )
        self._aux_load_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=DocumentLoadWorker.AUX_WORKERS,
            thread_name_prefix="editor-doc-aux",
        )
        # 加载代号：每次作废在途加载时 +1；结果只有携带当前代号才会被应用
        self._load_generation = 0
        self._active_load_future: Optional[concurrent.futures.Future] = None
        self._active_prefetch_future: Optional[concurrent.futures.Future] = None
        self._prefetch_generation = 0
        self._prefetch_lock = threading.RLock()
        self._prefetched_documents: dict[str, DocumentSnapshot] = {}
        self._prefetch_key_versions: dict[str, int] = {}
        self._prefetched_document_versions: dict[str, int] = {}
        self._desired_prefetch_keys: set[str] = set()
        self._loading_source_path: Optional[str] = None
        self._is_shutdown = False
        self._pending_prefetch_paths: list[str] = []
        self._pending_auto_export = False
        self._external_conflict_paths: set[str] = set()

    @property
    def model(self):
        return self.controller.model

    @property
    def view(self):
        return self.controller.view

    @property
    def logger(self):
        return self.controller.logger

    @property
    def async_service(self):
        return self.controller.async_service

    @property
    def history_service(self):
        return self.controller.history_service

    @property
    def resource_manager(self):
        return self.controller.resource_manager

    @property
    def file_service(self):
        return self.controller.file_service

    def clear_editor_state(self, release_image_cache: bool = False) -> None:
        loading_toast = getattr(self.controller, "_loading_toast", None)
        if loading_toast is not None:
            try:
                loading_toast.close()
            except Exception:
                pass
            self.controller._loading_toast = None

        # Invalidate the load identity before touching presentation state so a
        # completion racing with this switch can never be installed.
        self._cancel_pending_load()
        self._loading_source_path = None
        self._pending_auto_export = False
        conflict_paths = getattr(self, "_external_conflict_paths", None)
        if conflict_paths:
            try:
                current_source = self.model.get_source_image_path()
            except AttributeError:
                current_source = None
            if current_source:
                conflict_paths.discard(os.path.normcase(os.path.realpath(current_source)))
        self.model.clear_document()

        # Only cancellable editor work lives in AsyncService. Export jobs use a
        # dedicated queue and intentionally survive document switches.
        self.async_service.cancel_all_tasks()

        self.resource_manager.unload_image(release_from_cache=release_image_cache)
        toolbar = self.controller.get_toolbar()
        if toolbar is not None:
            toolbar.set_export_enabled(False)

        self.history_service.clear()
        self.history_service.mark_clean()
        self.controller._update_undo_redo_buttons()

        self.controller._log_memory_snapshot("after-clear-editor-state")

        # Normal page switches retain the rebuildable image LRU. Explicit
        # release paths already evict the current resource via unload_image.
        render_parameter_service = get_render_parameter_service()
        render_parameter_service.clear_cache()

        if release_image_cache:
            self._cancel_pending_prefetch()
            self._clear_prefetched_documents()

        self.logger.debug("Editor state cleared and memory released")

    def _cancel_pending_load(self) -> int:
        """作废所有在途加载请求，返回新的当前代号。

        已在执行的任务无法中断，靠代号校验在完成时丢弃其结果。"""
        self._load_generation += 1
        future = self._active_load_future
        if future is not None:
            future.cancel()
            self._active_load_future = None
        return self._load_generation

    def _cancel_pending_prefetch(self) -> int:
        self._prefetch_generation += 1
        future = self._active_prefetch_future
        if future is not None:
            future.cancel()
            self._active_prefetch_future = None
        return self._prefetch_generation

    @staticmethod
    def _prefetch_key(image_path: str) -> str:
        return os.path.normcase(os.path.abspath(os.path.normpath(image_path)))

    def _ensure_prefetch_version_maps(
        self,
    ) -> tuple[dict[str, int], dict[str, int]]:
        """确保单页预取版本映射字典已初始化并返回。"""
        key_versions = getattr(self, "_prefetch_key_versions", None)
        if key_versions is None:
            key_versions = {}
            self._prefetch_key_versions = key_versions
        doc_versions = getattr(self, "_prefetched_document_versions", None)
        if doc_versions is None:
            doc_versions = {}
            self._prefetched_document_versions = doc_versions
        return key_versions, doc_versions

    def _take_prefetched_document(
        self,
        image_path: str,
    ) -> Optional[DocumentSnapshot]:
        key = self._prefetch_key(image_path)
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            snapshot = self._prefetched_documents.pop(key, None)
            doc_version = doc_versions.pop(key, None)
            if snapshot is None:
                return None
            current_version = key_versions.get(key, 0)
            if doc_version is not None and doc_version != current_version:
                return None
            return snapshot

    def _clear_prefetched_documents(self) -> None:
        with self._prefetch_lock:
            _key_versions, doc_versions = self._ensure_prefetch_version_maps()
            self._prefetched_documents.clear()
            doc_versions.clear()
            self._desired_prefetch_keys.clear()

    def invalidate_prefetched_document(self, source_path: str) -> None:
        """驱逐单页预取快照并递增版本号，防止在途旧预取覆盖最新保存结果。"""
        if not source_path:
            return
        key = self._prefetch_key(source_path)
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            key_versions[key] = key_versions.get(key, 0) + 1
            self._prefetched_documents.pop(key, None)
            doc_versions.pop(key, None)

    def invalidate_all_prefetched_documents(self) -> None:
        """作废全部在途与已缓存的邻页预取快照，防止批量写盘后切图读到旧工程。"""
        if self._is_shutdown:
            return
        self._cancel_pending_prefetch()
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            for key in set(self._prefetched_documents) | set(self._desired_prefetch_keys):
                key_versions[key] = key_versions.get(key, 0) + 1
            self._prefetched_documents.clear()
            doc_versions.clear()
            self._desired_prefetch_keys.clear()

    def clear_pending_auto_export(self) -> None:
        """清除当前文档的待重试自动导出状态（例如手动导出成功提交后）。"""
        self._pending_auto_export = False

    def shutdown(self) -> None:
        """退出清理：取消挂起任务并关闭常驻线程池。

        wait=False + cancel_futures=True，避免 concurrent.futures 的 atexit
        钩子 join 未关闭的线程池卡住进程退出。"""
        if self._is_shutdown:
            return
        self._is_shutdown = True
        self._cancel_pending_load()
        self._cancel_pending_prefetch()
        self._clear_prefetched_documents()
        for executor in (
            self._load_executor,
            self._prefetch_executor,
            self._aux_load_executor,
        ):
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def find_source_from_translation_map(self, image_path: str) -> Optional[str]:
        try:
            import json

            norm_path = os.path.normpath(image_path)
            output_dir = os.path.dirname(norm_path)
            map_path = os.path.join(output_dir, "translation_map.json")
            if not os.path.exists(map_path):
                return None

            with open(map_path, "r", encoding="utf-8") as f:
                translation_map = json.load(f)

            source_path = translation_map.get(norm_path)
            if source_path and os.path.exists(source_path):
                return os.path.normpath(source_path)
        except Exception as e:
            self.logger.error(f"Error reading translation map for {image_path}: {e}")
        return None

    def resolve_editor_image_paths(self, image_path: str) -> tuple[str, str]:
        source_path = self.find_source_from_translation_map(image_path)
        if not source_path:
            source_path = resolve_original_image_path(image_path)

        work_image_path = find_work_image_path(source_path)
        if work_image_path and self._is_editor_base_stale(source_path):
            self._delete_stale_editor_base(work_image_path)
            work_image_path = None

        display_image_path = work_image_path or source_path
        return os.path.normpath(source_path), os.path.normpath(display_image_path)

    def _is_editor_base_stale(self, source_path: str) -> bool:
        """editor_base 只在最近一次运行真的做了超分或上色时才有意义；
        否则视为过期残留，避免编辑器加载到与当前 JSON 不匹配的旧底图。"""
        import json as _json

        json_path = find_json_path(source_path)
        if not json_path:
            # 没有 JSON 可参考 → 无法证明 editor_base 有效，按过期处理
            return True
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = _json.load(f)
        except Exception as e:
            self.logger.warning(
                f"Failed to read JSON for editor_base staleness check: {e}"
            )
            return False

        image_data = None
        if isinstance(data, dict):
            key = os.path.abspath(source_path)
            image_data = data.get(key)
            if image_data is None and data:
                image_data = next(iter(data.values()))
        if not isinstance(image_data, dict):
            return True

        has_upscale = bool(image_data.get("upscale_ratio"))
        colorizer = image_data.get("colorizer")
        has_colorizer = bool(colorizer) and str(colorizer).lower() != "none"
        return not (has_upscale or has_colorizer)

    def _delete_stale_editor_base(self, work_image_path: str) -> None:
        try:
            os.remove(work_image_path)
            self.logger.info(f"Removed stale editor_base image: {work_image_path}")
        except FileNotFoundError:
            pass
        except Exception as e:
            self.logger.warning(
                f"Failed to remove stale editor_base image {work_image_path}: {e}"
            )

    def load_image_and_regions(
        self,
        image_path: str,
        *,
        prefetch_paths: list[str] | None = None,
    ) -> None:
        if self._is_shutdown:
            return
        self._pending_prefetch_paths = list(prefetch_paths or [])
        self.controller.commit_pending_edits()
        has_unsaved = self.controller.export_service.has_unsaved_changes()
        pending_auto_export = bool(getattr(self, "_pending_auto_export", False))
        conflict_paths = getattr(self, "_external_conflict_paths", None)
        conflict_key: Optional[str] = None
        if conflict_paths:
            try:
                current_source = self.model.get_source_image_path()
            except AttributeError:
                current_source = None
            if current_source:
                conflict_key = os.path.normcase(os.path.realpath(current_source))
        has_external_conflict = bool(
            conflict_key and conflict_paths and conflict_key in conflict_paths
        )
        if has_external_conflict and (has_unsaved or pending_auto_export):
            # 磁盘工程已被批量操作改写且用户先前拒绝重载：禁止静默自动保存/自动导出覆盖磁盘结果。
            action = self._ask_unsaved_action()
            if action == "cancel":
                return
            if action == "save" and not self.controller.save_editor_state():
                self.logger.warning("Save request failed; image switch aborted")
                return
            self._pending_auto_export = False
            conflict_paths.discard(conflict_key)
        elif has_external_conflict:
            conflict_paths.discard(conflict_key)
        elif has_unsaved or pending_auto_export:
            auto_export = self._auto_export_on_switch_enabled()
            auto_save = self._auto_save_on_switch_enabled()
            if has_unsaved and auto_save and not self.controller.save_editor_state():
                self.logger.warning("Auto-save rejected; image switch aborted")
                return
            if auto_export:
                if self.controller.export_image(automatic=True) is None:
                    self._pending_auto_export = True
                    self.logger.warning("Auto-export rejected; image switch aborted")
                    return
                self._pending_auto_export = False
            else:
                self._pending_auto_export = False
            if (
                has_unsaved
                and not auto_export
                and not auto_save
                and not self._suppress_unsaved_warning_enabled()
            ):
                action = self._ask_unsaved_action()
                if action == "cancel":
                    return
                if action == "save" and not self.controller.save_editor_state():
                    self.logger.warning("Save request failed; image switch aborted")
                    return
        self.do_load_image(image_path)

    def current_or_loading_image_path(self) -> Optional[str]:
        """返回当前已加载或正在后台加载的源图路径，供批量改盘冲突检测使用。"""
        if self._is_shutdown:
            return None
        return self._loading_source_path or self.model.get_source_image_path()

    def has_unsaved_editor_changes(self) -> bool:
        """提交挂起的视图草稿后检查当前编辑器工程是否有未保存修改。"""
        if self._is_shutdown:
            return False
        self.controller.commit_pending_edits()
        return bool(self.controller.export_service.has_unsaved_changes())

    def editor_edit_token(self) -> tuple[int, int]:
        """提交挂起草稿后返回当前文档与编辑历史版本令牌，用来绑定丢弃确认。"""
        if self._is_shutdown:
            return (self._load_generation, 0)
        self.controller.commit_pending_edits()
        return (self._load_generation, self.history_service.current_revision())

    def mark_external_project_conflict(self, image_path: str) -> None:
        """标记某页磁盘工程已被外部批量改写且用户暂未重载，阻止切图静默回写。"""
        if self._is_shutdown or not image_path:
            return
        conflict_paths = getattr(self, "_external_conflict_paths", None)
        if conflict_paths is None:
            conflict_paths = set()
            self._external_conflict_paths = conflict_paths
        conflict_paths.add(os.path.normcase(os.path.realpath(image_path)))

    def reload_image_from_disk(self, image_path: str) -> None:
        """不先回写旧内存快照，驱逐过时预取后直接从磁盘重载最新工程。"""
        if self._is_shutdown:
            return
        self._pending_prefetch_paths = []
        conflict_paths = getattr(self, "_external_conflict_paths", None)
        current = self.model.get_source_image_path()
        if current:
            if conflict_paths:
                conflict_paths.discard(os.path.normcase(os.path.realpath(current)))
            self.invalidate_prefetched_document(current)
        if conflict_paths and image_path:
            conflict_paths.discard(os.path.normcase(os.path.realpath(image_path)))
        self.invalidate_prefetched_document(image_path)
        self.do_load_image(image_path)

    def _auto_export_on_switch_enabled(self) -> bool:
        try:
            config = self.controller.config_service.get_config()
            return bool(
                getattr(
                    getattr(config, "app", None), "editor_auto_export_on_switch", True
                )
            )
        except Exception:
            return True

    def _auto_save_on_switch_enabled(self) -> bool:
        try:
            config = self.controller.config_service.get_config()
            return bool(
                getattr(
                    getattr(config, "app", None), "editor_auto_save_on_switch", True
                )
            )
        except Exception:
            return True

    def _suppress_unsaved_warning_enabled(self) -> bool:
        try:
            config = self.controller.config_service.get_config()
            return bool(
                getattr(
                    getattr(config, "app", None),
                    "editor_suppress_unsaved_warning",
                    False,
                )
            )
        except Exception:
            return False

    def _ask_unsaved_action(self) -> str:
        """弹未保存编辑对话框，返回 save/discard/cancel。"""
        dialog_parent = (
            self.view if self.view is not None else QApplication.activeWindow()
        )
        dialog = Dialog(
            "未保存的编辑",
            "当前图片有未保存的编辑\n\n保存工程数据后再切换图片。",
            dialog_parent,
        )
        dialog.setTitleBarVisible(True)
        dialog.yesButton.setText("保存")
        dialog.cancelButton.setText("取消")
        discard_button = PushButton("不保存", dialog.buttonGroup)
        dialog.buttonLayout.insertWidget(1, discard_button, 1)
        selected_action = {"value": "save"}
        discard_button.clicked.connect(lambda: selected_action.update(value="discard"))
        discard_button.clicked.connect(dialog.accept)
        dialog.setFixedSize(max(dialog.width(), 460), max(dialog.height(), 220))
        if dialog.exec() != Dialog.DialogCode.Accepted:
            return "cancel"
        return selected_action["value"]

    def do_load_image(self, image_path: str) -> None:
        if self._is_shutdown:
            return

        # A document switch is a hard presentation boundary: invalidate the
        # old identity and remove both source/inpaint layers before loading.
        self.clear_editor_state()
        self._loading_source_path = image_path

        toast_manager = self.controller.get_toast_manager()
        if toast_manager is not None:
            self.controller._loading_toast = toast_manager.show_info(
                "正在加载...", duration=0
            )

        generation = self._load_generation
        prefetched = self._take_prefetched_document(image_path)
        if prefetched is not None and prefetched.display_image_path:
            try:
                self.resource_manager.activate_prefetched_image(
                    prefetched.display_image_path,
                    prefetched.image,
                    qimage=prefetched.source_qimage,
                )
            except Exception as error:
                self.logger.debug(
                    "Discarding unusable prefetched document %s: %s",
                    image_path,
                    error,
                )
            else:
                self.controller._load_result_ready.emit((generation, prefetched))
                return

        def on_load_complete(future):
            if future.cancelled():
                return
            try:
                result = future.result()
            except Exception as e:
                self.logger.error(f"Load failed: {e}", exc_info=True)
                result = DocumentLoadFailure(str(e))
            # 工作线程侧先粗筛，避免给主线程发注定作废的信号；
            # 权威校验在主线程 apply_load_result 里再做一次
            if generation != self._load_generation:
                self.logger.debug("Discarding stale load result for %s", image_path)
                return
            self.controller._load_result_ready.emit((generation, result))

        worker = DocumentLoadWorker(self, image_path, self._aux_load_executor)
        future = self._load_executor.submit(worker.load)
        self._active_load_future = future
        future.add_done_callback(on_load_complete)

    def apply_load_result(self, payload: object) -> None:
        # 载荷为 (generation, result)：主线程权威校验"仍是当前代"，
        # 过期结果（快速翻页时旧图晚到）直接丢弃，防止画面与选中文件错位
        if not isinstance(payload, tuple) or len(payload) != 2:
            self.logger.warning("Ignoring untagged editor load result")
            return
        generation, result = payload

        if generation != self._load_generation:
            self.logger.debug(
                "Ignoring stale load result (generation %s, current %s)",
                generation,
                self._load_generation,
            )
            return

        if self._active_load_future is not None and self._active_load_future.done():
            self._active_load_future = None
        self._loading_source_path = None

        if isinstance(result, DocumentLoadFailure):
            self.handle_load_error(result.error)
            return
        if isinstance(result, DocumentSnapshot):
            self.apply_loaded_data_to_model(result)
            return
        self.handle_load_error("Unsupported load result")

    def apply_loaded_data_to_model(self, snapshot: DocumentSnapshot) -> None:
        loading_toast = getattr(self.controller, "_loading_toast", None)
        if loading_toast is not None:
            loading_toast.close()
            self.controller._loading_toast = None

        toolbar = self.controller.get_toolbar()
        if toolbar is not None:
            toolbar.set_export_enabled(True)

        if snapshot.regions:
            render_parameter_service = get_render_parameter_service()
            for index, region_data in enumerate(snapshot.regions):
                render_parameter_service.import_parameters_from_json(index, region_data)

        self.model.apply_document_snapshot(snapshot)
        self.controller.inpaint_service.ensure_current_mask_inpaint()

        self.resource_manager.release_image_cache_except_current()

        prefetch_paths = self._pending_prefetch_paths
        self._pending_prefetch_paths = []
        self.prefetch_images(prefetch_paths)
        self.controller._log_memory_snapshot("after-apply-loaded-document")

    def prefetch_images(self, image_paths: list[str]) -> None:
        """后台加载邻页完整文档快照，切图时直接安装。"""
        if self._is_shutdown:
            return

        ordered: list[tuple[str, str]] = []
        seen: set[str] = set()
        for path in image_paths:
            if not path:
                continue
            key = self._prefetch_key(path)
            if key in seen:
                continue
            seen.add(key)
            ordered.append((key, path))

        generation = self._cancel_pending_prefetch()
        with self._prefetch_lock:
            _key_versions, doc_versions = self._ensure_prefetch_version_maps()
            self._desired_prefetch_keys = {key for key, _ in ordered}
            self._prefetched_documents = {
                key: snapshot
                for key, snapshot in self._prefetched_documents.items()
                if key in self._desired_prefetch_keys
            }
            for stale_key in list(doc_versions):
                if stale_key not in self._desired_prefetch_keys:
                    doc_versions.pop(stale_key, None)
        if not ordered:
            return

        self._active_prefetch_future = self._prefetch_executor.submit(
            self._prefetch_documents_worker,
            ordered,
            generation,
        )

    def _prefetch_documents_worker(
        self,
        documents: list[tuple[str, str]],
        generation: int,
        *,
        force: bool = False,
    ) -> None:
        for key, image_path in documents:
            if self._is_shutdown or generation != self._prefetch_generation:
                return
            with self._prefetch_lock:
                key_versions, doc_versions = self._ensure_prefetch_version_maps()
                key_version = key_versions.get(key, 0)
                if force:
                    self._prefetched_documents.pop(key, None)
                    doc_versions.pop(key, None)
                elif (
                    key in self._prefetched_documents
                    and doc_versions.get(key, key_version) == key_version
                ):
                    continue
            result = DocumentLoadWorker(
                self,
                image_path,
                self._aux_load_executor,
                prefetch=True,
            ).load()
            if not isinstance(result, DocumentSnapshot):
                self.logger.debug(
                    "Editor document prefetch skipped for %s: %s",
                    image_path,
                    getattr(result, "error", "unsupported result"),
                )
                continue
            if self._is_shutdown or generation != self._prefetch_generation:
                return
            with self._prefetch_lock:
                key_versions, doc_versions = self._ensure_prefetch_version_maps()
                if (
                    key in self._desired_prefetch_keys
                    and key_versions.get(key, 0) == key_version
                ):
                    self._prefetched_documents[key] = result
                    doc_versions[key] = key_version

    def invalidate_prefetched_if_present(self, source_paths: Iterable[str]) -> None:
        """作废已存在于预取缓存/目标集合中的条目，不触发重预取或当前页重载。"""
        if self._is_shutdown or not source_paths:
            return
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            desired = self._desired_prefetch_keys
            prefetched = self._prefetched_documents
            if not prefetched and not desired and not key_versions:
                return
            for source_path in source_paths:
                if not source_path:
                    continue
                key = self._prefetch_key(source_path)
                if key in prefetched or key in desired or key in key_versions:
                    key_versions[key] = key_versions.get(key, 0) + 1
                    prefetched.pop(key, None)
                    doc_versions.pop(key, None)

    def on_files_translated(self, source_paths: Iterable[str]) -> None:
        """批量驱逐受影响的邻页预取缓存，并在安全条件下最多重载一次当前页。"""
        if self._is_shutdown or not source_paths:
            return
        current_source = self.model.get_source_image_path()
        loading_source = getattr(self, "_loading_source_path", None)
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            has_prefetch_state = bool(
                self._prefetched_documents
                or self._desired_prefetch_keys
                or key_versions
            )
            if not has_prefetch_state and not current_source and not loading_source:
                return

        keys_by_path: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for source_path in source_paths:
            if not source_path:
                continue
            key = self._prefetch_key(source_path)
            if key not in seen_keys:
                seen_keys.add(key)
                keys_by_path.append((key, source_path))
        if not keys_by_path:
            return

        reprefetch: list[tuple[str, str]] = []
        with self._prefetch_lock:
            key_versions, doc_versions = self._ensure_prefetch_version_maps()
            desired = self._desired_prefetch_keys
            prefetched = self._prefetched_documents
            generation = self._prefetch_generation
            for key, source_path in keys_by_path:
                if key in prefetched or key in desired or key in key_versions:
                    key_versions[key] = key_versions.get(key, 0) + 1
                    prefetched.pop(key, None)
                    doc_versions.pop(key, None)
                    if key in desired:
                        reprefetch.append((key, source_path))

        if reprefetch:
            self._prefetch_executor.submit(
                self._prefetch_documents_worker,
                reprefetch,
                generation,
                force=True,
            )

        if current_source:
            if (
                self._prefetch_key(current_source) in seen_keys
                and not self.model.get_regions()
                and not self.controller.export_service.has_unsaved_changes()
            ):
                self.do_load_image(current_source)
        elif loading_source and self._prefetch_key(loading_source) in seen_keys:
            self.do_load_image(loading_source)

    def on_file_translated(self, source_path: str) -> None:
        """当后台某张原图翻译完成并落盘时，驱逐邻页预取缓存中的旧未翻译快照，并在安全条件下自动重载当前页。"""
        if not source_path:
            return
        self.on_files_translated((source_path,))

    def handle_load_error(self, error_msg: str) -> None:
        loading_toast = getattr(self.controller, "_loading_toast", None)
        if loading_toast is not None:
            loading_toast.close()
            self.controller._loading_toast = None

        toast_manager = self.controller.get_toast_manager()
        if toast_manager is not None:
            toast_manager.show_error(f"加载失败: {error_msg}")

        self.controller._log_memory_snapshot("after-load-error")
