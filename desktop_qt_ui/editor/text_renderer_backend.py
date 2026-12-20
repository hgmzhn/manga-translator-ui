import logging

import numpy as np
from manga_translator.rendering import text_render
from manga_translator.rendering.text_render import set_font
from manga_translator.utils import (
    TextBlock,
    boost_font_contrast,
    ensure_stroke_contrast,
    parse_color,
    purify_color,
    snap_gray,
)
from PyQt6.QtCore import QPointF
from PyQt6.QtGui import QImage, QPixmap, QPolygonF

from editor.render_text_value import (
    has_renderable_text,
    render_text_value_from_text_block,
)

logger = logging.getLogger("manga_translator")

_APPLIED_FONT_TARGET = None


def apply_font_for_render(font_value: str) -> str:
    """Apply a Qt family name for the current render call."""
    global _APPLIED_FONT_TARGET

    target_font = font_value or text_render.DEFAULT_FONT_FAMILY
    if _APPLIED_FONT_TARGET == target_font:
        return target_font

    set_font(target_font)
    _APPLIED_FONT_TARGET = target_font
    return target_font


def _rgba_image_to_qimage(rgba_image: np.ndarray) -> QImage:
    h, w, _ = rgba_image.shape
    return QImage(
        rgba_image.data, w, h, w * 4,
        QImage.Format.Format_RGBA8888_Premultiplied,
    ).copy()


def _map_dst_points_to_screen(dst_points: np.ndarray, transform) -> np.ndarray:
    points = np.asarray(dst_points, dtype=np.float32).reshape(4, 2)
    if transform is None or transform.isIdentity():
        return points

    qpoly = transform.map(
        QPolygonF([QPointF(float(p[0]), float(p[1])) for p in points])
    )
    return np.float32([[p.x(), p.y()] for p in qpoly])




def _is_perspective_quad(points) -> bool:
    """判断 4 点是否需要四角透视映射。

    只有旋转矩形（可用原生矩形路径表示）返回 False；对边平行但整体
    倾斜的平行四边形仍是有效的透视四边形，必须保留四角映射。
    """
    pts = np.asarray(points, dtype=np.float32).reshape(4, 2)
    top = pts[1] - pts[0]
    right = pts[2] - pts[1]
    bottom = pts[3] - pts[2]
    left = pts[0] - pts[3]
    scale = max(
        1.0,
        float(
            max(
                np.linalg.norm(top),
                np.linalg.norm(right),
                np.linalg.norm(bottom),
                np.linalg.norm(left),
            )
        ),
    )
    tol = 0.01 * scale
    parallel = (
        np.linalg.norm(top + bottom) <= tol
        and np.linalg.norm(right + left) <= tol
    )
    top_len = float(np.linalg.norm(top))
    right_len = float(np.linalg.norm(right))
    denom = max(top_len * right_len, 1e-6)
    perpendicular = abs(float(np.dot(top, right))) / denom <= 0.01
    return not (parallel and perpendicular)


def _native_rect_points(center, width: int, height: int, angle: float) -> np.ndarray:
    """按原生像素宽高生成实际渲染四角；只旋转，不缩放。"""
    cx, cy = float(center[0]), float(center[1])
    hw, hh = float(width) / 2.0, float(height) / 2.0
    local = np.array(
        [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]],
        dtype=np.float32,
    )
    rad = np.deg2rad(float(angle or 0.0))
    cos_a, sin_a = float(np.cos(rad)), float(np.sin(rad))
    rotated = np.empty_like(local)
    rotated[:, 0] = cx + local[:, 0] * cos_a - local[:, 1] * sin_a
    rotated[:, 1] = cy + local[:, 0] * sin_a + local[:, 1] * cos_a
    return rotated.reshape(1, 4, 2)




