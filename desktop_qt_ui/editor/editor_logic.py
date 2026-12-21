import os
from typing import List

from manga_translator.image_formats import IMAGE_FILE_DIALOG_FILTER
from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QFileDialog

from editor.file_list_model import FileListModel, FileType
from services import get_config_service, get_logger
from services.file_list_data_service import (
    KIND_FOLDER,
    FileCatalogSnapshot,
    FileListDataService,
    canonical_path_key,
)
from ui.secondary_pages.folder_dialog import select_folders


class EditorLogic(QObject):
    """File catalog coordination and editor document navigation."""

    PREFETCH_RADIUS = 2
    file_snapshot_changed = pyqtSignal(object)
    file_item_translated = pyqtSignal(str, object, object)
    files_items_translated = pyqtSignal(list)
    file_list_loading = pyqtSignal(str)
    file_list_error = pyqtSignal(str)

    def __init__(self, controller, parent=None, file_data_service=None):
        super().__init__(parent)
        self.controller = controller
        self.config_service = get_config_service()
        self.logger = get_logger(__name__)

        # 使用新的文件列表模型
        self.file_model = FileListModel()

        self._snapshot = FileCatalogSnapshot.empty()
        self._source_by_key: dict[str, str] = {}
        self._source_paths: list[str] = []
        self._source_keys: set[str] = set()
        self._source_folders: dict[str, str] = {}
        self._excluded_folders: set[str] = set()
        self._excluded_files: set[str] = set()
        self._pending_load_path: str | None = None
        self._load_first_after_snapshot = False
        self._owns_file_data_service = file_data_service is None
        self.file_data_service = file_data_service or FileListDataService(
            self, max_workers=1
        )
        self._file_channel = f"editor-files-{id(self)}"
        self.file_data_service.loading.connect(
            self._on_snapshot_loading,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self.file_data_service.snapshot_ready.connect(
            self._on_snapshot_ready,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self.file_data_service.error.connect(
            self._on_snapshot_error,
            type=Qt.ConnectionType.QueuedConnection,
        )

    @staticmethod
    def _path_is_within(path: str, folder: str) -> bool:
        path_key = canonical_path_key(path)
        folder_key = canonical_path_key(folder)
        try:
            return os.path.commonpath([path_key, folder_key]) == folder_key
        except ValueError:
            return False

    def _set_sources(
        self, paths: List[str], folder_keys: set[str] | None = None
    ) -> None:
        self._source_paths = []
        self._source_keys = set()
        self._source_folders = {}
        for path in paths:
            if not path:
                continue
            normalized = os.path.abspath(os.path.normpath(path))
            key = canonical_path_key(normalized)
            if key in self._source_keys:
                continue
            self._source_keys.add(key)
            self._source_paths.append(normalized)
            if folder_keys and key in folder_keys:
                self._source_folders[key] = normalized

    def _add_sources(self, paths: List[str], *, load_first: bool = False) -> None:
        source_by_key = {canonical_path_key(path): path for path in self._source_paths}
        folder_by_key = dict(self._source_folders)
        changed = False
        for path in paths:
            if not path:
                continue
            normalized = os.path.abspath(os.path.normpath(path))
            key = canonical_path_key(normalized)
            is_dir = os.path.isdir(normalized)
            folder_matches = {
                excluded
                for excluded in self._excluded_folders
                if self._path_is_within(normalized, excluded)
                or (is_dir and self._path_is_within(excluded, normalized))
            }
            file_matches = {
                excluded
                for excluded in self._excluded_files
                if excluded == key
                or (is_dir and self._path_is_within(excluded, normalized))
            }
            if folder_matches:
                self._excluded_folders.difference_update(folder_matches)
                changed = True
            if file_matches:
                self._excluded_files.difference_update(file_matches)
                changed = True
            if any(
                key != folder_key and self._path_is_within(normalized, folder)
                for folder_key, folder in folder_by_key.items()
            ):
                changed = source_by_key.pop(key, None) is not None or changed
                folder_by_key.pop(key, None)
                continue
            if is_dir:
                redundant_keys = [
                    source_key
                    for source_key, source in source_by_key.items()
                    if source_key != key and self._path_is_within(source, normalized)
                ]
                for source_key in redundant_keys:
                    source_by_key.pop(source_key, None)
                    folder_by_key.pop(source_key, None)
                folder_by_key[key] = normalized
                changed = bool(redundant_keys) or changed
            if key not in source_by_key:
                source_by_key[key] = normalized
                changed = True
        if changed:
            self._source_paths = list(source_by_key.values())
            self._source_keys = set(source_by_key)
            self._source_folders = folder_by_key
            self._load_first_after_snapshot = load_first
            self._request_snapshot()

    def _request_snapshot(self) -> None:
        self.file_data_service.request_snapshot(
            self._file_channel,
            tuple(self._source_paths),
            tuple(self._excluded_folders),
            tuple(self._excluded_files),
        )

    @pyqtSlot(str, int)
    def _on_snapshot_loading(self, channel: str, _generation: int) -> None:
        if channel == self._file_channel:
            self.file_list_loading.emit("正在加载文件列表...")

    @pyqtSlot(str, int, object)
    def _on_snapshot_ready(
        self, channel: str, _generation: int, snapshot: object
    ) -> None:
        if channel != self._file_channel:
            return
        self.apply_file_snapshot(snapshot.images_only())

    @pyqtSlot(str, int, str)
    def _on_snapshot_error(self, channel: str, _generation: int, message: str) -> None:
        if channel == self._file_channel:
            self.file_list_error.emit(message)

    def apply_file_snapshot(
        self,
        snapshot: FileCatalogSnapshot,
        *,
        excluded_folders=None,
        excluded_files=None,
    ) -> None:
        editor_snapshot = snapshot.images_only()
        self._snapshot = editor_snapshot
        self._source_by_key = {
            canonical_path_key(path): source
            for path, source in editor_snapshot.source_by_file.items()
        }
        source_keys = {canonical_path_key(path) for path in editor_snapshot.sources}
        folder_keys = {
            canonical_path_key(node.path)
            for node in editor_snapshot.roots
            if node.kind == KIND_FOLDER and canonical_path_key(node.path) in source_keys
        }
        self._set_sources(list(editor_snapshot.sources), folder_keys)
        self._excluded_folders = {
            canonical_path_key(path)
            for path in (
                editor_snapshot.excluded_folders
                if excluded_folders is None
                else excluded_folders
            )
        }
        self._excluded_files = {
            canonical_path_key(path)
            for path in (
                editor_snapshot.excluded_files
                if excluded_files is None
                else excluded_files
            )
        }
        self.file_model.replace_from_snapshot(editor_snapshot)
        self.file_snapshot_changed.emit(editor_snapshot)

        pending_path = self._pending_load_path
        self._pending_load_path = None
        if pending_path:
            resolved = self._source_by_key.get(
                canonical_path_key(pending_path),
                os.path.abspath(os.path.normpath(pending_path)),
            )
            if self.file_model.get_file_item(resolved):
                self._load_resolved_image(resolved)
        elif self._load_first_after_snapshot and self.file_model.files:
            self._load_resolved_image(self.file_model.files[0].path)
        self._load_first_after_snapshot = False

    @staticmethod
    def _same_optional_path(left: str | None, right: str | None) -> bool:
        if left == right:
            return True
        if not left or not right:
            return False
        return canonical_path_key(left) == canonical_path_key(right)

    def on_files_translated(self, infos: list[dict]) -> None:
        """批量同步已翻译状态、编辑器文件列表以及文档预取缓存。"""
        if not infos:
            return
        source_by_key = self._source_by_key
        snapshot = self._snapshot
        snapshot_has_files = bool(snapshot.files)
        file_model_has_files = bool(self.file_model.files)
        doc_refresh_sources: list[str] = []
        stale_prefetch_sources: list[str] = []
        resolved_entries: list[dict] = []
        snapshot_updates: list[tuple[str, str | None, str | None, object]] = []

        for info in infos:
            if not isinstance(info, dict):
                continue
            source_path = info.get("source_path")
            if not source_path:
                continue
            key = canonical_path_key(source_path)
            resolved_source = source_by_key.get(key)
            if resolved_source is None:
                resolved_source = os.path.abspath(os.path.normpath(source_path))
            output_path = info.get("output_path")
            json_path = info.get("json_path")
            output_check = info.get("output_check")
            is_skipped = bool(info.get("skipped", False))

            discovered_new_json = False
            if json_path and file_model_has_files:
                existing_item = self.file_model.get_file_item(resolved_source)
                if existing_item is not None and not self._same_optional_path(
                    existing_item.json_path, json_path
                ):
                    discovered_new_json = True
                self.file_model.mark_file_translated(resolved_source, json_path)

            if not is_skipped or discovered_new_json:
                doc_refresh_sources.append(resolved_source)
            else:
                stale_prefetch_sources.append(resolved_source)

            if not snapshot_has_files:
                continue

            norm_output = os.path.abspath(output_path) if output_path else None
            norm_json = os.path.abspath(json_path) if json_path else None
            node = snapshot._direct_node(resolved_source) if is_skipped else None
            already_matching = (
                is_skipped
                and node is not None
                and not node.failed
                and node.translated_count == 1
                and (not norm_output or self._same_optional_path(node.output_path, norm_output))
                and (not norm_json or self._same_optional_path(node.json_path, norm_json))
                and output_check is not None
                and node.output_check is not None
                and node.output_check.version == output_check.version
                and (not norm_output or node.output_mtime_ns == output_check.output_mtime_ns)
            )
            if not already_matching:
                snapshot_updates.append((resolved_source, output_path, json_path, output_check))
                resolved_entries.append({
                    "source_path": resolved_source,
                    "output_path": output_path,
                    "json_path": json_path,
                    "output_check": output_check,
                    "skipped": is_skipped,
                })

        if snapshot_updates:
            self._snapshot = snapshot.with_files_translated(
                snapshot_updates,
                skip_output_check=True,
            )
            self.files_items_translated.emit(resolved_entries)

        doc_service = getattr(self.controller, "document_service", None)
        if doc_service is not None:
            if doc_refresh_sources:
                if hasattr(doc_service, "on_files_translated"):
                    doc_service.on_files_translated(doc_refresh_sources)
                else:
                    for resolved_source in doc_refresh_sources:
                        doc_service.on_file_translated(resolved_source)
            if stale_prefetch_sources and hasattr(doc_service, "invalidate_prefetched_if_present"):
                doc_service.invalidate_prefetched_if_present(stale_prefetch_sources)

    def on_file_translated(
        self,
        source_path: str,
        output_path: str | None = None,
        json_path: str | None = None,
    ) -> None:
        """实时同步单张图片已翻译状态、编辑器文件列表以及文档预取缓存。"""
        if not source_path:
            return
        resolved_source = self._source_by_key.get(
            canonical_path_key(source_path),
            os.path.abspath(os.path.normpath(source_path)),
        )
        self._snapshot = self._snapshot.with_file_translated(
            resolved_source,
            json_path=json_path,
            output_path=output_path,
        )
        # A rendered image alone does not make the page an editable project.
        if json_path:
            self.file_model.mark_file_translated(resolved_source, json_path)
        self.file_item_translated.emit(resolved_source, output_path, json_path)
        if getattr(self.controller, "document_service", None) is not None:
            self.controller.document_service.on_file_translated(resolved_source)

    # --- File Management Methods ---

    def _last_open_dir(self, selected_path: str | None = None) -> str:
        """Read or persist the editor's file-dialog directory."""
        if selected_path is None:
            return self.config_service.get_config().app.last_open_dir
        if selected_path:
            self.config_service.update_config({"app": {"last_open_dir": selected_path}})
            self.config_service.save_config_file()
        return selected_path

    @pyqtSlot()
    def open_and_add_files(self):
        """Opens a file dialog to add files to the editor's list."""
        last_dir = self._last_open_dir()
        file_paths, _ = QFileDialog.getOpenFileNames(
            None, "添加文件到编辑器", last_dir, IMAGE_FILE_DIALOG_FILTER
        )
        if file_paths:
            self.add_files(file_paths)
            self._last_open_dir(os.path.dirname(file_paths[0]))

    @pyqtSlot()
    def open_and_add_folder(self):
        """Opens a dialog to select folders (supports multiple selection) and adds all containing images to the list."""
        last_dir = self._last_open_dir()

        # 使用自定义的现代化文件夹选择器
        folders = select_folders(
            parent=None,
            start_dir=last_dir,
            multi_select=True,
            config_service=self.config_service,
        )

        if folders:
            self._last_open_dir(folders[0])
            self.add_folders(folders)

    def add_files(self, files: List[str]):
        """后台添加文件，不在 GUI 线程识别 JSON 或缩略图。"""
        if not files:
            return
        self._add_sources(files, load_first=not self.file_model.files)

    def add_folders(self, folder_paths: List[str]):
        """添加目录源；完整目录树由常驻后台线程池构建。"""
        self._add_sources(folder_paths, load_first=not self.file_model.files)

    @pyqtSlot(list)
    def add_files_from_paths(self, paths: List[str]):
        """
        从拖放的路径列表中添加文件和文件夹

        Args:
            paths: 拖放的文件或文件夹路径列表
        """
        self._add_sources(paths, load_first=not self.file_model.files)

    @pyqtSlot(str)
    def remove_file(self, file_path: str):
        """从内存模型移除；后续后台重建通过 exclusion 保持删除结果。"""
        target_key = canonical_path_key(file_path)
        target_node = None
        stack = list(self._snapshot.roots)
        while stack:
            node = stack.pop()
            if canonical_path_key(node.path) == target_key:
                target_node = node
                break
            stack.extend(node.children)

        is_folder = target_node is not None and target_node.kind == KIND_FOLDER
        if target_key in self._source_keys:
            self._source_keys.remove(target_key)
            self._source_folders.pop(target_key, None)
            self._source_paths = [
                path
                for path in self._source_paths
                if canonical_path_key(path) != target_key
            ]
            covered_by_folder = any(
                target_key != folder_key and self._path_is_within(file_path, folder)
                for folder_key, folder in self._source_folders.items()
            )
            if covered_by_folder:
                if is_folder:
                    self._excluded_folders.add(target_key)
                else:
                    self._excluded_files.add(target_key)
            elif is_folder:
                self._excluded_folders = {
                    key
                    for key in self._excluded_folders
                    if not key.startswith(target_key + os.sep)
                }
                self._excluded_files = {
                    key
                    for key in self._excluded_files
                    if not key.startswith(target_key + os.sep)
                }
        elif is_folder:
            self._excluded_folders.add(target_key)
        else:
            self._excluded_files.add(target_key)

        displayed_paths: list[str] = []
        if target_node is not None:
            pending_nodes = [target_node]
            while pending_nodes:
                node = pending_nodes.pop()
                if node.kind != KIND_FOLDER:
                    displayed_paths.append(node.path)
                pending_nodes.extend(node.children)
        else:
            displayed_paths.append(file_path)

        source_paths = {
            self._source_by_key.get(
                canonical_path_key(path), os.path.abspath(os.path.normpath(path))
            )
            for path in displayed_paths
        }
        for source_path in source_paths:
            self.file_model.remove_file(source_path)
            self.controller.resource_manager.release_image_from_cache(source_path)

        cleared_current = False
        current_image_path = self.controller.model.get_source_image_path()
        if current_image_path and canonical_path_key(current_image_path) in {
            canonical_path_key(path) for path in source_paths
        }:
            self.controller.document_service.clear_editor_state(
                release_image_cache=True
            )
            cleared_current = True

        # 检查是否还有文件，如果没有了就清空画布
        if len(self.file_model.files) == 0 and not cleared_current:
            self.controller.document_service.clear_editor_state(
                release_image_cache=True
            )

    @pyqtSlot()
    def clear_list(self):
        """清空文件列表"""
        self.file_data_service.cancel(self._file_channel)
        self._source_paths.clear()
        self._source_keys.clear()
        self._source_folders.clear()
        self._excluded_folders.clear()
        self._excluded_files.clear()
        self._source_by_key.clear()
        self._snapshot = FileCatalogSnapshot.empty(self._snapshot.generation + 1)
        self.file_model.clear()
        self.file_snapshot_changed.emit(self._snapshot)

        # 先清空画布图片，这样后台任务会检测到图片为None而提前返回
        # 然后清空编辑器状态（包括取消后台任务）
        self.controller.document_service.clear_editor_state(release_image_cache=True)

    # --- Image Loading Methods ---

    def _adjacent_image_paths(self, resolved_path: str) -> List[str]:
        norm_current = os.path.normcase(os.path.normpath(resolved_path))
        file_paths = [item.path for item in self.file_model.files]
        norm_paths = [os.path.normcase(os.path.normpath(path)) for path in file_paths]
        if norm_current not in norm_paths:
            return []

        index = norm_paths.index(norm_current)
        adjacent = []
        for distance in range(1, self.PREFETCH_RADIUS + 1):
            for next_index in (index + distance, index - distance):
                if 0 <= next_index < len(file_paths):
                    adjacent.append(file_paths[next_index])
        return adjacent

    @pyqtSlot(str)
    def load_image_into_editor(self, file_path: str):
        """
        加载图片到编辑器（统一接口）
        """
        resolved_path = self._source_by_key.get(canonical_path_key(file_path))
        if resolved_path is None and self.file_model.get_file_item(file_path):
            resolved_path = os.path.abspath(os.path.normpath(file_path))

        if resolved_path is None:
            self._pending_load_path = file_path
            previous_keys = set(self._source_keys)
            self._add_sources([file_path])
            if previous_keys == self._source_keys:
                self._request_snapshot()
            return

        self._load_resolved_image(resolved_path)

    def _load_resolved_image(self, resolved_path: str) -> None:
        resolved_path = os.path.abspath(os.path.normpath(resolved_path))

        # 获取文件项
        if not FileListModel.is_supported_image_file(resolved_path):
            self.logger.warning(f"Unsupported editor file type; ignored: {resolved_path}")
            return

        file_item = self.file_model.get_file_item(resolved_path)
        if not file_item:
            self.logger.error(f"Cannot identify file: {resolved_path}")
            return

        if file_item.file_type == FileType.UNTRANSLATED:
            self.logger.warning(f"Untranslated image: {resolved_path}")

        self.controller.document_service.load_image_and_regions(
            resolved_path,
            prefetch_paths=self._adjacent_image_paths(resolved_path),
        )

    def shutdown(self) -> None:
        self.file_data_service.cancel(self._file_channel)
        if self._owns_file_data_service:
            self.file_data_service.shutdown()
