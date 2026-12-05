"""向后兼容导出层：核心实现已下沉至 ``core.rich_text_presets``。"""

from core.rich_text_presets import (
    RichTextPresetStore,
    normalize_rich_text_preset,
    normalize_text_style,
)

__all__ = [
    "RichTextPresetStore",
    "normalize_rich_text_preset",
    "normalize_text_style",
]
