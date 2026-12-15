"""共享图像导出数据模型与二值蒙版工具（零 Qt / 零 UI 依赖）。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Literal, Optional

import numpy as np

_ALIAS_MODULES = ("core.export_models", "desktop_qt_ui.core.export_models")
_existing = next(
    (
        sys.modules[name]
        for name in _ALIAS_MODULES
        if name != __name__
        and name in sys.modules
        and hasattr(sys.modules[name], "ExportBase")
    ),
    None,
)

if _existing is not None:
    normalize_binary_mask = _existing.normalize_binary_mask
    _arrays_equal = _existing._arrays_equal
    InpaintKey = _existing.InpaintKey
    ExportBase = _existing.ExportBase
else:
    def normalize_binary_mask(mask: Any) -> Optional[np.ndarray]:
        """将任意蒙版输入规范化为只读 uint8 二值数组（0 或 255）。"""
        if mask is None:
            return None
        array = np.asarray(mask)
        if array.ndim == 3:
            array = array[..., 0]
        if array.ndim != 2:
            raise ValueError(f"mask must be 2D, got shape {array.shape}")
        if array.dtype == np.uint8 and np.all((array == 0) | (array == 255)):
            normalized = array
            if normalized.flags.writeable or not normalized.flags.owndata:
                normalized = np.array(normalized, copy=True)
        else:
            normalized = np.where(array > 0, 255, 0).astype(np.uint8)
        normalized.setflags(write=False)
        return normalized


    def _arrays_equal(left: Optional[np.ndarray], right: Optional[np.ndarray]) -> bool:
        if left is None or right is None:
            return left is right
        return left.shape == right.shape and np.array_equal(left, right)


    @dataclass(frozen=True, slots=True)
    class InpaintKey:
        """标识一次文档蒙版修订下的修复底图快照键。"""

        document_id: int
        mask_revision: int


    @dataclass(frozen=True, slots=True)
    class ExportBase:
        """导出渲染管线使用的不可变底图与蒙版契约。"""

        kind: Literal["source", "paired", "backend_inpaint"]
        source_image: Any
        render_image: Any
        mask: Optional[np.ndarray]
        inpaint_key: Optional[InpaintKey] = None

        def __post_init__(self) -> None:
            if self.source_image is None or self.render_image is None:
                raise ValueError("export source and render images are required")
            has_mask = self.mask is not None and bool(np.any(self.mask))
            if self.kind == "source":
                if has_mask or self.inpaint_key is not None:
                    raise ValueError("source export cannot carry a mask or inpaint key")
                if self.render_image is not self.source_image:
                    raise ValueError("source export must render the current source image")
                return
            if self.kind not in {"paired", "backend_inpaint"}:
                raise ValueError(f"unsupported export base kind: {self.kind}")
            if not has_mask or self.inpaint_key is None:
                raise ValueError(f"{self.kind} export requires a non-empty mask and key")
            object.__setattr__(self, "mask", normalize_binary_mask(self.mask))
            if (
                self.kind == "backend_inpaint"
                and self.render_image is not self.source_image
            ):
                raise ValueError("backend inpaint must start from the current source image")


__all__ = [
    "ExportBase",
    "InpaintKey",
    "_arrays_equal",
    "normalize_binary_mask",
]