def render_text_image_for_region(
    text_block: TextBlock,
    dst_points: np.ndarray,
    transform,
    render_params: dict,
    pure_zoom: float = 1.0,
    total_regions: int = 1,
):
    """
    为单个区域渲染文本的核心函数
    返回一个包含 (QImage, QPointF) 的元组，适合离屏/线程内处理。
    """
    text_to_render = render_text_value_from_text_block(text_block)
    if not has_renderable_text(text_to_render):
        logger.debug("[EDITOR RENDER SKIPPED] Text is empty")
        return None

    region_font = render_params.get("font_family") or getattr(
        text_block, "font_family", ""
    )
    apply_font_for_render(region_font)

    disable_font_border = render_params.get("disable_font_border", False)
    dst_points_screen = _map_dst_points_to_screen(dst_points, transform)
    middle_pts = (dst_points_screen[[1, 2, 3, 0]] + dst_points_screen) / 2
    render_w = round(np.linalg.norm(middle_pts[1] - middle_pts[3]))
    render_h = round(np.linalg.norm(middle_pts[2] - middle_pts[0]))
    font_size = text_block.font_size

    raw_fg_auto, raw_bg_auto = text_block.get_font_colors(purify=False, use_raw=True)
    fg_param = parse_color(render_params.get("font_color"), None)
    fg_manual = bool(render_params.get("fg_color_is_manual", False)) and fg_param is not None
    if fg_manual:
        fg_color = fg_param
    else:
        # 自动提取色用提纯前的原色做对比度判断，最后再提纯。
        fg_color = raw_fg_auto
    bg_param = render_params.get("text_stroke_color", raw_bg_auto)
    if isinstance(bg_param, str):
        bg_param = parse_color(bg_param, raw_bg_auto)
    bg_manual = bool(render_params.get("bg_color_is_manual", False)) and bg_param is not None
    bg_color = bg_param if bg_manual else raw_bg_auto
    if disable_font_border:
        bg_color = None
    stroke_width = render_params["stroke_width"]

    # 与后端合成保持一致：无彩灰收敛成纯黑/纯白，描边与字色撞色时翻对比色。
    # 手动指定的颜色跳过这些自动修正，保持用户选择的 RGB 原样。
    if not fg_manual:
        fg_color = snap_gray(fg_color)
    if bg_color is not None:
        if not bg_manual:
            bg_color = ensure_stroke_contrast(fg_color, snap_gray(bg_color))
        if render_params.get("contrast_boost", False):
            fg_color, bg_color = boost_font_contrast(fg_color, bg_color)
        if not bg_manual:
            bg_color = purify_color(bg_color)
    if not fg_manual:
        fg_color = purify_color(fg_color)

    if render_w <= 0 or render_h <= 0:
        logger.debug(
            f"[EDITOR RENDER SKIPPED] Invalid render dimensions: width={render_w}, height={render_h}"
        )
        return None

    line_spacing_multiplier = render_params.get("line_spacing", 1.0)
    letter_spacing_multiplier = render_params.get("letter_spacing", 1.0)
    region_count = len(text_block.lines) if text_block.lines is not None else 1

    if text_block.horizontal:
        rendered_surface = text_render.put_text_horizontal(
            font_size,
            text_to_render,
            render_w,
            render_h,
            text_block.alignment,
            False,  # Qt shapes and orders horizontal text from logical Unicode.
            fg_color,
            bg_color,
            text_block.target_lang,
            True,
            line_spacing_multiplier,
            config=None,
            region_count=region_count,
            stroke_width=stroke_width,
            letter_spacing=letter_spacing_multiplier,
        )
    else:
        rendered_surface = text_render.put_text_vertical(
            font_size,
            text_to_render,
            render_h,
            text_block.alignment,
            fg_color,
            bg_color,
            line_spacing_multiplier,
            config=None,
            stroke_width=stroke_width,
            letter_spacing=letter_spacing_multiplier,
        )

    rendered_surface = rendered_surface.copy()
    alpha_f = rendered_surface[:, :, 3] / 255.0
    rendered_surface[:, :, 0] = (rendered_surface[:, :, 0] * alpha_f).astype(
        np.uint8
    )
    rendered_surface[:, :, 1] = (rendered_surface[:, :, 1] * alpha_f).astype(
        np.uint8
    )
    rendered_surface[:, :, 2] = (rendered_surface[:, :, 2] * alpha_f).astype(
        np.uint8
    )

    native_image = rendered_surface
    h, w, _ = native_image.shape
    target_center = np.mean(dst_points_screen, axis=0)
    native_pos = QPointF(
        float(target_center[0]) - w / 2.0,
        float(target_center[1]) - h / 2.0,
    )
    dst_quad = np.asarray(dst_points_screen, dtype=np.float32).reshape(1, 4, 2)
    if _is_perspective_quad(dst_quad):
        # 透视框：保留四边形作为渲染框，pixmap 仍为矩形，由图形项在
        # 局部坐标系中做透视变换显示。
        native_dst_points = dst_quad
    else:
        native_dst_points = _native_rect_points(
            target_center,
            w,
            h,
            getattr(text_block, "angle", 0.0),
        )
    final_image = _rgba_image_to_qimage(native_image)
    return (final_image, native_pos, native_dst_points)


def render_text_for_region(
    text_block: TextBlock,
    dst_points: np.ndarray,
    transform,
    render_params: dict,
    pure_zoom: float = 1.0,
    total_regions: int = 1,
):
    rendered = render_text_image_for_region(
        text_block,
        dst_points,
        transform,
        render_params,
        pure_zoom=pure_zoom,
        total_regions=total_regions,
    )
    if rendered is None:
        return None
    final_image, pos, native_dst_points = rendered
    return (QPixmap.fromImage(final_image), pos, native_dst_points)
