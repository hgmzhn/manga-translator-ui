from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from .core.types import MaskType
from .document_state import (
    _UNSET,
    DisplayLayers,
    DocumentSnapshot,
    ExportBase,
    MaskMutation,
)
from .inpaint_state import InpaintArtifact, InpaintKey
from .region_change import RegionChange
from .session import EditorSession


class EditorModel(QObject):
    """Qt event boundary over the session-owned document aggregate."""

    regions_changed = pyqtSignal(object)
    raw_mask_changed = pyqtSignal(object)
    refined_mask_changed = pyqtSignal(object)
    effective_mask_delta_changed = pyqtSignal(object, object)
    display_mask_type_changed = pyqtSignal(str)
    selection_changed = pyqtSignal(list)
    display_layers_changed = pyqtSignal(object)
    compare_image_changed = pyqtSignal(object)
    region_display_mode_changed = pyqtSignal(str)
    original_image_alpha_changed = pyqtSignal(float)
    active_tool_changed = pyqtSignal(str)
    brush_size_changed = pyqtSignal(int)
    eraser_size_changed = pyqtSignal(int)
    brush_color_changed = pyqtSignal(str)
    paint_overlay_changed = pyqtSignal(object)
    stamp_overlay_changed = pyqtSignal(object)
    paste_overlays_changed = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.session = EditorSession()

    def get_document_id(self) -> int:
        return self.session.get_document_id()

    def get_document_identity(self) -> Optional[tuple[int, str]]:
        return self.session.get_document_identity()

    def get_mask_revision(self) -> int:
        return self.session.get_mask_revision()

    def get_ready_inpaint_artifact(self) -> Optional[InpaintArtifact]:
        return self.session.get_ready_inpaint_artifact()

    def get_committed_inpaint_artifact(self) -> Optional[InpaintArtifact]:
        return self.session.get_committed_inpaint_artifact()

    def get_active_inpaint_future(self) -> Any:
        return self.session.get_active_inpaint_future()

    def get_inpaint_key(self) -> InpaintKey:
        return self.session.get_inpaint_key()

    def _emit_document_projection(self) -> None:
        self.original_image_alpha_changed.emit(self.get_original_image_alpha())
        self.display_layers_changed.emit(self.get_display_layers())
        self.compare_image_changed.emit(self.get_compare_image())
        self.regions_changed.emit(RegionChange.reset())
        self.raw_mask_changed.emit(self.get_raw_mask())
        self.refined_mask_changed.emit(self.get_refined_mask())
        self.paint_overlay_changed.emit(self.get_paint_overlay_image())
        self.stamp_overlay_changed.emit(self.get_stamp_overlay_image())
        self.paste_overlays_changed.emit(self.get_paste_overlays())
        self.selection_changed.emit(self.get_selection())

    def apply_document_snapshot(self, snapshot: DocumentSnapshot) -> None:
        self.session.load_document(snapshot)
        self._emit_document_projection()

    def clear_document(self) -> None:
        self.session.clear_document()
        self._emit_document_projection()

    def get_source_image_path(self) -> Optional[str]:
        return self.session.get_source_image_path()

    def get_image(self) -> Optional[Any]:
        return self.session.get_image()

    def get_source_rgb(self) -> Optional[Any]:
        return self.session.get_source_rgb()

    def get_source_qimage(self) -> Any:
        return self.session.get_source_qimage()

    def get_display_layers(self) -> Optional[DisplayLayers]:
        return self.session.get_display_layers()

    def get_export_base(self) -> Optional[ExportBase]:
        return self.session.get_export_base()

    def update_region(
        self,
        index: int,
        region: Dict[str, Any],
        *,
        fields: Iterable[str] | None = None,
        source: str = "",
    ) -> None:
        if self.session.update_region(index, region):
            self.regions_changed.emit(
                RegionChange.updated([index], fields=fields, source=source)
            )

    def update_regions(
        self,
        updates: Dict[int, Dict[str, Any]],
        *,
        fields: Iterable[str] | None = None,
        source: str = "",
    ) -> None:
        applied: list[int] = []
        for index, region in sorted(updates.items()):
            if self.session.update_region(index, region):
                applied.append(index)
        if applied:
            self.regions_changed.emit(
                RegionChange.updated(applied, fields=fields, source=source)
            )

    def insert_region(self, index: int, region: Dict[str, Any]) -> int:
        previous_selection = self.get_selection()
        insert_at = self.session.insert_region(index, region)
        self.regions_changed.emit(RegionChange.inserted([insert_at]))
        current_selection = self.get_selection()
        if current_selection != previous_selection:
            self.selection_changed.emit(current_selection)
        return insert_at

    def remove_region(self, index: int) -> Optional[Dict[str, Any]]:
        previous_selection = self.get_selection()
        removed = self.session.remove_region(index)
        if removed is not None:
            self.regions_changed.emit(RegionChange.removed([index]))
            current_selection = self.get_selection()
            if current_selection != previous_selection:
                self.selection_changed.emit(current_selection)
        return removed

    def move_region(self, source_index: int, target_index: int) -> Optional[int]:
        previous_selection = self.get_selection()
        moved_to = self.session.move_region(source_index, target_index)
        if moved_to is None:
            return None
        if moved_to != source_index:
            self.regions_changed.emit(RegionChange.reset(source="reorder"))
            current_selection = self.get_selection()
            if current_selection != previous_selection:
                self.selection_changed.emit(current_selection)
        return moved_to

    def replace_regions(self, regions: List[Dict[str, Any]]) -> None:
        previous_selection = self.get_selection()
        self.session.set_regions(regions)
        self.regions_changed.emit(RegionChange.reset())
        if self.get_selection() != previous_selection:
            self.selection_changed.emit(self.get_selection())

    def refresh_regions(self) -> None:
        self.regions_changed.emit(RegionChange.reset())

    def store_derived_regions(self, updates: Dict[int, Dict[str, Any]]) -> None:
        self.session.store_derived_regions(updates)

    def get_region_id(self, index: int) -> Optional[int]:
        return self.session.get_region_id(index)

    def find_region_index(self, region_id: int) -> Optional[int]:
        return self.session.find_region_index(region_id)

    def get_regions(self) -> List[Dict[str, Any]]:
        return self.session.get_regions()

    def get_region_by_index(self, index: int) -> Optional[Dict[str, Any]]:
        return self.session.get_region_by_index(index)

    def set_masks(
        self,
        *,
        raw: Any = _UNSET,
        refined: Any = _UNSET,
        repair: Any = _UNSET,
    ) -> MaskMutation:
        mutation = self.session.replace_masks(raw=raw, refined=refined, repair=repair)
        if mutation.raw_changed:
            self.raw_mask_changed.emit(mutation.raw)
        if mutation.refined_changed:
            self.refined_mask_changed.emit(mutation.refined)
            if self.session.get_display_mask_type() == "refined":
                self.display_mask_type_changed.emit("refined")
        if mutation.delta is not None:
            self.display_layers_changed.emit(self.get_display_layers())
            self.effective_mask_delta_changed.emit(mutation.effective, mutation.delta)
        return mutation

    def set_raw_mask(self, mask: Any) -> MaskMutation:
        return self.set_masks(raw=mask)

    def get_raw_mask(self) -> Optional[Any]:
        return self.session.get_mask(MaskType.RAW)

    def set_refined_mask(self, mask: Any, *, repair: Any = _UNSET) -> MaskMutation:
        return self.set_masks(refined=mask, repair=repair)

    def get_refined_mask(self) -> Optional[Any]:
        return self.session.get_mask(MaskType.REFINED)

    def get_effective_mask(self) -> Optional[Any]:
        return self.session.get_effective_mask()

    def set_display_mask_type(self, mask_type: str):
        if self.session.set_display_mask_type(mask_type):
            self.display_mask_type_changed.emit(mask_type)

    def get_display_mask_type(self) -> str:
        return self.session.get_display_mask_type()

    def set_selection(self, indices: List[int]):
        if self.session.set_selection(indices):
            self.selection_changed.emit(self.session.get_selection())

    def get_selection(self) -> List[int]:
        return self.session.get_selection()

    def begin_inpaint(self, key: InpaintKey, future: Any) -> bool:
        return self.session.begin_inpaint(key, future)

    def fail_inpaint(self, key: InpaintKey) -> bool:
        return self.session.fail_inpaint(key)

    def install_inpaint_artifact(self, artifact: InpaintArtifact) -> bool:
        if not self.session.install_inpaint_artifact(artifact):
            return False
        self.display_layers_changed.emit(self.get_display_layers())
        return True

    def is_inpaint_image_persisted(self, image: Any, target_path: str) -> bool:
        return self.session.is_inpaint_image_persisted(image, target_path)

    def mark_inpaint_image_persisted(
        self,
        image: Any,
        target_path: str,
        file_signature: Optional[tuple[int, int]] = None,
    ) -> None:
        self.session.mark_inpaint_image_persisted(
            image, target_path, file_signature=file_signature
        )

    def clear_persisted_inpaint(self) -> None:
        self.session.clear_persisted_inpaint()

    def set_compare_image(self, image: Any):
        if self.session.set_compare_image(image):
            self.compare_image_changed.emit(image)

    def get_compare_image(self) -> Optional[Any]:
        return self.session.get_compare_image()

    def set_region_display_mode(self, mode: str):
        if self.session.set_region_display_mode(mode):
            self.region_display_mode_changed.emit(mode)

    def get_region_display_mode(self) -> str:
        return self.session.get_region_display_mode()

    def set_original_image_alpha_override(self, alpha: float):
        if self.session.set_original_image_alpha_override(alpha):
            self.original_image_alpha_changed.emit(self.get_original_image_alpha())
            self.display_layers_changed.emit(self.get_display_layers())

    def get_original_image_alpha(self) -> float:
        return self.session.get_original_image_alpha()

    def set_active_tool(self, tool: str):
        """设置活动工具并在成功变更时发出 active_tool_changed 信号。"""
        if self.session.set_active_tool(tool):
            self.active_tool_changed.emit(tool)

    def get_active_tool(self) -> str:
        """获取当前活动工具名称。"""
        return self.session.get_active_tool()

    def set_active_group(self, group: str):
        """切换当前活动工具组，并在有效尺寸变化时通知。"""
        previous_size = self.get_active_brush_size()
        if self.session.set_active_group(group):
            new_size = self.get_active_brush_size()
            if new_size != previous_size:
                if self.is_eraser_tool():
                    self.eraser_size_changed.emit(new_size)
                else:
                    self.brush_size_changed.emit(new_size)

    def get_active_group(self) -> str:
        """获取当前活动工具组。"""
        return self.session.get_active_group()

    def set_brush_size(self, size: int, group: Optional[str] = None):
        """设置画笔大小并在成功变更时发出通知信号。"""
        if self.session.set_brush_size(size, group):
            self.brush_size_changed.emit(size)

    def get_brush_size(self, group: Optional[str] = None) -> int:
        """获取指定工具组（默认当前活动组）的画笔大小。"""
        return self.session.get_brush_size(group)

    def set_eraser_size(self, size: int, group: Optional[str] = None):
        """设置橡皮擦大小并在成功变更时发出通知信号。"""
        if self.session.set_eraser_size(size, group):
            self.eraser_size_changed.emit(size)

    def get_eraser_size(self, group: Optional[str] = None) -> int:
        """获取指定工具组（默认当前活动组）的橡皮擦大小。"""
        return self.session.get_eraser_size(group)

    def is_eraser_tool(self, tool: Optional[str] = None) -> bool:
        """判断工具是否为橡皮擦类工具。"""
        return self.session.is_eraser_tool(tool)

    def get_active_brush_size(self) -> int:
        """获取当前活动工具的笔刷尺寸。"""
        return self.session.get_active_brush_size()

    def set_active_brush_size(self, size: int):
        """设置当前活动工具的笔刷尺寸。"""
        if self.is_eraser_tool():
            self.set_eraser_size(size)
        else:
            self.set_brush_size(size)

    def set_brush_color(self, color: str):
        if self.session.set_brush_color(color):
            self.brush_color_changed.emit(self.session.get_brush_color())

    def get_brush_color(self) -> str:
        return self.session.get_brush_color()

    def set_paint_overlay_path(self, path: Optional[str]):
        self.session.set_paint_overlay_path(path)

    def get_paint_overlay_path(self) -> Optional[str]:
        return self.session.get_paint_overlay_path()

    def set_paint_overlay_image(self, image: Any):
        if self.session.set_paint_overlay_image(image):
            self.paint_overlay_changed.emit(self.get_paint_overlay_image())

    def get_paint_overlay_image(self) -> Optional[Any]:
        return self.session.get_paint_overlay_image()

    def set_stamp_overlay_image(self, image: Any):
        if self.session.set_stamp_overlay_image(image):
            self.stamp_overlay_changed.emit(self.get_stamp_overlay_image())

    def get_stamp_overlay_image(self) -> Optional[Any]:
        return self.session.get_stamp_overlay_image()

    def get_paste_overlays(self) -> List[Dict[str, Any]]:
        return self.session.get_paste_overlays()

    def is_detect_only(self) -> bool:
        return self.session.is_detect_only()

    def set_detect_only(self, value: bool) -> None:
        self.session.set_detect_only(value)

    def set_paste_overlays(self, overlays: List[Dict[str, Any]]) -> None:
        """规范化并整表替换贴片列表；变化时广播 paste_overlays_changed。"""
        if self.session.set_paste_overlays(overlays):
            self.paste_overlays_changed.emit(self.get_paste_overlays())
