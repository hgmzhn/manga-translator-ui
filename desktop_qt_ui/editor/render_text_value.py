"""Shared text selection helpers for editor render and measurement paths."""

from __future__ import annotations

from typing import Any

from manga_translator.rendering.rich_text import (
    has_content,
    has_legacy_line_breaks,
    is_rich_text_document,
    legacy_line_breaks_to_document,
)


def has_renderable_text(value: Any) -> bool:
    # 薄委托：富文本/纯文本"是否有可渲染内容"的唯一实现在 rich_text.py（F12）。
    return has_content(value)


def render_text_value_from_region(region_data: dict) -> Any:
    rich = (
        region_data.get("translation_rich") if isinstance(region_data, dict) else None
    )
    if is_rich_text_document(rich):
        return rich
    return region_data.get("translation", "") if isinstance(region_data, dict) else ""


def region_has_translation(region_data: Any) -> bool:
    """判断单个区域字典是否已有可渲染译文（兼容 translation 与 translation_rich）。

    若 translation_rich 损坏或为空文档，安全回退检查纯文本 translation。
    """
    if not isinstance(region_data, dict):
        return False
    rich = region_data.get("translation_rich")
    if is_rich_text_document(rich):
        try:
            if has_renderable_text(rich):
                return True
        except (TypeError, ValueError):
            pass
    return bool(has_renderable_text(region_data.get("translation", "")))


def all_regions_have_translation(regions: Any) -> bool:
    """仅当存在至少一个区域且全部区域均已有译文时返回 True（空列表返回 False）。"""
    if not regions:
        return False
    return all(region_has_translation(region) for region in regions)


def render_text_value_from_text_block(text_block) -> Any:
    """Return the canonical value shared by editor measurement and drawing."""
    if hasattr(text_block, "get_translation_for_rendering"):
        value = text_block.get_translation_for_rendering()
        if not has_renderable_text(value):
            # 未翻译（仅检测/OCR）的区域回退显示原文预览，而不是画布空白（F29）
            value = getattr(text_block, "text", "")
    else:
        value = getattr(text_block, "translation", "") or getattr(
            text_block, "text", ""
        )
    if isinstance(value, str) and has_legacy_line_breaks(value):
        return legacy_line_breaks_to_document(value).to_dict()
    return value
