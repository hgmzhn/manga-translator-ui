import copy
import hashlib
from typing import TYPE_CHECKING, Any, Dict, Optional

import numpy as np
from PyQt6.QtGui import QUndoCommand

from .document_state import nearest_source_indices, resize_mask_nearest

if TYPE_CHECKING:
    from desktop_qt_ui.editor.editor_model import EditorModel


class _PatchDeleteMarker:
    def __deepcopy__(self, memo):
        return self


_PATCH_DELETE = _PatchDeleteMarker()
_NO_MASK_CHANGE = object()


def _values_equal(left: Any, right: Any) -> bool:
    try:
        if isinstance(left, np.ndarray) or isinstance(right, np.ndarray):
            return np.array_equal(np.asarray(left), np.asarray(right))
        return left == right
    except Exception:
        return False


def _build_region_patch(old_data: Dict[str, Any], new_data: Dict[str, Any]) -> Dict[str, Any]:
    patch: Dict[str, Any] = {}
    all_keys = set(old_data.keys()) | set(new_data.keys())
    for key in all_keys:
        old_value = old_data.get(key, _PATCH_DELETE)
        new_value = new_data.get(key, _PATCH_DELETE)
        if _values_equal(old_value, new_value):
            continue
        patch[key] = _PATCH_DELETE if new_value is _PATCH_DELETE else copy.deepcopy(new_value)
    return patch


def _stable_command_id(key: str) -> int:
    """将 merge_key 稳定映射为 QUndoCommand.id 所需的整数。"""
    digest = hashlib.sha1(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], byteorder="little", signed=False) & 0x7FFFFFFF


