"""向后兼容导出层：实现已上移至 ``core.resources``。"""

from core.resources import ImageResource

__all__ = ["ImageResource"]
