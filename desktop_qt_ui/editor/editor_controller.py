import copy
import os
import weakref
from dataclasses import dataclass
from typing import Optional

import numpy as np
from PIL import Image
from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from editor.commands import _NO_MASK_CHANGE, MoveRegionCommand, UpdateRegionCommand
from editor.geometry_commit_pipeline import build_rotate_region_data
from editor.region_geometry_state import RegionGeometryState, is_quad_like
from services import (
    get_async_service,
    get_config_service,
    get_file_service,
    get_history_service,
    get_i18n_manager,
    get_logger,
    get_ocr_service,
    get_render_parameter_service,
    get_resource_manager,
    get_translation_service,
)

from .controller_document_service import EditorControllerDocumentService
from .controller_export_service import (
    EditorControllerExportService,
    ExportOutcome,
)
from .controller_inpaint_service import EditorControllerInpaintService
from .editor_model import EditorModel
from .image_utils import image_like_to_display_array
from .render_text_value import has_renderable_text, render_text_value_from_region

_UNSET = object()

# 活跃控制器弱引用注册表：退出路径（app_logic.shutdown）需要在不持有
# 编辑器引用的情况下找到控制器做线程池清理；弱引用避免延长其生命周期。
_ACTIVE_CONTROLLERS: "weakref.WeakSet" = weakref.WeakSet()


def get_active_editor_controllers() -> list:
    """返回当前仍存活的 EditorController 实例列表（供退出清理使用）。"""
    return list(_ACTIVE_CONTROLLERS)


@dataclass(slots=True)
class _AsyncRegionUpdateRequest:
    """后台 OCR/翻译结果回主线程落库的请求。

    updates 保存稳定 region_id，而不是 index。index 只能在主线程真正写入前解析。
    """

    field_name: str
    updates: list[tuple[Optional[int], str]]
    task_kind: str
    error_count: int = 0
    document_id: Optional[int] = None


# 改变这些字段会影响字号反算的文字像素尺寸，需要同步刷新白框：
# 锚定正文中心，把宽高更新为完整绘制尺寸 calc_box_from_font(新参数) 的结果。
_FONT_AFFECTING_FIELDS = frozenset(
    {
        "translation",
        "translation_rich",
        "text",
        "font_size",
        "font_family",
        "letter_spacing",
        "line_spacing",
        "direction",
        "stroke_width",
        "disable_font_border",
    }
)

_STYLE_PATCH_FIELDS = frozenset(
    {
        "font_size",
        "font_family",
        "font_color",
        "stroke_color",
        "stroke_width",
        "line_spacing",
        "letter_spacing",
        "angle",
        "alignment",
        "direction",
    }
)


def _sync_white_frame_size_for_font_change(
    region_data: dict,
    old_region_data: Optional[dict],
    render_params,
    old_render_params,
) -> None:
    """字体/译文/描边/字间距等属性改变后，把白框尺寸同步成字号反算尺寸。

    白框仍是渲染框（含注音等框外装饰）；锚定的是正文中心：
    新框正中心 = (旧框正中心 + 旧正文差值) − 新正文差值，
    差值 = calc_box_from_font 返回的正文中心 − 渲染框正中心（框内坐标）。
    纯文本前后差值均为零，行为与"保持框中心"完全一致；富文本增删注音
    时正文本体钉住不动，渲染框向装饰一侧扩缩。
    标记 has_custom_white_frame=True 让其优先于 render_box 主导渲染中心。
    """
    try:
        # 透视白框由用户手工定义；字体变化时按字号比例缩放四边形而不是
        # 换成矩形，这样 Ctrl+滚轮/字号修改也能调整透视文本框的大小。
        # 没有自定义白框四边形时，渲染框四边形同样按比例缩放。
        quad_key = None
        bbox_key = None
        if is_quad_like(region_data.get("white_frame_quad_local")):
            quad_key = "white_frame_quad_local"
            bbox_key = "white_frame_rect_local"
        elif is_quad_like(region_data.get("render_box_quad_local")):
            quad_key = "render_box_quad_local"
            bbox_key = "render_box_rect_local"
        if quad_key is not None:
            old_font = int(
                (old_region_data or {}).get("font_size")
                or getattr(old_render_params, "font_size", 0)
                or 0
            )
            new_font = int(
                region_data.get("font_size")
                or getattr(render_params, "font_size", 0)
                or 0
            )
            if old_font > 0 and new_font > 0 and old_font != new_font:
                scale = float(new_font) / float(old_font)
                quad = region_data[quad_key]
                center_x = sum(float(point[0]) for point in quad[:4]) / 4.0
                center_y = sum(float(point[1]) for point in quad[:4]) / 4.0
                scaled = [
                    [
                        center_x + (float(point[0]) - center_x) * scale,
                        center_y + (float(point[1]) - center_y) * scale,
                    ]
                    for point in quad[:4]
                ]
                region_data[quad_key] = scaled
                xs = [point[0] for point in scaled]
                ys = [point[1] for point in scaled]
                region_data[bbox_key] = [
                    min(xs),
                    min(ys),
                    max(xs),
                    max(ys),
                ]
            return

        from manga_translator.rendering import calc_box_from_font
        from editor.text_renderer_backend import strip_blur_from_document

        def _box_metrics(data: dict, params):
            """返回 (框宽, 框高, 正文差值)；文本/字号无效时返回 None。"""
            font_size = int(
                data.get("font_size") or getattr(params, "font_size", 0) or 0
            )
            value = render_text_value_from_region(data)
            if font_size <= 0 or not has_renderable_text(value):
                return None
            # 模糊羽化只扩展底层透明画布，编辑器白框锁定在未模糊正文尺寸。
            measure_value = strip_blur_from_document(value) or value
            direction = data.get("direction") or getattr(params, "direction", "h")
            is_horizontal = direction in ("h", "horizontal", "hr")
            line_spacing = float(getattr(params, "line_spacing", 1.0) or 1.0)
            letter_spacing = float(getattr(params, "letter_spacing", 1.0) or 1.0)
            w, h, _, (body_x, body_y) = calc_box_from_font(
                font_size,
                measure_value,
                is_horizontal,
                line_spacing,
                None,
                None,
                center=None,
                angle=0,
                letter_spacing=letter_spacing,
                stroke_width=params.effective_stroke_width,
            )
            if w <= 0 or h <= 0:
                return None
            return (
                float(w),
                float(h),
                (float(body_x) - w / 2.0, float(body_y) - h / 2.0),
            )

        new_metrics = _box_metrics(region_data, render_params)
        if new_metrics is None:
            return
        w, h, new_delta = new_metrics

        wf = region_data.get("white_frame_rect_local")
        if isinstance(wf, (list, tuple)) and len(wf) == 4:
            local_cx = (float(wf[0]) + float(wf[2])) / 2.0
            local_cy = (float(wf[1]) + float(wf[3])) / 2.0
        else:
            local_cx = local_cy = 0.0

        # 正文锚点 = 旧框正中心 + 旧正文差值。
        # 拿不到旧文本时按"差值未变"处理（退化为保持框中心的旧行为）。
        old_metrics = (
            _box_metrics(old_region_data, old_render_params)
            if old_region_data
            else None
        )
        old_delta = old_metrics[2] if old_metrics is not None else new_delta
        new_cx = (local_cx + old_delta[0]) - new_delta[0]
        new_cy = (local_cy + old_delta[1]) - new_delta[1]

        half_w, half_h = w / 2.0, h / 2.0
        region_data["white_frame_rect_local"] = [
            new_cx - half_w,
            new_cy - half_h,
            new_cx + half_w,
            new_cy + half_h,
        ]
        region_data["has_custom_white_frame"] = True
    except Exception:
        return


