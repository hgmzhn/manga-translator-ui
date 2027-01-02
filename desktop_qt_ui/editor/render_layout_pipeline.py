"""渲染布局管线 — 用统一的 RenderParameters 计算文字几何。"""
import logging
from typing import Optional

import numpy as np
from manga_translator.rendering import calc_box_from_font
from manga_translator.utils import TextBlock

from editor import text_renderer_backend
from editor.render_text_value import (
    has_renderable_text,
    render_text_value_from_text_block,
)
from services.render_parameter_service import RenderParameters

logger = logging.getLogger('manga_translator')


def resolve_region_layout_parameters(
    render_parameter_service,
    region_index: int,
    region_data: dict,
    text_block: TextBlock,
) -> RenderParameters:
    """Resolve the exact parameter snapshot shared by measurement and drawing."""
    params = render_parameter_service.get_region_parameters(region_index, region_data)
    region_font = getattr(text_block, "font_family", "")
    if region_font:
        params.font_family = region_font
    return params


def calculate_region_dst_points(
    text_block: TextBlock,
    params: RenderParameters,
    override_dst_points=None,
    perspective_quad=None,
    fallback_font: str = "",
) -> Optional[object]:
    """计算文字渲染的目标四角点（世界坐标）。

    默认返回以 text_block.center 为中心的轴对齐矩形；当区域启用了透视白框
    （perspective_quad 非空）时，直接返回该世界坐标四边形，由渲染后端做
    透视变换。在快照流程中，center 已经被设为 render_center（白框/四边形
    中心的世界坐标），因此 dst_points 自然与白框对齐。
    """
    if override_dst_points is not None:
        return override_dst_points

    region_font = params.font_family or getattr(text_block, "font_family", "")
    text_renderer_backend.apply_font_for_render(region_font, fallback_font=fallback_font)

    if perspective_quad is not None:
        quad = np.asarray(perspective_quad, dtype=np.float32).reshape(-1, 2)
        if len(quad) >= 4:
            return quad[:4].reshape(1, 4, 2)

    font_size = text_block.font_size if text_block.font_size > 0 else 24
    translation = render_text_value_from_text_block(text_block)
    if not has_renderable_text(translation):
        return text_block.min_rect

    is_horizontal = text_block.horizontal
    line_spacing = params.line_spacing or 1.0
    letter_spacing = params.letter_spacing or 1.0
    target_lang = text_block.target_lang or "en_US"
    # 编辑器白框尺寸排除模糊羽化留白，避免调模糊时选框不断外扩。
    measure_translation = (
        text_renderer_backend.strip_blur_from_document(translation) or translation
    )
    box_w, box_h, _, _ = calc_box_from_font(
        font_size,
        measure_translation,
        is_horizontal,
        line_spacing,
        None,
        target_lang,
        center=None,
        angle=0,
        letter_spacing=letter_spacing,
        stroke_width=params.effective_stroke_width,
    )
    cx, cy = tuple(text_block.center)
    hw = float(box_w) / 2.0
    hh = float(box_h) / 2.0
    return np.array(
        [[[cx - hw, cy - hh], [cx + hw, cy - hh],
          [cx + hw, cy + hh], [cx - hw, cy + hh]]],
        dtype=np.float32,
    )