class UpdateRegionCommand(QUndoCommand):
    """更新单个区域数据：只做 undo/redo 状态转换，通知由 EditorModel 发出。"""

    def __init__(
        self,
        model: "EditorModel",
        region_index: int,
        old_data: Dict[str, Any],
        new_data: Dict[str, Any],
        description: str = "Update Region",
        merge_key: Optional[str] = None,
    ):
        super().__init__(description)
        self._model = model
        self._index = region_index
        self._merge_key = merge_key
        self._old_data = copy.deepcopy(old_data)
        self._new_data = copy.deepcopy(new_data)
        self._old_patch = _build_region_patch(new_data, old_data)
        self._new_patch = _build_region_patch(old_data, new_data)

    def id(self) -> int:
        if not self._merge_key:
            return -1
        return _stable_command_id(self._merge_key)

    def mergeWith(self, other) -> bool:  # noqa: N802 - Qt API naming
        if not isinstance(other, UpdateRegionCommand):
            return False
        if self.id() == -1 or other.id() != self.id():
            return False
        if self._index != other._index or self._merge_key != other._merge_key:
            return False
        self._new_data = copy.deepcopy(other._new_data)
        self._old_patch = _build_region_patch(self._new_data, self._old_data)
        self._new_patch = _build_region_patch(self._old_data, self._new_data)
        self.setText(other.text())
        return True

    @staticmethod
    def _apply_patch_to_region(region_data: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
        updated = copy.deepcopy(region_data)
        for key, value in patch.items():
            if value is _PATCH_DELETE:
                updated.pop(key, None)
            else:
                updated[key] = copy.deepcopy(value)
        return updated

    def _apply_patch(self, patch: Dict[str, Any]):
        region_data = self._model.get_region_by_index(self._index)
        if region_data is None:
            return
        self._model.update_region(self._index, self._apply_patch_to_region(region_data, patch))

    def redo(self):
        self._apply_patch(self._new_patch)

    def undo(self):
        self._apply_patch(self._old_patch)


class AddRegionCommand(QUndoCommand):
    """用于添加新区域的命令。"""

    def __init__(self, model: "EditorModel", region_data: Dict[str, Any], description: str = "Add Region"):
        super().__init__(description)
        self._model = model
        self._region_data = copy.deepcopy(region_data)
        self._index: Optional[int] = None

    def redo(self):
        """执行添加操作。"""
        target_index = self._index if self._index is not None else len(self._model.get_regions())
        self._index = self._model.insert_region(target_index, copy.deepcopy(self._region_data))

    def undo(self):
        """撤销添加操作。"""
        if self._index is not None:
            self._model.remove_region(self._index)


class DeleteRegionCommand(QUndoCommand):
    """用于删除区域的命令。"""

    def __init__(
        self,
        model: "EditorModel",
        region_index: int,
        region_data: Dict[str, Any],
        description: str = "Delete Region",
        old_raw_mask: Any = _NO_MASK_CHANGE,
        new_raw_mask: Any = _NO_MASK_CHANGE,
        old_refined_mask: Any = _NO_MASK_CHANGE,
        new_refined_mask: Any = _NO_MASK_CHANGE,
    ):
        super().__init__(description)
        self._model = model
        self._index = region_index
        self._deleted_data = copy.deepcopy(region_data)
        self._old_raw_mask = self._copy_mask_value(old_raw_mask)
        self._new_raw_mask = self._copy_mask_value(new_raw_mask)
        self._old_refined_mask = self._copy_mask_value(old_refined_mask)
        self._new_refined_mask = self._copy_mask_value(new_refined_mask)

    @staticmethod
    def _copy_mask_value(value):
        if value is _NO_MASK_CHANGE:
            return value
        return None if value is None else np.array(value, copy=True)

    def _apply_masks(self, raw_mask, refined_mask) -> None:
        masks: Dict[str, Any] = {}
        if raw_mask is not _NO_MASK_CHANGE:
            masks["raw"] = self._copy_mask_value(raw_mask)
        if refined_mask is not _NO_MASK_CHANGE:
            masks["refined"] = self._copy_mask_value(refined_mask)
        if masks:
            self._model.set_masks(**masks)

    def redo(self):
        """执行删除操作。"""
        self._model.remove_region(self._index)
        self._apply_masks(self._new_raw_mask, self._new_refined_mask)

    def undo(self):
        """撤销删除操作。"""
        self._index = self._model.insert_region(self._index, copy.deepcopy(self._deleted_data))
        self._apply_masks(self._old_raw_mask, self._old_refined_mask)
        self._model.set_selection([self._index])


class MoveRegionCommand(QUndoCommand):
    """调整区域顺序，同时支持撤销和重做。"""

    def __init__(
        self,
        model: "EditorModel",
        source_index: int,
        target_index: int,
        description: str = "Move Region",
    ):
        super().__init__(description)
        self._model = model
        self._source_index = int(source_index)
        self._target_index = int(target_index)

    def redo(self):
        self._model.move_region(self._source_index, self._target_index)

    def undo(self):
        self._model.move_region(self._target_index, self._source_index)


class MaskEditCommand(QUndoCommand):
    """用于处理蒙版编辑的命令。"""

    def __init__(self, model: "EditorModel", old_mask: np.ndarray, new_mask: np.ndarray, repair_mask: Optional[np.ndarray] = None):
        super().__init__("Edit Mask")
        self._model = model
        self._mask_shape: Optional[tuple[int, int]] = None
        self._bounds: Optional[tuple[int, int, int, int]] = None
        self._old_patch: Optional[np.ndarray] = None
        self._new_patch: Optional[np.ndarray] = None
        self._full_old_mask: Optional[np.ndarray] = None
        self._full_new_mask: Optional[np.ndarray] = None
        self._repair_mask = self._normalize_mask(repair_mask)

        old_mask_np = self._normalize_mask(old_mask)
        new_mask_np = self._normalize_mask(new_mask)

        reference_shape = None
        if old_mask_np is not None:
            reference_shape = old_mask_np.shape
        elif new_mask_np is not None:
            reference_shape = new_mask_np.shape

        if reference_shape is None:
            return

        if old_mask_np is None:
            old_mask_np = np.zeros(reference_shape, dtype=np.uint8)
        if new_mask_np is None:
            new_mask_np = np.zeros(reference_shape, dtype=np.uint8)

        if old_mask_np.shape != new_mask_np.shape:
            self._full_old_mask = old_mask_np.copy()
            self._full_new_mask = new_mask_np.copy()
            return

        # 传入的蒙版分辨率与模型现状不同，说明这次编辑顺带统一了蒙版尺寸
        # （例如已有蒙版是半尺寸、按源图重建）。此时 patch 路径会在 redo 时
        # 按旧分辨率重建而丢掉其余像素，必须整块替换。
        model_mask = self._model.get_refined_mask()
        if model_mask is not None:
            model_shape = np.asarray(model_mask).shape[:2]
            if model_shape != old_mask_np.shape:
                self._full_old_mask = old_mask_np.copy()
                self._full_new_mask = new_mask_np.copy()
                return

        self._mask_shape = old_mask_np.shape
        diff = old_mask_np != new_mask_np
        if not np.any(diff):
            self._full_old_mask = old_mask_np.copy()
            self._full_new_mask = new_mask_np.copy()
            return

        coords = np.where(diff)
        y_min = int(np.min(coords[0]))
        y_max = int(np.max(coords[0])) + 1
        x_min = int(np.min(coords[1]))
        x_max = int(np.max(coords[1])) + 1
        self._bounds = (y_min, y_max, x_min, x_max)
        self._old_patch = old_mask_np[y_min:y_max, x_min:x_max].copy()
        self._new_patch = new_mask_np[y_min:y_max, x_min:x_max].copy()

    @staticmethod
    def _normalize_mask(mask: Optional[np.ndarray]) -> Optional[np.ndarray]:
        if mask is None:
            return None
        mask_np = np.array(mask, copy=False)
        if mask_np.ndim == 3:
            mask_np = mask_np[:, :, 0]
        return np.where(mask_np > 0, 255, 0).astype(np.uint8, copy=False)

    def _apply_mask(self, full_mask: Optional[np.ndarray], patch: Optional[np.ndarray], repair: Optional[np.ndarray] = None) -> None:
        if full_mask is not None:
            full_mask_np = self._normalize_mask(full_mask)
            if full_mask_np is not None:
                repair = self._adapt_repair_mask(repair, full_mask_np.shape)
            self._model.set_refined_mask(full_mask.copy(), repair=repair)
            return

        if self._mask_shape is None:
            self._model.set_refined_mask(None)
            return

        current_mask = self._normalize_mask(self._model.get_refined_mask())
        if current_mask is None:
            current_mask = np.zeros(self._mask_shape, dtype=np.uint8)
        else:
            current_mask = current_mask.copy()

        if self._bounds is not None and patch is not None:
            bounds = self._bounds
            target_patch = patch
            if current_mask.shape != self._mask_shape:
                # 命令建好之后蒙版被统一过分辨率（例如区域操作把半尺寸蒙版放大到
                # 源图尺寸）。按旧分辨率重建零图会让 patch 之外的笔画全部消失——
                # 先撤销区域操作、再撤销画笔命令就会踩到。改为把 patch 按比例映射
                # 到当前分辨率，其余像素原样保留。
                bounds = self._scale_bounds(bounds, self._mask_shape, current_mask.shape)
                target_patch = self._resize_patch(
                    patch, self._bounds, bounds, self._mask_shape, current_mask.shape
                )
            y_min, y_max, x_min, x_max = bounds
            # 空区间＝缩小比例下这段 patch 整个压在两个目标像素之间，没有目标
            # 像素取样自它；写进去会改到取样自别处的邻居笔画，直接跳过。
            if y_max > y_min and x_max > x_min:
                current_mask[y_min:y_max, x_min:x_max] = target_patch

        # repair_mask 是整张笔画蒙版，同样停留在旧分辨率。直接原样传下去会撞上
        # replace_masks() 的尺寸检查（repair mask must match the effective mask），
        # 让重做直接抛异常，所以一并映射到当前分辨率。
        repair = self._adapt_repair_mask(repair, current_mask.shape)
        self._model.set_refined_mask(current_mask, repair=repair)

    @staticmethod
    def _scale_bounds(
        bounds: tuple, src_shape: tuple, dst_shape: tuple
    ) -> tuple:
        """把 patch 边界从源分辨率映射到目标分辨率，并夹在画布内。

        用 ``ceil`` 取两端：最近邻缩放时目标行 ``r`` 对应源行
        ``r * src / dst``，向下取整后正好落进 ``[min, max)`` 的第一行就是
        ``ceil(min * dst / src)``，用 ``round`` 会漏掉边界上的那一列/行。

        除法走整数（``(a * dst + src - 1) // src``）。浮点会漂：100→110 时
        ``50 * 1.1`` 是 ``55.00000000000001``，``ceil`` 得 56，补丁起点被推后
        一列，那一列的笔画撤销时清不掉。

        缩小比例（100→50）下一格宽的笔画可能整个落在两个目标像素之间，此时返回
        空区间是正确结果：没有任何目标像素取样自这段源像素，强行撑成 1 像素会把
        补丁写到取样的源像素之外，改到邻居的笔画。调用方遇到空区间应跳过写入。
        """
        y_min, y_max, x_min, x_max = bounds
        src_h, src_w = max(1, int(src_shape[0])), max(1, int(src_shape[1]))
        dst_h, dst_w = int(dst_shape[0]), int(dst_shape[1])

        def _ceil_div(a: float, src: int, dst: int) -> int:
            # ceil(a * dst / src)，a 可能为负（边界被外部夹过），统一用整数算
            num = int(round(a)) * dst
            return -((-num) // src)

        new_y_min = min(dst_h, max(0, _ceil_div(y_min, src_h, dst_h)))
        new_y_max = min(dst_h, max(new_y_min, _ceil_div(y_max, src_h, dst_h)))
        new_x_min = min(dst_w, max(0, _ceil_div(x_min, src_w, dst_w)))
        new_x_max = min(dst_w, max(new_x_min, _ceil_div(x_max, src_w, dst_w)))
        return new_y_min, new_y_max, new_x_min, new_x_max

    @staticmethod
    def _resize_patch(
        patch: np.ndarray,
        src_bounds: tuple,
        dst_bounds: tuple,
        src_shape: tuple,
        dst_shape: tuple,
    ) -> np.ndarray:
        """把 patch 从旧分辨率映射到当前分辨率（最近邻，二值蒙版避免插值）。

        取样位置按目标像素在**整张旧蒙版**里的坐标算，不能按 patch 自身宽高
        重算比例：非整数比例下两者会错开一格（例如宽 50→80、旧 patch 列
        ``[11,14)`` 映射到 ``[18,23)``，目标列 21 应取旧列 13=13，而按 patch
        局部比例算会取到旧列 12），撤销时就会漏掉或错放笔画。
        """
        src_h, src_w = src_shape
        dst_h, dst_w = dst_shape
        y_min, y_max, x_min, x_max = dst_bounds
        src_y_min, _src_y_max, src_x_min, _src_x_max = src_bounds
        if y_max <= y_min or x_max <= x_min:
            return patch

        rows = nearest_source_indices(src_h, dst_h)[y_min:y_max] - src_y_min
        cols = nearest_source_indices(src_w, dst_w)[x_min:x_max] - src_x_min
        rows = np.clip(rows, 0, max(0, patch.shape[0] - 1))
        cols = np.clip(cols, 0, max(0, patch.shape[1] - 1))
        return patch[rows][:, cols]

    @classmethod
    def _adapt_repair_mask(
        cls, repair: Optional[np.ndarray], shape: tuple
    ) -> Optional[np.ndarray]:
        """把 repair_mask 缩放到当前蒙版尺寸；尺寸一致时原样返回。"""
        if repair is None:
            return None
        repair_np = cls._normalize_mask(repair)
        if repair_np is None or repair_np.shape == shape:
            return repair
        return cls._resize_mask(repair_np, repair_np.shape, shape)

    @staticmethod
    def _resize_mask(mask: np.ndarray, src_shape: tuple, dst_shape: tuple) -> np.ndarray:
        """整张二值蒙版的最近邻缩放（采样规则与蒙版归一化一致）。"""
        return resize_mask_nearest(mask, tuple(dst_shape))

    def redo(self):
        self._apply_mask(self._full_new_mask, self._new_patch, self._repair_mask)

    def undo(self):
        self._apply_mask(self._full_old_mask, self._old_patch)


class PaintOverlayEditCommand(QUndoCommand):
    """用于彩色画笔/印章图层编辑的撤销/重做命令。

    图层为 RGBA uint8 数组（H, W, 4）。为了减少内存，只记录变化包围盒内的像素。
    layer='paint' 作用于画笔层，layer='stamp' 作用于印章层。
    """

    def __init__(
        self,
        model: "EditorModel",
        old_overlay: Optional[np.ndarray],
        new_overlay: Optional[np.ndarray],
        layer: str = "paint",
    ):
        super().__init__("Stamp Overlay Edit" if layer == "stamp" else "Paint Overlay Edit")
        self._model = model
        self._layer = layer
        self._shape: Optional[tuple[int, int, int]] = None
        self._bounds: Optional[tuple[int, int, int, int]] = None
        self._old_patch: Optional[np.ndarray] = None
        self._new_patch: Optional[np.ndarray] = None
        self._full_old: Optional[np.ndarray] = None
        self._full_new: Optional[np.ndarray] = None

        old_arr = self._normalize_overlay(old_overlay)
        new_arr = self._normalize_overlay(new_overlay)

        reference_shape = None
        if old_arr is not None:
            reference_shape = old_arr.shape
        elif new_arr is not None:
            reference_shape = new_arr.shape
        if reference_shape is None:
            return

        if old_arr is None:
            old_arr = np.zeros(reference_shape, dtype=np.uint8)
        if new_arr is None:
            new_arr = np.zeros(reference_shape, dtype=np.uint8)

        if old_arr.shape != new_arr.shape:
            self._full_old = old_arr.copy()
            self._full_new = new_arr.copy()
            return

        self._shape = old_arr.shape
        diff = np.any(old_arr != new_arr, axis=2)
        if not np.any(diff):
            return

        coords = np.where(diff)
        y_min = int(np.min(coords[0]))
        y_max = int(np.max(coords[0])) + 1
        x_min = int(np.min(coords[1]))
        x_max = int(np.max(coords[1])) + 1
        self._bounds = (y_min, y_max, x_min, x_max)
        self._old_patch = old_arr[y_min:y_max, x_min:x_max].copy()
        self._new_patch = new_arr[y_min:y_max, x_min:x_max].copy()

    @staticmethod
    def _normalize_overlay(overlay: Optional[np.ndarray]) -> Optional[np.ndarray]:
        if overlay is None:
            return None
        arr = np.asarray(overlay)
        if arr.ndim == 2:
            rgba = np.zeros((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
            rgba[..., 3] = arr.astype(np.uint8)
            return rgba
        if arr.ndim == 3 and arr.shape[2] == 3:
            rgba = np.concatenate([arr.astype(np.uint8), np.full((arr.shape[0], arr.shape[1], 1), 255, dtype=np.uint8)], axis=2)
            return rgba
        if arr.ndim == 3 and arr.shape[2] == 4:
            return arr.astype(np.uint8, copy=False)
        return None

    def _set_layer_image(self, image: Optional[np.ndarray]) -> None:
        if self._layer == "stamp":
            self._model.set_stamp_overlay_image(image)
        else:
            self._model.set_paint_overlay_image(image)

    def _get_layer_image(self):
        if self._layer == "stamp":
            return self._model.get_stamp_overlay_image()
        return self._model.get_paint_overlay_image()

    def _apply(self, full: Optional[np.ndarray], patch: Optional[np.ndarray]) -> None:
        if full is not None:
            self._set_layer_image(full.copy())
            return

        if self._shape is None:
            self._set_layer_image(None)
            return

        current = self._normalize_overlay(self._get_layer_image())
        if current is None or current.shape != self._shape:
            current = np.zeros(self._shape, dtype=np.uint8)
        else:
            current = current.copy()

        if self._bounds is not None and patch is not None:
            y_min, y_max, x_min, x_max = self._bounds
            current[y_min:y_max, x_min:x_max] = patch

        # 如果图层全透明，降级为 None 以节省内存
        if not np.any(current[..., 3]):
            self._set_layer_image(None)
        else:
            self._set_layer_image(current)

    def redo(self):
        self._apply(self._full_new, self._new_patch)

    def undo(self):
        self._apply(self._full_old, self._old_patch)


class MultiRegionUpdateCommand(QUndoCommand):
    """批量更新多条 region：构造时按索引提取 patch，redo/undo 经 update_regions 一次通知。"""

    def __init__(
        self,
        model: "EditorModel",
        old_regions: list[dict],
        new_regions: list[dict],
        description: str = "Batch Update Regions",
        fields: Optional[list[str]] = None,
        source: str = "",
    ):
        super().__init__(description)
        if len(old_regions) != len(new_regions):
            raise ValueError("MultiRegionUpdateCommand requires old_regions and new_regions to have the same length")
        self._model = model
        self._fields = fields
        self._source = source
        # index → (old_patch, new_patch)，只保存有实际差异的条目
        self._patches: Dict[int, tuple[Dict[str, Any], Dict[str, Any]]] = {}
        for index, (old_data, new_data) in enumerate(zip(old_regions, new_regions)):
            new_patch = _build_region_patch(old_data, new_data)
            if not new_patch:
                continue
            self._patches[index] = (_build_region_patch(new_data, old_data), new_patch)

    def has_changes(self) -> bool:
        return bool(self._patches)

    def _apply(self, patch_slot: int) -> None:
        updates: Dict[int, Dict[str, Any]] = {}
        for index, patches in self._patches.items():
            region_data = self._model.get_region_by_index(index)
            if region_data is None:
                continue
            updates[index] = UpdateRegionCommand._apply_patch_to_region(region_data, patches[patch_slot])
        if updates:
            self._model.update_regions(updates, fields=self._fields, source=self._source)

    def redo(self):
        self._apply(1)

    def undo(self):
        self._apply(0)


class PasteOverlaysReplaceCommand(QUndoCommand):
    """整表替换贴片列表的 undo/redo（保存 before/after 快照）。

    通知统一由 :meth:`EditorModel.set_paste_overlays` 广播（经
    ``paste_overlays_changed`` 信号），本命令只做文档状态转换，不直接触碰视图。
    """

    def __init__(
        self,
        model: "EditorModel",
        before: list[dict],
        after: list[dict],
        description: str = "Edit Paste Overlay",
    ):
        super().__init__(description)
        self._model = model
        self._before = copy.deepcopy(before)
        self._after = copy.deepcopy(after)

    def redo(self):
        self._model.set_paste_overlays(self._after)

    def undo(self):
        self._model.set_paste_overlays(self._before)
