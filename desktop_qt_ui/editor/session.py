from __future__ import annotations

import copy
from typing import Any, Optional

from .core.types import MaskType
from .document_state import (
    _UNSET,
    DisplayLayers,
    DocumentLoadFailure,
    DocumentSnapshot,
    EditorDocument,
    EditorWorkspaceState,
    ExportBase,
    LoadedInpaintSidecar,
    MaskMutation,
    _arrays_equal,
)
from .inpaint_state import InpaintArtifact, InpaintKey


class EditorSession:
    """Single owner of the active document and persistent editor workspace state."""

    def __init__(self):
        self._workspace = EditorWorkspaceState()
        self._document: Optional[EditorDocument] = None
        self._next_document_id = 0

    def _allocate_document_id(self) -> int:
        self._next_document_id += 1
        return self._next_document_id

    def _discard_document(self) -> None:
        document = self._document
        self._document = None
        self._workspace.selected_region_ids.clear()
        if document is not None:
            document.inpaint.invalidate(clear_committed=True)

    def load_document(self, snapshot: DocumentSnapshot) -> None:
        """Replace the active document as one identity-scoped state transition."""
        self._discard_document()
        document_id = self._allocate_document_id()
        self._document = EditorDocument.from_snapshot(document_id, snapshot)

    def clear_document(self) -> None:
        self._discard_document()
        self._allocate_document_id()

    def get_document_identity(self) -> Optional[tuple[int, str]]:
        document = self._document
        if document is None:
            return None
        return document.document_id, document.source_path

    def get_document_id(self) -> int:
        document = self._document
        return self._next_document_id if document is None else document.document_id

    def get_mask_revision(self) -> int:
        document = self._document
        return 0 if document is None else document.mask_revision

    def get_source_image_path(self) -> Optional[str]:
        document = self._document
        return None if document is None else document.source_path

    def is_detect_only(self) -> bool:
        document = self._document
        return False if document is None else bool(document.detect_only)

    def set_detect_only(self, value: bool) -> None:
        document = self._document
        if document is not None:
            document.detect_only = bool(value)

    def get_image(self) -> Any:
        document = self._document
        return None if document is None else document.source_image

    def get_source_rgb(self) -> Any:
        document = self._document
        return None if document is None else document.source_rgb()

    def get_source_qimage(self) -> Any:
        document = self._document
        return None if document is None else document.source_qimage

    def get_compare_image(self) -> Any:
        document = self._document
        return None if document is None else document.compare_image

    def set_compare_image(self, image: Any) -> bool:
        document = self._document
        if document is None or image is document.compare_image:
            return False
        document.compare_image = image
        return True

    def set_regions(self, regions: list[dict]) -> None:
        document = self._document
        if document is None:
            return
        document.replace_regions(regions)
        self._workspace.selected_region_ids.clear()

    def update_region(self, index: int, region: dict) -> bool:
        document = self._document
        if document is None or not document.regions.update(index, region):
            return False
        return True

    def insert_region(self, index: int, region: dict) -> int:
        document = self._document
        if document is None:
            raise RuntimeError("cannot insert a region without an active document")
        insert_at = document.regions.insert(index, region)
        return insert_at

    def remove_region(self, index: int) -> Optional[dict]:
        document = self._document
        if document is None:
            return None
        region_id = document.regions.region_id(index)
        removed = document.regions.remove(index)
        if removed is None:
            return None
        if region_id in self._workspace.selected_region_ids:
            self._workspace.selected_region_ids.remove(region_id)
        return removed

    def move_region(self, source_index: int, target_index: int) -> Optional[int]:
        document = self._document
        if document is None:
            return None
        moved_to = document.regions.move(source_index, target_index)
        return moved_to

    def store_derived_regions(self, updates: dict[int, dict]) -> None:
        document = self._document
        if document is None:
            return
        for index, region in updates.items():
            document.regions.update(index, region)

    def get_region_id(self, index: int) -> Optional[int]:
        document = self._document
        return None if document is None else document.regions.region_id(index)

    def find_region_index(self, region_id: int) -> Optional[int]:
        document = self._document
        return None if document is None else document.regions.index_of(region_id)

    def get_regions(self) -> list[dict]:
        document = self._document
        return [] if document is None else document.regions.snapshot()

    def get_region_by_index(self, index: int) -> Optional[dict]:
        document = self._document
        return None if document is None else document.regions.get(index)

    def set_selection(self, indices: list[int]) -> bool:
        document = self._document
        region_ids: list[int] = []
        if document is not None:
            for index in sorted(set(int(value) for value in indices)):
                region_id = document.regions.region_id(index)
                if region_id is not None:
                    region_ids.append(region_id)
        if region_ids == self._workspace.selected_region_ids:
            return False
        self._workspace.selected_region_ids = region_ids
        return True

    def get_selection(self) -> list[int]:
        document = self._document
        if document is None:
            return []
        indices = (
            document.regions.index_of(region_id)
            for region_id in self._workspace.selected_region_ids
        )
        return sorted(index for index in indices if index is not None)

    def replace_masks(
        self,
        *,
        raw: Any = _UNSET,
        refined: Any = _UNSET,
        repair: Any = _UNSET,
    ) -> MaskMutation:
        document = self._document
        if document is None:
            return MaskMutation(None, None, False, False, None, None)
        return document.replace_masks(raw=raw, refined=refined, repair=repair)

    def get_mask(self, mask_type: MaskType) -> Any:
        document = self._document
        return None if document is None else document.masks.get(mask_type)

    def get_effective_mask(self) -> Any:
        document = self._document
        return None if document is None else document.masks.effective()

    def get_inpaint_key(self) -> InpaintKey:
        document = self._document
        if document is None:
            return InpaintKey(self._next_document_id, 0)
        return document.inpaint_key()

    def get_ready_inpaint_artifact(self) -> Optional[InpaintArtifact]:
        document = self._document
        return None if document is None else document.ready_inpaint_artifact()

    def get_committed_inpaint_artifact(self) -> Optional[InpaintArtifact]:
        document = self._document
        return None if document is None else document.inpaint.committed

    def get_active_inpaint_future(self) -> Any:
        document = self._document
        if document is None:
            return None
        return document.inpaint.active_future(document.inpaint_key())

    def begin_inpaint(self, key: InpaintKey, future: Any) -> bool:
        document = self._document
        if document is None or key != document.inpaint_key():
            if future is not None and not future.done():
                future.cancel()
            return False
        return document.inpaint.begin(key, future)

    def fail_inpaint(self, key: InpaintKey) -> bool:
        document = self._document
        if document is None:
            return False
        return document.inpaint.fail(key, document.inpaint_key())

    def install_inpaint_artifact(self, artifact: InpaintArtifact) -> bool:
        document = self._document
        return bool(
            document is not None and document.install_inpaint_artifact(artifact)
        )

    def is_inpaint_image_persisted(self, image: Any, target_path: str) -> bool:
        document = self._document
        return bool(
            document is not None
            and document.is_inpaint_image_persisted(image, target_path)
        )

    def mark_inpaint_image_persisted(
        self,
        image: Any,
        target_path: str,
        file_signature: Optional[tuple[int, int]] = None,
    ) -> None:
        document = self._document
        if document is not None:
            document.mark_inpaint_image_persisted(
                image, target_path, file_signature=file_signature
            )

    def clear_persisted_inpaint(self) -> None:
        document = self._document
        if document is not None:
            document.clear_persisted_inpaint()

    def get_display_layers(self) -> Optional[DisplayLayers]:
        document = self._document
        if document is None:
            return None
        return document.display_layers(self._workspace.source_opacity)

    def get_export_base(self) -> Optional[ExportBase]:
        document = self._document
        return None if document is None else document.export_base()

    def set_display_mask_type(self, mask_type: str) -> bool:
        if mask_type not in {"raw", "refined", "none"}:
            return False
        if self._workspace.display_mask_type == mask_type:
            return False
        self._workspace.display_mask_type = mask_type
        return True

    def get_display_mask_type(self) -> str:
        return self._workspace.display_mask_type

    def set_region_display_mode(self, mode: str) -> bool:
        if self._workspace.region_display_mode == mode:
            return False
        self._workspace.region_display_mode = mode
        return True

    def get_region_display_mode(self) -> str:
        return self._workspace.region_display_mode

    def set_original_image_alpha_override(self, alpha: float) -> bool:
        return self._workspace.set_source_opacity(alpha)

    def get_original_image_alpha(self) -> float:
        return self._workspace.source_opacity

    TOOL_GROUPS = {
        "pen": "mask",
        "brush": "mask",
        "eraser": "mask",
        "paint": "paint",
        "paint_erase": "paint",
        "clone": "stamp",
        "stamp_erase": "stamp",
    }

    def set_active_tool(self, tool: str) -> bool:
        """设置当前活动工具，并同步关联的工具组（蒙版/画笔/印章）。"""
        group = self.TOOL_GROUPS.get(tool)
        if group is not None:
            self.set_active_group(group)
        if self._workspace.active_tool == tool:
            return False
        self._workspace.active_tool = tool
        return True

    def get_active_tool(self) -> str:
        """获取当前活动工具名称。"""
        return self._workspace.active_tool

    def set_active_group(self, group: str) -> bool:
        """切换当前活动工具组（mask / paint / stamp）。若数值未变返回 False。"""
        if (
            group not in ("mask", "paint", "stamp")
            or self._workspace.active_group == group
        ):
            return False
        self._workspace.active_group = group
        return True

    def get_active_group(self) -> str:
        """获取当前活动工具组（mask / paint / stamp）。"""
        return self._workspace.active_group

    def set_brush_size(self, size: int, group: Optional[str] = None) -> bool:
        """设置指定工具组（默认当前活动组）的画笔大小。若数值未变化返回 False。"""
        size = int(size)
        target_group = group or self._workspace.active_group
        if self._workspace.brush_sizes.get(target_group) == size:
            return False
        self._workspace.brush_sizes[target_group] = size
        return True

    def get_brush_size(self, group: Optional[str] = None) -> int:
        """获取指定工具组（默认当前活动组）的画笔大小。"""
        target_group = group or self._workspace.active_group
        return self._workspace.brush_sizes.get(target_group, 30)

    def set_eraser_size(self, size: int, group: Optional[str] = None) -> bool:
        """设置指定工具组（默认当前活动组）的橡皮擦大小。若数值未变化返回 False。"""
        size = int(size)
        target_group = group or self._workspace.active_group
        if self._workspace.eraser_sizes.get(target_group) == size:
            return False
        self._workspace.eraser_sizes[target_group] = size
        return True

    def get_eraser_size(self, group: Optional[str] = None) -> int:
        """获取指定工具组（默认当前活动组）的橡皮擦大小。"""
        target_group = group or self._workspace.active_group
        return self._workspace.eraser_sizes.get(target_group, 30)

    def is_eraser_tool(self, tool: Optional[str] = None) -> bool:
        """判断指定工具（默认当前活动工具）是否为橡皮擦类工具。"""
        target = self._workspace.active_tool if tool is None else tool
        return target in ("eraser", "paint_erase", "stamp_erase")

    def get_active_brush_size(self) -> int:
        """获取当前活动工具对应的尺寸（橡皮擦或画笔）。"""
        if self.is_eraser_tool():
            return self.get_eraser_size()
        return self.get_brush_size()

    def set_active_brush_size(self, size: int) -> bool:
        """设置当前活动工具对应的尺寸（橡皮擦或画笔）。"""
        if self.is_eraser_tool():
            return self.set_eraser_size(size)
        return self.set_brush_size(size)

    def set_brush_color(self, color: str) -> bool:
        value = str(color or "").strip() or "#ff0000"
        if self._workspace.brush_color == value:
            return False
        self._workspace.brush_color = value
        return True

    def get_brush_color(self) -> str:
        return self._workspace.brush_color

    def set_paint_overlay_path(self, path: Optional[str]) -> None:
        document = self._document
        if document is not None:
            document.overlays.paint_path = path

    def get_paint_overlay_path(self) -> Optional[str]:
        document = self._document
        return None if document is None else document.overlays.paint_path

    def set_paint_overlay_image(self, image: Any) -> bool:
        document = self._document
        if document is None:
            return False
        normalized = document.overlays.normalize(image)
        if _arrays_equal(document.overlays.paint, normalized):
            return False
        document.overlays.paint = normalized
        return True

    def get_paint_overlay_image(self) -> Any:
        document = self._document
        return None if document is None else document.overlays.paint

    def set_stamp_overlay_image(self, image: Any) -> bool:
        document = self._document
        if document is None:
            return False
        normalized = document.overlays.normalize(image)
        if _arrays_equal(document.overlays.stamp, normalized):
            return False
        document.overlays.stamp = normalized
        return True

    def get_stamp_overlay_image(self) -> Any:
        document = self._document
        return None if document is None else document.overlays.stamp

    def get_paste_overlays(self) -> list[dict]:
        """返回贴片列表的深拷贝（避免外部直接改动文档内状态）。"""
        document = self._document
        if document is None:
            return []
        return copy.deepcopy(document.paste_overlays)

    def set_paste_overlays(self, overlays: list[dict]) -> bool:
        """规范化并整表替换贴片列表；内容无变化时返回 False。"""
        from .paste_overlay_state import serialize_paste_overlays

        document = self._document
        if document is None:
            return False
        normalized = serialize_paste_overlays(overlays or [])
        if document.paste_overlays == normalized:
            return False
        document.paste_overlays = normalized
        return True


__all__ = [
    "DocumentLoadFailure",
    "DocumentSnapshot",
    "EditorSession",
    "LoadedInpaintSidecar",
]