class EditorController(QObject):
    """
    编辑器控制器 (Controller)

    负责处理编辑器的所有业务逻辑和用户交互。
    它响应来自视图(View)的信号，调用服务(Service)执行任务，并更新模型(Model)。
    """

    # Signal for thread-safe model updates
    _update_display_mask_type = pyqtSignal(str)
    _regions_update_finished = pyqtSignal(object)
    _ocr_finished = pyqtSignal(str, str)
    _translation_finished = pyqtSignal(str, str)
    _inpaint_result_ready = pyqtSignal(object)

    # Export queue worker -> GUI thread signals
    _export_queue_status_signal = pyqtSignal(object)
    _export_job_finished_signal = pyqtSignal(object)

    _load_result_ready = pyqtSignal(object)  # 加载结果信号
    _deferred_load_requested = pyqtSignal(str)

    def __init__(self, model: EditorModel, parent=None):
        super().__init__(parent)
        self.model = model
        self.view = None  # 将在 EditorView 中设置
        self.logger = get_logger(__name__)

        # 获取所需的服务
        self.ocr_service = get_ocr_service()
        self.translation_service = get_translation_service()
        self.async_service = get_async_service()
        self.history_service = get_history_service()  # 用于撤销/重做
        self.file_service = get_file_service()
        self.config_service = get_config_service()
        self.resource_manager = get_resource_manager()  # 新的资源管理器

        self.document_service = EditorControllerDocumentService(self)
        self.inpaint_service = EditorControllerInpaintService(self)
        self.export_service = EditorControllerExportService(self)
        self._export_status_text = ""
        self._export_toast = None

        # Connect internal signals for thread-safe updates
        self._update_display_mask_type.connect(self.model.set_display_mask_type)
        self._regions_update_finished.connect(self.on_regions_update_finished)
        self._ocr_finished.connect(self._on_ocr_finished)
        self._translation_finished.connect(self._on_translation_finished)
        self._inpaint_result_ready.connect(
            self._apply_inpaint_result,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._load_result_ready.connect(self._apply_load_result)  # 连接加载结果信号
        self._deferred_load_requested.connect(self.document_service.do_load_image)
        self._export_queue_status_signal.connect(self._on_export_queue_status_changed)
        self._export_job_finished_signal.connect(self._on_export_job_finished)

        self.model.effective_mask_delta_changed.connect(
            self.inpaint_service.on_effective_mask_delta_changed
        )
        self.history_service.undo_redo_state_changed.connect(
            self._on_history_undo_redo_state_changed
        )

        _ACTIVE_CONTROLLERS.add(self)

    def shutdown(self) -> None:
        """Stop cancellable editor work, then drain the durable export queue."""
        try:
            self.clear_async_feedback()
        except Exception as e:
            self.logger.warning(f"Editor async feedback cleanup failed: {e}")
        try:
            self.inpaint_service.clear_inpaint_feedback()
        except Exception as e:
            self.logger.warning(f"Editor inpaint feedback cleanup failed: {e}")
        try:
            self.document_service.shutdown()
        except Exception as e:
            self.logger.warning(f"Editor document service shutdown failed: {e}")
        try:
            self.export_service.shutdown()
        except Exception as e:
            self.logger.warning(f"Editor export queue shutdown failed: {e}")

    # ========== Resource Access Helpers (新的资源访问辅助方法) ==========

    @staticmethod
    def _normalize_image_path(path: Optional[str]) -> Optional[str]:
        if not path:
            return None
        return os.path.normcase(os.path.normpath(path))

    def _is_same_source_image(self, left: Optional[str], right: Optional[str]) -> bool:
        left_path = self._normalize_image_path(left)
        right_path = self._normalize_image_path(right)
        return bool(left_path and right_path and left_path == right_path)

    def _load_detached_image_array(
        self,
        image_path: str,
        target_size: tuple[int, int],
        *,
        resize: bool = True,
    ) -> np.ndarray:
        """加载辅助图并直接归一化为 numpy，避免 PIL/ndarray 双持有。"""
        detached_image = self.resource_manager.load_detached_image(image_path)
        resized_image = detached_image
        try:
            if resize and detached_image.size != target_size:
                resized_image = detached_image.resize(
                    target_size, Image.Resampling.LANCZOS
                )
            return image_like_to_display_array(resized_image, copy=False)
        finally:
            if resized_image is not detached_image:
                try:
                    resized_image.close()
                except Exception:
                    pass
            try:
                detached_image.close()
            except Exception:
                pass

    def _log_memory_snapshot(self, stage: str) -> None:
        try:
            self.resource_manager.log_memory_snapshot(stage, logger=self.logger)
        except Exception as e:
            self.logger.debug(f"Failed to log memory snapshot at {stage}: {e}")

    def _merge_live_geometry_state(self, region_index: int, region_data: dict) -> dict:
        """为样式类更新保留当前 item 的合法持久化几何状态。"""
        if not isinstance(region_data, dict):
            return region_data

        try:
            gv = self.get_graphics_view()
            if gv is None:
                return region_data

            live_patch = gv.get_live_region_state_patch(region_index)
            if not live_patch:
                return region_data

            merged_region_data = copy.deepcopy(region_data)
            merged_region_data.update(live_patch)
            return merged_region_data
        except Exception:
            return region_data

    def _queue_async_region_updates(
        self,
        updates: list[tuple[Optional[int], str]],
        *,
        field_name: str,
        task_kind: str,
        error_count: int = 0,
        document_id: Optional[int] = None,
    ) -> None:
        """把异步任务结果交给主线程按稳定 region_id 写回模型。

        updates: [(region_id, value), ...]。这里不读取 model、不把 id 提前解析成
        index；主线程 slot 会在真正落库前重新定位，避免队列等待期间插入/删除
        region 后写错目标。
        """
        if not updates:
            return

        self._regions_update_finished.emit(
            _AsyncRegionUpdateRequest(
                field_name=field_name,
                updates=list(updates),
                task_kind=task_kind,
                error_count=error_count,
                document_id=document_id,
            )
        )

    def _finish_async_region_update(
        self,
        task_kind: str,
        *,
        applied_count: int,
        skipped_count: int,
        error_count: int = 0,
    ) -> None:
        if task_kind == "ocr":
            if applied_count > 0 and skipped_count == 0 and error_count == 0:
                self._ocr_finished.emit("success", "识别完成")
            elif applied_count > 0:
                self._ocr_finished.emit(
                    "warning",
                    f"识别部分完成，已应用 {applied_count} 项，跳过 {skipped_count + error_count} 项",
                )
            elif skipped_count > 0:
                self._ocr_finished.emit("warning", "识别结果未应用，目标区域已变化")
            elif error_count > 0:
                self._ocr_finished.emit("error", "识别失败")
            else:
                self._ocr_finished.emit("warning", "未识别到可更新的文本")
            return

        if task_kind == "translation":
            if applied_count > 0 and skipped_count == 0:
                self._translation_finished.emit("success", "翻译完成")
            elif applied_count > 0:
                self._translation_finished.emit(
                    "warning",
                    f"翻译部分完成，已应用 {applied_count} 项，跳过 {skipped_count} 项",
                )
            elif skipped_count > 0:
                self._translation_finished.emit(
                    "warning", "翻译结果未应用，目标区域已变化"
                )
            else:
                self._translation_finished.emit("warning", "未生成可应用的翻译结果")

    def _close_progress_toast(self, toast_attr: str) -> None:
        toast = self.__dict__.get(toast_attr)
        if toast is not None:
            try:
                toast.close()
            except Exception:
                pass
        self.__dict__[toast_attr] = None

    def clear_async_feedback(self) -> None:
        """切图或退出时关闭残留的 OCR / 翻译进行中提示。"""
        self._close_progress_toast("_ocr_toast")
        self._close_progress_toast("_translation_toast")

    def _finalize_progress_toast(
        self, toast_attr: str, status: str, message: str
    ) -> None:
        self._close_progress_toast(toast_attr)

        toast_manager = getattr(self, "toast_manager", None)
        if toast_manager is None or not message:
            return

        if status == "success":
            toast_manager.show_success(message)
        elif status == "error":
            toast_manager.show_error(message)
        else:
            toast_manager.show_info(message)

    def get_graphics_view(self):
        return getattr(self.view, "graphics_view", None) if self.view else None

    def get_property_panel(self):
        return getattr(self.view, "property_panel", None) if self.view else None

    def get_toolbar(self):
        return getattr(self.view, "toolbar", None) if self.view else None

    def get_toast_manager(self):
        return getattr(self, "toast_manager", None)

    def commit_pending_edits(self) -> None:
        """读模型做持久化决策（脏检测/导出）前，同步提交视图层攒着的本地草稿。

        目前唯一来源是浮动富文本编辑器的 debounce 草稿；将来任何"本地攒批、
        延迟写模型"的控件都应挂到这里，而不是靠各读取路径自己记得 flush。"""
        editor = getattr(self.view, "rich_text_editor", None) if self.view else None
        if editor is None:
            return
        try:
            editor.flush_pending_changes()
        except Exception as e:
            self.logger.warning(f"commit_pending_edits failed: {e}")

    def set_compare_mode(self, enabled: bool) -> None:
        if self.view is None:
            return
        set_compare_mode = getattr(self.view, "set_compare_mode", None)
        if callable(set_compare_mode):
            set_compare_mode(enabled)

    def set_view(self, view):
        """设置view引用，用于更新UI状态"""
        self.view = view
        graphics_view = self.get_graphics_view()
        if graphics_view is not None:
            graphics_view.set_controller(self)
        # Toast管理器与信号连接只建立一次：set_view 被重复调用时复用，
        # 避免重复 connect 导致同一条 Toast 弹出多次
        existing_toast_manager = getattr(self, "toast_manager", None)
        if (
            existing_toast_manager is None
            or getattr(existing_toast_manager, "parent", None) is not view
        ):
            if existing_toast_manager is not None:
                try:
                    existing_toast_manager.close_all()
                except Exception:
                    pass
            from ui.widgets.toast_notification import ToastManager

            self.toast_manager = ToastManager(view)
        # 初始化撤销/重做按钮状态
        self._update_undo_redo_buttons()

    def _close_export_progress_toast(self) -> None:
        toast = getattr(self, "_export_toast", None)
        if toast is not None:
            try:
                toast.close()
            except Exception:
                pass
        self._export_toast = None
        self._export_status_text = ""

    @pyqtSlot(object)
    def _on_export_queue_status_changed(self, unfinished_count: object) -> None:
        try:
            unfinished_count = int(unfinished_count)
        except (TypeError, ValueError):
            return

        toast_manager = self.get_toast_manager()
        if unfinished_count <= 0:
            self._close_export_progress_toast()
            return

        message = (
            "正在处理后台任务..."
            if unfinished_count == 1
            else f"正在处理后台任务（{unfinished_count} 个）"
        )
        if message == self._export_status_text:
            return

        self._close_export_progress_toast()
        self._export_status_text = message
        if toast_manager is not None:
            self._export_toast = toast_manager.show_info(message, duration=0)

    @pyqtSlot(object)
    def _on_export_job_finished(self, outcome: ExportOutcome) -> None:
        if not isinstance(outcome, ExportOutcome):
            return

        toast_manager = self.get_toast_manager()
        file_name = os.path.basename(outcome.source_path)
        if (
            outcome.inpainted_persisted
            or outcome.generated_artifact is not None
            or outcome.detect_only_cleared
        ):
            document_service = getattr(self, "document_service", None)
            if document_service is not None and hasattr(
                document_service, "invalidate_prefetched_document"
            ):
                document_service.invalidate_prefetched_document(outcome.source_path)
        if outcome.success:
            if outcome.generated_artifact is not None:
                if self.model.install_inpaint_artifact(outcome.generated_artifact):
                    self.inpaint_service.clear_inpaint_feedback()
                    if (
                        outcome.inpainted_persisted
                        and outcome.inpainted_file_signature is not None
                    ):
                        from manga_translator.utils.path_manager import get_inpainted_path

                        mark_persisted = getattr(
                            self.model, "mark_inpaint_image_persisted", None
                        )
                        if callable(mark_persisted):
                            mark_persisted(
                                outcome.generated_artifact.image,
                                get_inpainted_path(outcome.source_path, create_dir=False),
                                file_signature=outcome.inpainted_file_signature,
                            )
            if not outcome.automatic and outcome.detect_only_cleared:
                if self._is_same_source_image(
                    self.model.get_source_image_path(), outcome.source_path
                ) and hasattr(self.model, "set_detect_only"):
                    self.model.set_detect_only(False)
                logic = getattr(self.view, "logic", None)
                if logic is not None and hasattr(
                    logic, "mark_file_detect_only_cleared"
                ):
                    logic.mark_file_detect_only_cleared(
                        outcome.source_path,
                        output_path=outcome.output_path,
                    )
            if not outcome.automatic and toast_manager is not None:
                toast_manager.show_success(
                    f"导出成功\n{outcome.output_path}",
                    5000,
                    outcome.output_path,
                )

            if self._is_same_source_image(
                self.model.get_source_image_path(), outcome.source_path
            ):
                self.resource_manager.release_memory_after_export()
                self.resource_manager.release_image_cache_except_current()
                self._log_memory_snapshot("after-export-cleanup")
            return

        if toast_manager is not None:
            toast_manager.show_error(
                f"{file_name} 导出失败：{outcome.error or '未知错误'}",
                7000,
            )


    @pyqtSlot(object)
    def _apply_inpaint_result(self, result) -> None:
        self.inpaint_service.apply_inpaint_result(result)

    @pyqtSlot(dict)
    def update_multiple_translations(self, translations: dict):
        """批量更新多个区域的译文。`translations` 是 {index: text} 字典。"""
        if not translations:
            return

        regions = self.model.get_regions()
        old_regions = [copy.deepcopy(region) for region in regions]
        new_regions = [copy.deepcopy(region) for region in regions]
        changed_count = 0

        for raw_index, text in translations.items():
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if not (0 <= index < len(new_regions)):
                continue

            old_region_data = self._merge_live_geometry_state(index, new_regions[index])
            if old_region_data.get("translation", "") == text:
                continue

            new_region_data = self._replace_plain_translation(
                old_region_data,
                translation=text,
                translation_raw=text,
                translation_rich=self._rules_rich_for_full_replacement(
                    old_region_data, text
                ),
            )
            old_regions[index] = copy.deepcopy(old_region_data)
            new_regions[index] = new_region_data
            changed_count += 1

        if not changed_count:
            return

        from .commands import MultiRegionUpdateCommand

        self.execute_command(
            MultiRegionUpdateCommand(
                self.model,
                old_regions,
                new_regions,
                description=f"Batch Update Translations ({changed_count})",
            )
        )

    def _replace_plain_translation(
        self,
        region_data: dict,
        *,
        translation: str,
        translation_raw: str,
        translation_rich: Optional[dict] = None,
    ) -> dict:
        """写入纯文本译文。

        ``translation_rich`` 传入同步好的文档就写入;传 ``None`` 表示没有
        可靠的样式迁移结果(整段替换/同步失败),删除旧富文本退回纯文本,
        避免画布继续渲染过期的富文本正文。
        """
        new_region_data = region_data.copy()
        new_region_data["translation"] = translation
        new_region_data["translation_raw"] = translation_raw
        if translation_rich is not None:
            new_region_data["translation_rich"] = translation_rich
        else:
            new_region_data.pop("translation_rich", None)
        return new_region_data

    def _auto_rich_text_rules_enabled(self) -> bool:
        """编辑时自动应用富文本规则的开关（编辑器菜单，持久化在 app 配置）。"""
        try:
            config = self.config_service.get_config()
        except Exception:
            return True
        return bool(
            getattr(getattr(config, "app", None), "editor_auto_rich_text_rules", True)
        )

    def _sync_rich_for_plain_edit(
        self,
        old_region_data: dict,
        edit_info,
        *,
        raw_mode: bool,
        new_translation: str,
    ) -> Optional[dict]:
        """对齐逻辑在后端 rich_text_sync;这里只取字段转发。"""
        from manga_translator.rendering.rich_text_sync import (
            sync_region_rich_translation,
        )

        return sync_region_rich_translation(
            old_region_data.get("translation_rich"),
            edit_info,
            raw_mode=raw_mode,
            new_translation=new_translation,
            direction_value=old_region_data.get("direction", "h"),
            apply_rules=self._auto_rich_text_rules_enabled(),
            old_translation=old_region_data.get("translation", ""),
        )

    def _rules_rich_for_full_replacement(
        self, region_data: dict, translation: str
    ) -> Optional[dict]:
        """整段替换路径:旧富文本被丢弃,新译文按全量语义跑自动富文本规则。"""
        if not self._auto_rich_text_rules_enabled():
            return None
        from manga_translator.rendering.rich_text_sync import (
            sync_region_rich_translation,
        )

        try:
            return sync_region_rich_translation(
                None,
                None,
                raw_mode=False,
                new_translation=translation,
                direction_value=region_data.get("direction", "h"),
                apply_rules=True,
            )
        except Exception as e:
            self.logger.warning(f"auto rich text rules failed: {e}")
            return None

    @pyqtSlot(object)
    def _apply_load_result(self, result: object):
        self.document_service.apply_load_result(result)

    @pyqtSlot()
    def clear_all_masks(self):
        self.inpaint_service.clear_all_masks()

    @pyqtSlot()
    def clear_paint_overlay(self):
        self.inpaint_service.clear_paint_overlay()

    @pyqtSlot()
    def clear_stamp_overlay(self):
        self.inpaint_service.clear_stamp_overlay()

    def _build_region_update_command(
        self,
        *,
        region_index: int,
        old_data: dict,
        new_data: dict,
        description: str,
        merge_key: str,
    ) -> UpdateRegionCommand:
        return UpdateRegionCommand(
            model=self.model,
            region_index=region_index,
            old_data=old_data,
            new_data=new_data,
            description=description,
            merge_key=merge_key,
        )

    @staticmethod
    def _resolve_region_render_params(region_index: int, region_data: dict):
        service = get_render_parameter_service()
        if service is None:
            raise RuntimeError("RenderParameterService is not initialized")
        return service.get_region_parameters(region_index, region_data)

    def _update_region_field(
        self,
        region_index: int,
        field_name: str,
        value,
        *,
        description: str,
        merge_key: str | None = None,
        merge_live_geometry: bool = True,
        current_value=_UNSET,
    ) -> bool:
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return False

        if merge_live_geometry:
            old_region_data = self._merge_live_geometry_state(
                region_index, old_region_data
            )

        existing_value = (
            old_region_data.get(field_name)
            if current_value is _UNSET
            else current_value
        )
        if existing_value == value:
            return False

        new_region_data = old_region_data.copy()
        new_region_data[field_name] = value

        # 字体/译文等属性改变 → 同步白框尺寸（锚定正文中心），让 UI 立即跟上新字号。
        if field_name in _FONT_AFFECTING_FIELDS:
            _sync_white_frame_size_for_font_change(
                new_region_data,
                old_region_data,
                self._resolve_region_render_params(region_index, new_region_data),
                self._resolve_region_render_params(region_index, old_region_data),
            )

        command = self._build_region_update_command(
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=description,
            merge_key=merge_key or f"region:{region_index}:{field_name}",
        )
        self.execute_command(command)
        return True

    @staticmethod
    def _normalize_alignment_value(alignment_text: str) -> str:
        raw_text = str(alignment_text or "").strip()
        lower_text = raw_text.lower()
        if lower_text in ("auto", "left", "center", "right"):
            return lower_text

        i18n = get_i18n_manager()
        if i18n:
            localized_map = {
                i18n.translate("alignment_auto"): "auto",
                i18n.translate("alignment_left"): "left",
                i18n.translate("alignment_center"): "center",
                i18n.translate("alignment_right"): "right",
            }
            mapped = localized_map.get(raw_text)
            if mapped is not None:
                return mapped

        fallback_map = {
            "自动": "auto",
            "左对齐": "left",
            "居中": "center",
            "右对齐": "right",
        }
        return fallback_map.get(raw_text, "auto")

    @staticmethod
    def _normalize_direction_value(direction_text: str) -> str:
        raw_text = str(direction_text or "").strip()
        lower_text = raw_text.lower()
        if lower_text in ("v", "vertical"):
            return "vertical"
        if lower_text in ("h", "horizontal"):
            return "horizontal"

        i18n = get_i18n_manager()
        if i18n:
            horizontal_label = i18n.translate("direction_horizontal")
            vertical_label = i18n.translate("direction_vertical")
            if raw_text == vertical_label:
                return "vertical"
            if raw_text == horizontal_label:
                return "horizontal"

        if raw_text in ("竖排",):
            return "vertical"
        if raw_text in ("横排",):
            return "horizontal"
        return "horizontal"

    @pyqtSlot(int, str, object)
    def update_translated_text(self, region_index: int, text: str, edit_info=None):
        # 译文编辑:同步覆盖 translation_raw(规则不可逆,只能粗暴同步)
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return
        new_rich = self._sync_rich_for_plain_edit(
            old_region_data, edit_info, raw_mode=False, new_translation=text
        )
        self._update_translation_pair(
            region_index,
            translation=text,
            translation_raw=text,
            translation_rich=new_rich,
            description=f"Update Translation Region {region_index}",
            merge_key=f"region:{region_index}:translation",
        )

    def _apply_translation_replacements(self, region_data: dict, raw_text: str) -> str:
        """对译文跑 text_replacements 规则；规则失败时回退原文。"""
        from manga_translator.rendering.text_replacements import apply_replacements

        # 推 direction(参考 L57: ('h','horizontal','hr') 为横排,其它视为竖排)
        direction_val = region_data.get("direction", "h")
        direction = 0 if direction_val in ("h", "horizontal", "hr") else 1
        try:
            return apply_replacements(raw_text, direction)
        except Exception as e:
            self.logger.warning(f"apply_replacements failed: {e}")
            return raw_text

    @pyqtSlot(int, str, object)
    def update_translation_raw(self, region_index: int, raw_text: str, edit_info=None):
        """编辑替换前译文:实时跑 apply_replacements 同步到 translation 字段。"""
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return

        new_translation = self._apply_translation_replacements(
            old_region_data, raw_text
        )
        new_rich = self._sync_rich_for_plain_edit(
            old_region_data, edit_info, raw_mode=True, new_translation=new_translation
        )

        self._update_translation_pair(
            region_index,
            translation=new_translation,
            translation_raw=raw_text,
            translation_rich=new_rich,
            description=f"Update Translation Raw Region {region_index}",
            merge_key=f"region:{region_index}:translation_raw",
        )

    @pyqtSlot(int, object, str)
    def update_translation_rich(
        self, region_index: int, rich_document, plain_text: str
    ):
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return

        old_region_data = self._merge_live_geometry_state(region_index, old_region_data)
        if (
            old_region_data.get("translation_rich") == rich_document
            and old_region_data.get("translation", "") == plain_text
        ):
            return

        new_region_data = old_region_data.copy()
        text_changed = old_region_data.get("translation", "") != plain_text
        new_region_data["translation"] = plain_text
        if text_changed or "translation_raw" not in old_region_data:
            # 富文本正文改变后无法可靠反推替换前译文；纯样式修改保留原 raw。
            new_region_data["translation_raw"] = plain_text
        new_region_data["translation_rich"] = rich_document

        _sync_white_frame_size_for_font_change(
            new_region_data,
            old_region_data,
            self._resolve_region_render_params(region_index, new_region_data),
            self._resolve_region_render_params(region_index, old_region_data),
        )

        command = self._build_region_update_command(
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=f"Update Rich Translation Region {region_index}",
            merge_key=f"region:{region_index}:translation_rich",
        )
        self.execute_command(command)

    def _update_translation_pair(
        self,
        region_index: int,
        *,
        translation: str,
        translation_raw: str,
        description: str,
        merge_key: str,
        translation_rich: Optional[dict] = None,
    ) -> bool:
        """同时更新 translation 和 translation_raw,共用一个 Undo Command(撤销时一起回滚)。"""
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return False

        old_region_data = self._merge_live_geometry_state(region_index, old_region_data)

        if (
            old_region_data.get("translation", "") == translation
            and old_region_data.get("translation_raw", "") == translation_raw
        ):
            return False

        new_region_data = self._replace_plain_translation(
            old_region_data,
            translation=translation,
            translation_raw=translation_raw,
            translation_rich=translation_rich,
        )

        # translation 是 _FONT_AFFECTING_FIELDS 成员,改动后同步白框尺寸
        _sync_white_frame_size_for_font_change(
            new_region_data,
            old_region_data,
            self._resolve_region_render_params(region_index, new_region_data),
            self._resolve_region_render_params(region_index, old_region_data),
        )

        command = self._build_region_update_command(
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=description,
            merge_key=merge_key,
        )
        self.execute_command(command)
        return True

    @pyqtSlot(int, str)
    def update_original_text(self, region_index: int, text: str):
        self._update_region_field(
            region_index,
            "text",
            text,
            description=f"Update Original Text Region {region_index}",
        )

    @pyqtSlot(int, int)
    def update_font_size(self, region_index: int, size: int):
        self._update_region_field(
            region_index,
            "font_size",
            size,
            description=f"Update Font Size Region {region_index}",
        )

    @pyqtSlot(int, str)
    def update_font_color(self, region_index: int, color: str):
        self._update_region_field(
            region_index,
            "font_color",
            color,
            description=f"Update Font Color Region {region_index}",
        )

    @pyqtSlot(int, str)
    def update_stroke_color(self, region_index: int, hex_color: str):
        from PyQt6.QtGui import QColor

        c = QColor(hex_color)
        new_bg_colors = [c.red(), c.green(), c.blue()]
        self._update_region_field(
            region_index,
            "bg_colors",
            new_bg_colors,
            description=f"Update Stroke Color Region {region_index}",
        )

    @pyqtSlot(int, float)
    def update_stroke_width(self, region_index: int, value: float):
        self._update_region_field(
            region_index,
            "stroke_width",
            value,
            description=f"Update Stroke Width Region {region_index}",
        )

    @pyqtSlot(int, float)
    def update_line_spacing(self, region_index: int, value: float):
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return
        current_value = old_region_data.get("line_spacing")
        if current_value is None:
            current_value = self.config_service.get_config().render.line_spacing or 1.0
        self._update_region_field(
            region_index,
            "line_spacing",
            value,
            description=f"Update Line Spacing Region {region_index}",
            current_value=current_value,
        )

    @pyqtSlot(int, float)
    def update_letter_spacing(self, region_index: int, value: float):
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return
        current_value = old_region_data.get("letter_spacing")
        if current_value is None:
            current_value = (
                self.config_service.get_config().render.letter_spacing or 1.0
            )
        self._update_region_field(
            region_index,
            "letter_spacing",
            value,
            description=f"Update Letter Spacing Region {region_index}",
            current_value=current_value,
        )

    @staticmethod
    def _build_rotated_region_data(
        old_region_data: dict, value: float
    ) -> Optional[dict]:
        target_angle = float(value)
        current_angle = float(old_region_data.get("angle", 0.0) or 0.0)
        if np.isclose(current_angle, target_angle, atol=1e-6):
            return None

        geo = RegionGeometryState.from_region_data(old_region_data)
        wf_local = geo.white_frame_local
        if wf_local is not None and len(wf_local) == 4:
            left, top, right, bottom = wf_local
            pivot_lx = (left + right) / 2.0
            pivot_ly = (top + bottom) / 2.0
        else:
            pivot_lx = pivot_ly = 0.0

        pivot_scene_x, pivot_scene_y = geo.local_to_world(pivot_lx, pivot_ly)
        theta = np.radians(target_angle)
        cos_t, sin_t = np.cos(theta), np.sin(theta)
        new_cx = pivot_scene_x - (pivot_lx * cos_t - pivot_ly * sin_t)
        new_cy = pivot_scene_y - (pivot_lx * sin_t + pivot_ly * cos_t)

        old_center = geo.center if len(geo.center) >= 2 else [new_cx, new_cy]
        delta_x = float(new_cx) - float(old_center[0])
        delta_y = float(new_cy) - float(old_center[1])
        new_lines = []
        for poly in old_region_data.get("lines", []):
            new_poly = []
            for point in poly:
                if isinstance(point, (list, tuple)) and len(point) >= 2:
                    new_poly.append(
                        [float(point[0]) + delta_x, float(point[1]) + delta_y]
                    )
            if new_poly:
                new_lines.append(new_poly)

        return build_rotate_region_data(
            old_region_data,
            target_angle,
            new_center=[new_cx, new_cy],
            new_lines=new_lines or None,
        )

    @pyqtSlot(int, float)
    def update_angle(self, region_index: int, value: float):
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return

        old_region_data = self._merge_live_geometry_state(region_index, old_region_data)
        new_region_data = self._build_rotated_region_data(old_region_data, value)
        if new_region_data is None:
            return
        command = self._build_region_update_command(
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=f"Update Rotation Region {region_index}",
            merge_key=f"region:{region_index}:angle",
        )
        self.execute_command(command)

    @pyqtSlot(int, str)
    def update_font_family(self, region_index: int, font_family: str):
        self._update_region_field(
            region_index,
            "font_family",
            font_family,
            description=f"Update Font Family Region {region_index}",
        )

    @pyqtSlot(int, str)
    def update_alignment(self, region_index: int, alignment_text: str):
        alignment_value = self._normalize_alignment_value(alignment_text)
        self._update_region_field(
            region_index,
            "alignment",
            alignment_value,
            description=f"Update Alignment to {alignment_value}",
        )

    @pyqtSlot(int, dict)
    def update_region_geometry(self, region_index: int, new_region_data: dict):
        """处理来自视图的区域几何变化。"""
        # 现在RegionTextItem在调用callback之前不会修改self.region_data
        # 所以我们可以从模型中获取正确的旧数据
        old_region_data = self.model.get_region_by_index(region_index)
        if not old_region_data:
            return

        # 深拷贝以避免引用问题
        old_region_data = copy.deepcopy(old_region_data)
        from editor.commands import _build_region_patch
        from editor.region_geometry_state import normalize_region_geometry_data

        normalized_new = normalize_region_geometry_data(new_region_data)
        if not _build_region_patch(old_region_data, normalized_new):
            graphics_view = self.get_graphics_view()
            consume_pending = (
                getattr(graphics_view, "_consume_pending_geometry_edit", None)
                if graphics_view is not None
                else None
            )
            if callable(consume_pending):
                consume_pending(region_index)
            return

        command = UpdateRegionCommand(
            model=self.model,
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=f"Resize/Move/Rotate Region {region_index}",
        )
        self.execute_command(command)

    # ------------------------------------------------------------------
    # 对齐与分布
    # ------------------------------------------------------------------

    def align_regions(self, mode: str, reference: str) -> None:
        """批量对齐选中的区域。

        mode: top / vertical_center / bottom / left / horizontal_center / right
        reference: "selection" | "canvas"
        """
        from .alignment_service import align_items

        view = self.get_graphics_view()
        if view is None:
            return
        items = [item for item in view._region_items if item.isSelected()]
        if not items:
            return

        canvas_rect = None
        if reference == "canvas":
            r = view.get_image_scene_rect()
            if r is not None:
                canvas_rect = (r.left(), r.top(), r.right(), r.bottom())

        results = align_items(items, mode, reference, canvas_rect)
        if not results:
            return

        # 构建单条批量命令：修改 model center + 同步移动 item 白框和文字
        regions = self.model.get_regions()
        old_regions = [dict(r) for r in regions]
        new_regions = [dict(r) for r in regions]
        for idx, new_cx, new_cy in results:
            new_regions[idx]["center"] = [new_cx, new_cy]

        from .commands import MultiRegionUpdateCommand

        mode_names = {
            "top": "Top Align",
            "vertical_center": "Vertical Center",
            "bottom": "Bottom Align",
            "left": "Left Align",
            "horizontal_center": "Horizontal Center",
            "right": "Right Align",
        }
        cmd = MultiRegionUpdateCommand(
            self.model,
            old_regions,
            new_regions,
            description=f"{mode_names.get(mode, 'Align')} ({reference})",
        )
        self.execute_command(cmd)

        # 不依赖 debounce → 异步重建，仿照拖拽逻辑立刻移动 item 的白框和文字
        self._sync_items_positions(results, items)

    def _sync_items_positions(self, results, items):
        """对齐后即时同步 item.center 到新位置（只动 center，不动 wf_local）。

        白框在本地坐标相对 center 不变，只改 center 让整个 item 移到目标位置。
        模型 center 已由 MultiRegionUpdateCommand 更新，这里仅刷新 Qt item 视觉。
        """
        from PyQt6.QtCore import QPointF

        for idx, new_cx, new_cy in results:
            item = None
            for it in items:
                if it.region_index == idx:
                    item = it
                    break
            if item is None or item.scene() is None:
                continue

            old_pos = item.pos()
            dx = new_cx - float(old_pos.x())
            dy = new_cy - float(old_pos.y())
            if abs(dx) < 0.01 and abs(dy) < 0.01:
                continue

            old_rect = item.sceneBoundingRect()
            item.prepareGeometryChange()
            item._shape_path = None
            item.geo.center = [new_cx, new_cy]
            item.visual_center = QPointF(new_cx, new_cy)
            item.setPos(new_cx, new_cy)
            item.update()
            item._invalidate_scene_rect(old_rect)

    def distribute_regions(self, mode: str) -> None:
        """批量均分选中区域的间距。

        mode: top / vertical_center / bottom / left / horizontal_center / right
        """
        view = self.get_graphics_view()
        if view is None:
            return
        items = [item for item in view._region_items if item.isSelected()]

        # 间距分布 vs 边缘分布
        if mode in ("spacing_v", "spacing_h"):
            if len(items) < 3:
                return
            from .alignment_service import distribute_spacing_items

            orientation = "vertical" if mode == "spacing_v" else "horizontal"
            results = distribute_spacing_items(items, orientation)
            desc = (
                "Distribute Spacing V"
                if mode == "spacing_v"
                else "Distribute Spacing H"
            )
        else:
            from .alignment_service import distribute_items

            if len(items) < 3:
                return
            results = distribute_items(items, mode)
            mode_names = {
                "top": "Top Distribute",
                "vertical_center": "Vertical Center Distribute",
                "bottom": "Bottom Distribute",
                "left": "Left Distribute",
                "horizontal_center": "Horizontal Center Distribute",
                "right": "Right Distribute",
            }
            desc = mode_names.get(mode, "Distribute")

        if not results:
            return

        regions = self.model.get_regions()
        old_regions = [dict(r) for r in regions]
        new_regions = [dict(r) for r in regions]
        for idx, new_cx, new_cy in results:
            new_regions[idx]["center"] = [new_cx, new_cy]

        from .commands import MultiRegionUpdateCommand

        cmd = MultiRegionUpdateCommand(
            self.model, old_regions, new_regions, description=desc
        )
        self.execute_command(cmd)

        self._sync_items_positions(results, items)

    @pyqtSlot(int, str)
    def update_direction(self, region_index: int, direction_text: str):
        direction_value = self._normalize_direction_value(direction_text)
        self._update_region_field(
            region_index,
            "direction",
            direction_value,
            description=f"Update Direction to {direction_value}",
        )

    @pyqtSlot(list, dict)
    def update_region_style_patch(self, region_indices: list, patch: dict) -> None:
        """Apply one style patch to a selection as one undo command/model notification."""
        if not isinstance(patch, dict):
            return

        normalized_patch = {}
        for key, value in patch.items():
            if key not in _STYLE_PATCH_FIELDS:
                continue
            try:
                if key == "font_size":
                    normalized_patch[key] = max(1, int(value))
                elif key in {"stroke_width", "line_spacing", "letter_spacing", "angle"}:
                    normalized_patch[key] = float(value)
                elif key == "alignment":
                    normalized_patch[key] = self._normalize_alignment_value(value)
                elif key == "direction":
                    normalized_patch[key] = self._normalize_direction_value(value)
                else:
                    normalized_patch[key] = str(value or "")
            except (TypeError, ValueError):
                continue
        if not normalized_patch:
            return

        regions = self.model.get_regions()
        indices = set()
        for raw_index in region_indices or []:
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(regions):
                indices.add(index)
        indices = sorted(indices)
        if not indices:
            return

        from PyQt6.QtGui import QColor

        from .commands import MultiRegionUpdateCommand

        old_regions = list(regions)
        new_regions = list(regions)
        changed_fields = set()
        changed_count = 0
        render_defaults = self.config_service.get_config().render

        for index in indices:
            old_region_data = self._merge_live_geometry_state(index, regions[index])
            new_region_data = old_region_data.copy()
            region_changed = False
            font_metrics_changed = False

            if "angle" in normalized_patch:
                rotated = self._build_rotated_region_data(
                    old_region_data, normalized_patch["angle"]
                )
                if rotated is not None:
                    new_region_data = rotated
                    region_changed = True
                    changed_fields.add("angle")

            for field_name, value in normalized_patch.items():
                if field_name == "angle":
                    continue

                stored_field = field_name
                stored_value = value
                if field_name == "stroke_color":
                    color = QColor(value)
                    if not color.isValid():
                        continue
                    stored_field = "bg_colors"
                    stored_value = [color.red(), color.green(), color.blue()]

                current_value = new_region_data.get(stored_field)
                if (
                    field_name in {"line_spacing", "letter_spacing"}
                    and current_value is None
                ):
                    current_value = getattr(render_defaults, field_name, None) or 1.0
                try:
                    unchanged = (
                        np.isclose(float(current_value), float(stored_value), atol=1e-9)
                        if field_name
                        in {"stroke_width", "line_spacing", "letter_spacing"}
                        and current_value is not None
                        else current_value == stored_value
                    )
                except (TypeError, ValueError):
                    unchanged = current_value == stored_value
                if unchanged:
                    continue

                new_region_data[stored_field] = copy.deepcopy(stored_value)
                region_changed = True
                changed_fields.add(stored_field)
                if stored_field in _FONT_AFFECTING_FIELDS:
                    font_metrics_changed = True

            if not region_changed:
                continue
            if font_metrics_changed:
                _sync_white_frame_size_for_font_change(
                    new_region_data,
                    old_region_data,
                    self._resolve_region_render_params(index, new_region_data),
                    self._resolve_region_render_params(index, old_region_data),
                )
            old_regions[index] = copy.deepcopy(old_region_data)
            new_regions[index] = new_region_data
            changed_count += 1

        if not changed_count:
            return
        command = MultiRegionUpdateCommand(
            self.model,
            old_regions,
            new_regions,
            description=f"Update Region Style ({changed_count})",
            fields=sorted(changed_fields),
            source="property-panel",
        )
        if command.has_changes():
            self.execute_command(command)

    def _execute_command_batch(self, commands: list, macro_name: str) -> None:
        with self.history_service.macro(macro_name):
            for command in commands:
                self.execute_command(command, update_ui=False)
        self._update_undo_redo_buttons()

    def execute_command(self, command, update_ui: bool = True):
        """执行命令并更新UI - 使用 Qt 的 QUndoStack"""
        if command is None:
            return
        self.history_service.execute(command)
        if update_ui:
            self._update_undo_redo_buttons()

    def undo(self):
        """撤销操作 - 使用 Qt 的 QUndoStack"""
        self.history_service.undo()
        self._update_undo_redo_buttons()

    def redo(self):
        """重做操作 - 使用 Qt 的 QUndoStack"""
        self.history_service.redo()
        self._update_undo_redo_buttons()

    # --- 贴片（paste overlay）操作方法 ---
    def _normalize_paste_overlays(self, overlays) -> list:
        """贴片列表规范化（统一补默认值/id），保证 undo/redo 快照 id 稳定。"""
        from editor.paste_overlay_state import serialize_paste_overlays

        return serialize_paste_overlays(overlays or [])

    def add_paste_overlay(self, overlay: dict) -> bool:
        """新增一个贴片（支持撤销）。overlay 可为未规范化字典。"""
        from editor.commands import PasteOverlaysReplaceCommand

        if self.model.get_source_image_path() is None:
            return False
        before = self.model.get_paste_overlays()
        after = self._normalize_paste_overlays(before + [overlay])
        if after == before:
            return False
        self.execute_command(
            PasteOverlaysReplaceCommand(
                self.model, before, after, description="Add Paste Overlay"
            )
        )
        return True

    def update_paste_overlay(self, overlay_id: str, patch: dict) -> bool:
        """按 id 更新一个贴片（patch 按字段合并，支持撤销）。"""
        from editor.commands import PasteOverlaysReplaceCommand

        if self.model.get_source_image_path() is None:
            return False
        before = self.model.get_paste_overlays()
        after = copy.deepcopy(before)
        for item in after:
            if item.get("id") == overlay_id:
                item.update(copy.deepcopy(patch))
                break
        else:
            return False
        after = self._normalize_paste_overlays(after)
        if after == before:
            return False
        self.execute_command(
            PasteOverlaysReplaceCommand(
                self.model, before, after, description="Update Paste Overlay"
            )
        )
        return True

    def remove_paste_overlay(self, overlay_id: str) -> bool:
        """按 id 删除一个贴片（支持撤销）。"""
        from editor.commands import PasteOverlaysReplaceCommand

        if self.model.get_source_image_path() is None:
            return False
        before = self.model.get_paste_overlays()
        after = [item for item in before if item.get("id") != overlay_id]
        if len(after) == len(before):
            return False
        self.execute_command(
            PasteOverlaysReplaceCommand(
                self.model, before, after, description="Remove Paste Overlay"
            )
        )
        return True

    def replace_paste_overlays(self, overlays: list) -> bool:
        """整表替换贴片列表（用于拖放导入、z 序调整等，支持撤销）。"""
        from editor.commands import PasteOverlaysReplaceCommand

        if self.model.get_source_image_path() is None:
            return False
        before = self.model.get_paste_overlays()
        after = self._normalize_paste_overlays(overlays)
        if after == before:
            return False
        self.execute_command(
            PasteOverlaysReplaceCommand(
                self.model, before, after, description="Replace Paste Overlays"
            )
        )
        return True

    def copy_paste_overlay(self, overlay_id: str) -> bool:
        """复制贴片到贴片剪贴板。"""
        if self.model.get_source_image_path() is None:
            return False
        for overlay in self.model.get_paste_overlays():
            if overlay.get("id") == overlay_id:
                self._paste_overlay_clipboard = copy.deepcopy(overlay)
                self._last_clipboard_kind = "paste_overlay"
                return True
        return False

    def last_clipboard_kind(self) -> str | None:
        """返回最近一次复制的对象类型 ('paste_overlay' | 'region' | None)。"""
        return getattr(self, "_last_clipboard_kind", None)

    def paste_overlay_clipboard_available(self) -> bool:
        return bool(getattr(self, "_paste_overlay_clipboard", None))

    def paste_paste_overlay(self, center: tuple[float, float] | None = None) -> bool:
        """粘贴贴片：无 center 时相对原位置偏移 (+20,+20)，有则落在 center。"""
        clipboard = getattr(self, "_paste_overlay_clipboard", None)
        if clipboard is None or self.model.get_source_image_path() is None:
            return False
        clone = copy.deepcopy(clipboard)
        clone.pop("id", None)  # 重新生成 id，避免与源重复
        if center is not None:
            center_x = center.x() if hasattr(center, "x") else center[0]
            center_y = center.y() if hasattr(center, "y") else center[1]
            clone["center_x"], clone["center_y"] = float(center_x), float(center_y)
        else:
            clone["center_x"] = float(clone.get("center_x", 0.0)) + 20.0
            clone["center_y"] = float(clone.get("center_y", 0.0)) + 20.0
        return self.add_paste_overlay(clone)

    def duplicate_paste_overlay(self, overlay_id: str) -> bool:
        """原地复制一份贴片（偏移 +20, +20），便于快捷键/右键复制副本。"""
        if not self.copy_paste_overlay(overlay_id):
            return False
        return self.paste_paste_overlay()

    # --- 右键菜单相关方法 ---
    def ocr_regions(self, region_indices: list):
        """对指定区域进行OCR识别，使用与UI按钮相同的逻辑"""
        if not region_indices:
            return

        # 临时保存当前选择
        original_selection = self.model.get_selection()

        # 设置选择为要OCR的区域
        self.model.set_selection(region_indices)

        # 调用现有的OCR方法（这会使用UI配置的OCR模型）
        self.run_ocr_for_selection()

        # 恢复原始选择
        self.model.set_selection(original_selection)

    def translate_regions(self, region_indices: list):
        """翻译指定区域的文本，使用与UI按钮相同的逻辑"""
        if not region_indices:
            return

        # 临时保存当前选择
        original_selection = self.model.get_selection()

        # 设置选择为要翻译的区域
        self.model.set_selection(region_indices)

        # 调用现有的翻译方法（这会使用UI配置的翻译器和目标语言）
        self.run_translation_for_selection()

        # 恢复原始选择
        self.model.set_selection(original_selection)

    def copy_region(self, region_index: int):
        """复制指定区域的数据"""
        self.copy_regions([region_index])

    def copy_regions(self, region_indices: list):
        """复制多个区域的数据"""
        regions = self.model.get_regions()
        render_service = get_render_parameter_service()
        region_data = []
        for index in region_indices:
            if not isinstance(index, int) or not 0 <= index < len(regions):
                continue
            copied_region = copy.deepcopy(regions[index])
            if render_service is not None:
                # Snapshot inherited stroke values so pasting also replaces
                # the destination's overrides and cached render parameters.
                params = render_service.get_region_parameters(index, copied_region)
                copied_region.update(
                    bg_colors=list(params.bg_color),
                    stroke_width=params.stroke_width,
                    disable_font_border=params.disable_font_border,
                )
                copied_region.pop("bg_color", None)
            region_data.append(copied_region)
        if not region_data:
            self.logger.error("No valid region to copy")
            return

        self.history_service.copy_to_clipboard(region_data)
        self._last_clipboard_kind = "region"

    def paste_region_style(self, region_index: int):
        """将复制的样式粘贴到指定区域"""
        clipboard_data = self.history_service.paste_from_clipboard()
        if isinstance(clipboard_data, list):
            clipboard_data = clipboard_data[0] if clipboard_data else None
        if not clipboard_data:
            self.logger.warning("No copied region data available")
            return

        region_data = self.model.get_region_by_index(region_index)
        if not region_data:
            self.logger.error(f"Region {region_index} does not exist")
            return

        # 复制样式相关属性，但保留位置和文本
        old_region_data = self._merge_live_geometry_state(region_index, region_data)
        new_region_data = copy.deepcopy(old_region_data)

        # 复制样式属性
        style_keys = [
            "font_family",
            "font_size",
            "font_color",
            "alignment",
            "direction",
            "line_spacing",
            "letter_spacing",
            "stroke_width",
            "disable_font_border",
        ]
        for key in style_keys:
            if key in clipboard_data:
                new_region_data[key] = copy.deepcopy(clipboard_data[key])

        stroke_color = clipboard_data.get("bg_colors")
        if stroke_color is None:
            stroke_color = clipboard_data.get("bg_color")
        if stroke_color is not None:
            new_region_data["bg_colors"] = list(stroke_color)
            new_region_data.pop("bg_color", None)

        from editor.commands import _build_region_patch

        if not _build_region_patch(old_region_data, new_region_data):
            return

        if get_render_parameter_service() is not None:
            old_render_params = self._resolve_region_render_params(
                region_index, old_region_data
            )
            new_render_params = self._resolve_region_render_params(
                region_index, new_region_data
            )
            font_metrics_changed = any(
                (
                    old_region_data.get("font_size") != new_region_data.get("font_size"),
                    old_region_data.get("font_family")
                    != new_region_data.get("font_family"),
                    old_region_data.get("direction") != new_region_data.get("direction"),
                    not np.isclose(
                        float(getattr(old_render_params, "line_spacing", 1.0) or 1.0),
                        float(getattr(new_render_params, "line_spacing", 1.0) or 1.0),
                        atol=1e-9,
                    ),
                    not np.isclose(
                        float(getattr(old_render_params, "letter_spacing", 1.0) or 1.0),
                        float(getattr(new_render_params, "letter_spacing", 1.0) or 1.0),
                        atol=1e-9,
                    ),
                    not np.isclose(
                        float(
                            getattr(old_render_params, "effective_stroke_width", 0.0)
                            or 0.0
                        ),
                        float(
                            getattr(new_render_params, "effective_stroke_width", 0.0)
                            or 0.0
                        ),
                        atol=1e-9,
                    ),
                )
            )
            if font_metrics_changed:
                _sync_white_frame_size_for_font_change(
                    new_region_data,
                    old_region_data,
                    new_render_params,
                    old_render_params,
                )

        command = UpdateRegionCommand(
            model=self.model,
            region_index=region_index,
            old_data=old_region_data,
            new_data=new_region_data,
            description=f"Paste Style to Region {region_index}",
        )
        self.execute_command(command)

    def delete_regions(self, region_indices: list):
        """删除指定的区域。"""
        if not region_indices:
            return

        graphics_view = self.get_graphics_view()
        if graphics_view is not None:
            graphics_view.clear_pending_geometry_edits()

        from editor.commands import DeleteRegionCommand

        regions = self.model.get_regions()
        recover_removed_text = self._delete_and_recover_enabled()
        current_raw_mask = (
            self._copy_mask(self.model.get_raw_mask()) if recover_removed_text else None
        )
        current_refined_mask = (
            self._copy_mask(self.model.get_refined_mask())
            if recover_removed_text
            else None
        )
        pending_commands = []
        sorted_indices = sorted(
            {
                int(region_index)
                for region_index in region_indices
                if isinstance(region_index, int)
            },
            reverse=True,
        )

        for region_index in sorted_indices:
            if 0 <= region_index < len(regions):
                old_raw_mask = new_raw_mask = old_refined_mask = new_refined_mask = (
                    _NO_MASK_CHANGE
                )
                if recover_removed_text:
                    from editor.mask_region import remove_region_from_mask

                    if current_raw_mask is not None:
                        old_raw_mask = current_raw_mask
                        new_raw_mask = remove_region_from_mask(
                            current_raw_mask,
                            regions[region_index],
                            self._delete_mask_expand_px(),
                        )
                        current_raw_mask = new_raw_mask
                    if current_refined_mask is not None:
                        old_refined_mask = current_refined_mask
                        new_refined_mask = remove_region_from_mask(
                            current_refined_mask,
                            regions[region_index],
                            self._delete_mask_expand_px(),
                        )
                        current_refined_mask = new_refined_mask
                pending_commands.append(
                    DeleteRegionCommand(
                        model=self.model,
                        region_index=region_index,
                        region_data=regions[region_index],
                        description=f"Delete Region {region_index}",
                        old_raw_mask=old_raw_mask,
                        new_raw_mask=new_raw_mask,
                        old_refined_mask=old_refined_mask,
                        new_refined_mask=new_refined_mask,
                    )
                )

        if pending_commands:
            self._execute_command_batch(
                pending_commands,
                f"Delete Regions ({len(pending_commands)} ops)",
            )

        # 清除选择
        self.model.set_selection([])

    def erase_text_in_regions(self, region_indices: list) -> bool:
        """抹字：把选中区域的原文文字区并入蒙版，交给修复模型擦除。"""
        return self.inpaint_service.mask_regions(region_indices, whole_box=False)

    def mask_whole_regions(self, region_indices: list) -> bool:
        """整框涂抹：把选中区域的当前白框区域（含旋转框与透视框）整块并入蒙版。"""
        return self.inpaint_service.mask_regions(region_indices, whole_box=True)

    @staticmethod
    def _copy_mask(mask):
        return None if mask is None else np.array(mask, copy=True)

    def _delete_and_recover_enabled(self) -> bool:
        try:
            config = self.config_service.get_config()
            return bool(
                getattr(
                    getattr(config, "app", None), "editor_delete_and_recover", False
                )
            )
        except Exception:
            return False

    def _delete_mask_expand_px(self) -> int:
        """Match the approximate dilation radius used by mask refinement."""
        try:
            offset = int(
                getattr(self.config_service.get_config(), "mask_dilation_offset", 0)
            )
        except (TypeError, ValueError, AttributeError):
            offset = 0
        return max(0, int(round(offset * 0.3)))

    def enter_drawing_mode(self):
        """进入绘制模式以添加新文本框"""
        # 清除当前选择
        self.model.set_selection([])

        # 设置工具为绘制文本框
        self.model.set_active_tool("draw_textbox")

    @staticmethod
    def _region_center(region_data: dict):
        if "center" in region_data:
            return float(region_data["center"][0]), float(region_data["center"][1])
        points = [point for line in region_data.get("lines") or [] for point in line]
        if not points:
            return 0.0, 0.0
        return (
            sum(point[0] for point in points) / len(points),
            sum(point[1] for point in points) / len(points),
        )

    def paste_region(self, mouse_pos=None):
        """粘贴复制的区域到新位置"""
        self.paste_regions(mouse_pos)

    def paste_regions(self, mouse_pos=None):
        """粘贴剪贴板中的所有区域，并保持它们之间的相对位置

        参数:
            mouse_pos: 鼠标位置 (scene coordinates),如果提供则整组粘贴到该位置
        """
        clipboard_data = self.history_service.paste_from_clipboard()
        if not clipboard_data:
            self.logger.warning("No copied region data available")
            return

        if not isinstance(clipboard_data, list):
            clipboard_data = [clipboard_data]

        centers = [self._region_center(item) for item in clipboard_data]
        center_x = sum(item[0] for item in centers) / len(centers)
        center_y = sum(item[1] for item in centers) / len(centers)

        if mouse_pos:
            new_center_x, new_center_y = mouse_pos.x(), mouse_pos.y()
        else:
            new_center_x = center_x + 20
            new_center_y = center_y + 20

        offset_x = new_center_x - center_x
        offset_y = new_center_y - center_y

        from editor.commands import AddRegionCommand

        moved_points = set()
        commands = []
        for region_data in clipboard_data:
            if "center" in region_data:
                region_data["center"] = [
                    region_data["center"][0] + offset_x,
                    region_data["center"][1] + offset_y,
                ]
            for key in ("lines", "polygons"):
                for polygon in region_data.get(key) or []:
                    for point in polygon:
                        if id(point) in moved_points:
                            continue
                        moved_points.add(id(point))
                        point[0] += offset_x
                        point[1] += offset_y
            commands.append(
                AddRegionCommand(
                    model=self.model, region_data=region_data, description="Paste Region"
                )
            )

        self._execute_command_batch(commands, f"Paste Regions ({len(commands)} ops)")

        total = len(self.model.get_regions())
        self.model.set_selection(list(range(total - len(commands), total)))

    @pyqtSlot(bool, bool)
    def _on_history_undo_redo_state_changed(self, can_undo: bool, can_redo: bool):
        """历史栈状态变化回调。"""
        toolbar = self.get_toolbar()
        if toolbar is not None:
            toolbar.update_undo_redo_state(can_undo, can_redo)

    def _update_undo_redo_buttons(self):
        """主动刷新撤销/重做按钮状态。"""
        # 检查history_service是否已初始化
        if not hasattr(self, "history_service") or self.history_service is None:
            return

        can_undo = self.history_service.can_undo()
        can_redo = self.history_service.can_redo()
        self._on_history_undo_redo_state_changed(can_undo, can_redo)

    @pyqtSlot()
    def save_editor_state(self) -> bool:
        """保存编辑器工程数据，不生成导出图片。"""
        return self.export_service.save_editor_state()

    @pyqtSlot()
    def export_image(
        self,
        automatic: bool = False,
    ):
        self.commit_pending_edits()
        return self.export_service.export_image(automatic=automatic)

    @pyqtSlot(str)
    def set_display_mode(self, mode: str):
        """设置编辑器显示模式。"""
        compare_enabled = mode == "compare_original_split"
        region_mode = "full" if compare_enabled else mode
        if region_mode not in {"full", "text_only", "box_only", "none"}:
            region_mode = "full"

        self.logger.info(
            f"Toolbar: Display mode changed to '{mode}' (region mode: '{region_mode}', compare={compare_enabled})."
        )
        self.set_compare_mode(compare_enabled)
        self.model.set_region_display_mode(region_mode)

    @pyqtSlot(int)
    def set_original_image_alpha(self, alpha: int):
        """将工具栏百分比记录为会话级用户透明度。"""
        self.model.set_original_image_alpha_override(alpha / 100.0)

    def handle_global_render_setting_change(self):
        """Forces a re-render of all regions when a global render setting has changed."""

        # Clear the parameter service cache to ensure new global defaults are used
        from services import get_render_parameter_service

        render_parameter_service = get_render_parameter_service()
        render_parameter_service.clear_cache()

        # 全局渲染参数影响所有 region 的派生渲染结果；只重建视图缓存，不重建 region/id。
        self.model.refresh_regions()

    @pyqtSlot()
    def run_ocr_for_selection(self):
        selected_indices = self.model.get_selection()
        if not selected_indices:
            return
        image = self.model.get_image()
        if not image:
            return

        all_regions = self.model.get_regions()
        valid_indices = [
            index for index in selected_indices if 0 <= index < len(all_regions)
        ]
        if not valid_indices:
            return

        selected_regions_data = [copy.deepcopy(all_regions[i]) for i in valid_indices]
        region_ids = [self.model.get_region_id(i) for i in valid_indices]
        ocr_config = None
        property_panel = self.get_property_panel()
        if property_panel is not None:
            selected_ocr = property_panel.get_selected_ocr_model()
            if selected_ocr:
                from manga_translator.config import Ocr, OcrConfig

                full_config = self.config_service.get_config()
                current_ocr_config = (
                    full_config.ocr if hasattr(full_config, "ocr") else OcrConfig()
                )
                try:
                    ocr_payload = (
                        current_ocr_config.model_dump()
                        if hasattr(current_ocr_config, "model_dump")
                        else {}
                    )
                    ocr_payload["ocr"] = Ocr(selected_ocr)
                    ocr_config = OcrConfig(**ocr_payload)
                    self.logger.info(
                        f"Using OCR model from property panel: {selected_ocr}"
                    )
                except Exception as e:
                    self.logger.warning(
                        f"Invalid OCR selection '{selected_ocr}', using default: {e}"
                    )

        # 显示开始Toast，保存引用以便后续关闭（先关旧提示避免连续触发残留）
        self._close_progress_toast("_ocr_toast")
        toast_manager = self.get_toast_manager()
        if toast_manager is not None:
            self._ocr_toast = toast_manager.show_info("正在识别...", duration=0)

        document_id = self.model.get_document_id()
        self.async_service.submit_task(
            self._async_ocr_task(
                image,
                selected_regions_data,
                region_ids,
                ocr_config,
                document_id=document_id,
            )
        )

    @pyqtSlot(object)
    def on_regions_update_finished(self, request):
        """OCR/翻译异步写回：主线程按 region_id 重新定位并合并通知视图。"""
        if isinstance(request, _AsyncRegionUpdateRequest) and request.document_id is not None:
            get_doc_id = getattr(self.model, "get_document_id", None)
            if callable(get_doc_id) and get_doc_id() != request.document_id:
                self.logger.debug(
                    "Ignoring stale %s update for document %s (current %s)",
                    request.task_kind,
                    request.document_id,
                    get_doc_id(),
                )
                return

        applied_count = 0
        skipped_count = 0
        try:
            if not isinstance(request, _AsyncRegionUpdateRequest):
                return

            if not request.field_name:
                skipped_count = len(request.updates)
                return

            applied: dict[int, dict] = {}
            for region_id, value in request.updates:
                index = (
                    self.model.find_region_index(region_id)
                    if region_id is not None
                    else None
                )
                region_data = (
                    self.model.get_region_by_index(index) if index is not None else None
                )
                if index is None or region_data is None:
                    skipped_count += 1
                    continue
                current_region_data = applied.get(index, region_data)
                if request.field_name == "translation":
                    # 与手动编辑同一条路：译文先过替换规则，raw 保留原始译文
                    replaced_value = self._apply_translation_replacements(
                        current_region_data, value
                    )
                    new_region_data = self._replace_plain_translation(
                        current_region_data,
                        translation=replaced_value,
                        translation_raw=value,
                        translation_rich=self._rules_rich_for_full_replacement(
                            current_region_data, replaced_value
                        ),
                    )
                else:
                    new_region_data = current_region_data.copy()
                    new_region_data[request.field_name] = value
                applied[index] = new_region_data

            if applied:
                # 走撤销栈：OCR/翻译结果可 Ctrl+Z，且切图时"未保存"检测能感知到
                from .commands import MultiRegionUpdateCommand

                fields = (
                    ["translation", "translation_raw", "translation_rich"]
                    if request.field_name == "translation"
                    else [request.field_name]
                )
                old_regions = self.model.get_regions()
                new_regions = list(old_regions)
                for index, new_region_data in applied.items():
                    new_regions[index] = new_region_data
                description = (
                    "OCR Update" if request.task_kind == "ocr" else "Translation Update"
                )
                command = MultiRegionUpdateCommand(
                    self.model,
                    old_regions,
                    new_regions,
                    description=description,
                    fields=fields,
                    source="async",
                )
                if command.has_changes():
                    self.execute_command(command)
                applied_count = len(applied)
        except Exception as exc:
            self.logger.error(
                "Failed to apply async region updates: %s", exc, exc_info=True
            )
            skipped_count = (
                len(request.updates)
                if isinstance(request, _AsyncRegionUpdateRequest)
                else 0
            )
        finally:
            if isinstance(request, _AsyncRegionUpdateRequest):
                self._finish_async_region_update(
                    request.task_kind,
                    applied_count=applied_count,
                    skipped_count=skipped_count,
                    error_count=request.error_count,
                )

    @pyqtSlot(str, str)
    def _on_ocr_finished(self, status: str, message: str):
        """OCR完成后在主线程处理Toast。"""
        self._finalize_progress_toast("_ocr_toast", status, message)

    @pyqtSlot(str, str)
    def _on_translation_finished(self, status: str, message: str):
        """翻译完成后在主线程处理Toast。"""
        self._finalize_progress_toast("_translation_toast", status, message)

    async def _async_ocr_task(
        self, image, regions_to_process, region_ids, ocr_config, *, document_id=None
    ):
        pending_updates: list[tuple[int, str]] = []
        error_count = 0
        for i, region_data in enumerate(regions_to_process):
            try:
                ocr_result = await self.ocr_service.recognize_region(
                    image, region_data, config=ocr_config
                )
                if ocr_result and ocr_result.text:
                    pending_updates.append((region_ids[i], ocr_result.text))
            except Exception as e:
                self.logger.error(f"OCR failed: {e}")
                error_count += 1

        if document_id is not None and self.model.get_document_id() != document_id:
            return

        if pending_updates:
            self._queue_async_region_updates(
                pending_updates,
                field_name="text",
                task_kind="ocr",
                error_count=error_count,
                document_id=document_id,
            )
            return

        if error_count > 0:
            self._ocr_finished.emit("error", "识别失败")
            return
        self._ocr_finished.emit("warning", "未识别到可更新的文本")

    @pyqtSlot()
    def run_translation_for_selection(self):
        selected_indices = self.model.get_selection()
        if not selected_indices:
            return
        image = self.model.get_image()
        if not image:
            return

        all_regions = self.model.get_regions()
        valid_indices = [
            index for index in selected_indices if 0 <= index < len(all_regions)
        ]
        if not valid_indices:
            return

        selected_regions_data = []
        texts_to_translate = []
        region_ids = []
        for index in valid_indices:
            region_data = copy.deepcopy(all_regions[index])
            raw_text = region_data.get("text")
            text = raw_text if isinstance(raw_text, str) else str(raw_text or "")
            if not text.strip():
                continue
            selected_regions_data.append(region_data)
            texts_to_translate.append(text)
            region_ids.append(self.model.get_region_id(index))

        if not texts_to_translate:
            self._translation_finished.emit("warning", "未生成可应用的翻译结果")
            return

        translator_to_use = None
        target_lang_to_use = None

        property_panel = self.get_property_panel()
        if property_panel is not None:
            selected_translator = property_panel.get_selected_translator()
            selected_target_lang = property_panel.get_selected_target_language()

            if selected_translator:
                from manga_translator.config import Translator

                try:
                    translator_to_use = Translator(selected_translator)
                    self.logger.info(
                        f"Using translator from property panel: {selected_translator}"
                    )
                except (ValueError, AttributeError) as e:
                    self.logger.warning(
                        f"Invalid translator selection '{selected_translator}', using default: {e}"
                    )

            if selected_target_lang:
                target_lang_to_use = selected_target_lang
                self.logger.info(
                    f"Using target language from property panel: {selected_target_lang}"
                )

        # 显示开始Toast，保存引用以便后续关闭（先关旧提示避免连续触发残留）
        self._close_progress_toast("_translation_toast")
        toast_manager = self.get_toast_manager()
        if toast_manager is not None:
            self._translation_toast = toast_manager.show_info("正在翻译...", duration=0)

        document_id = self.model.get_document_id()
        # 只传与待翻文本 1 对 1 对应的选中区域，保证 AI 断句原行数与校验下标对齐
        self.async_service.submit_task(
            self._async_translation_task(
                texts_to_translate,
                region_ids,
                image,
                selected_regions_data,
                translator_to_use,
                target_lang_to_use,
                document_id=document_id,
            )
        )

    async def _async_translation_task(
        self,
        texts,
        region_ids,
        image,
        regions,
        translator_to_use,
        target_lang_to_use,
        *,
        document_id=None,
    ):
        # 将 image 和与 texts 一一对应的选中 regions 传给翻译服务
        try:
            results = await self.translation_service.translate_text_batch(
                texts,
                translator=translator_to_use,
                target_lang=target_lang_to_use,
                image=image,
                regions=regions,
            )
            if document_id is not None and self.model.get_document_id() != document_id:
                return
            pending_updates: list[tuple[int, str]] = []
            for i, result in enumerate(results):
                if result and result.translated_text:
                    pending_updates.append((region_ids[i], result.translated_text))

            if pending_updates:
                self._queue_async_region_updates(
                    pending_updates,
                    field_name="translation",
                    task_kind="translation",
                    document_id=document_id,
                )
                return

            self._translation_finished.emit("warning", "未生成可应用的翻译结果")
        except Exception as e:
            if document_id is not None and self.model.get_document_id() != document_id:
                return
            self.logger.error(f"Translation failed: {e}", exc_info=True)
            self._translation_finished.emit("error", "翻译失败")

    @pyqtSlot(list)
    def set_selection_from_list(self, indices: list):
        """Slot to handle selection changes originating from the RegionListView."""
        self.model.set_selection(indices)

    @pyqtSlot(int, int)
    def move_region_from_list(self, source_index: int, target_index: int):
        """将译文列表的拖放操作写入模型和撤销历史。"""
        if source_index == target_index:
            return
        region_count = len(self.model.get_regions())
        if not (0 <= source_index < region_count and 0 <= target_index < region_count):
            return
        self.execute_command(
            MoveRegionCommand(
                self.model,
                source_index,
                target_index,
                description=f"Move Region {source_index} to {target_index}",
            )
        )
