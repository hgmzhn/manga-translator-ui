"""合成层：alpha 位图上色/描边/贴图、仿射特效（斜体/旋转/镜像）与其纯几何对应。

不持有渲染状态，只做 numpy/cv2 图层运算与 TextStyle 样式解析。
"""

import math

import cv2
import numpy as np

from ...utils import parse_color
from ..rich_text import TextStyle


def add_color(bw_char_map, color, stroke_char_map, stroke_color):
    """合成文字和描边为 RGBA 图层。

    关键做法（解决灰边/脏边，同时防止描边层缺失时整段透明）：
    1. 强制 stroke_alpha = max(stroke_alpha, text_alpha)，保证描边在空间上完全
       覆盖文字的所有抗锯齿像素，消除因两次独立光栅化造成的对齐偏差；
       同时保证描边层为全零（stroke_ratio=0 等场景）时输出 alpha 仍含正文。
    2. 将描边视作文字的"底色"，抗锯齿过渡像素直接在描边纯色上混合，而不是
       两个半透明层的 over 叠加 —— 这是原来灰边的根源。
    """
    H, W = bw_char_map.shape[:2]
    if bw_char_map.size == 0:
        return np.zeros((H, W, 4), dtype=np.uint8)

    out = np.zeros((H, W, 4), dtype=np.uint8)
    color_arr = np.asarray(color, dtype=np.float32).reshape(1, 1, 3)

    # 无描边：直接输出文字图层
    if stroke_color is None or stroke_char_map is None:
        out[:, :, :3] = np.clip(color_arr, 0, 255).astype(np.uint8)
        out[:, :, 3] = bw_char_map
        return out

    stroke_color_arr = np.asarray(stroke_color, dtype=np.float32).reshape(1, 1, 3)

    # 1) 强制 stroke_alpha >= text_alpha —— 描边层全零时输出退化为纯文字
    text_alpha_u8 = bw_char_map
    stroke_alpha_u8 = np.maximum(stroke_char_map, text_alpha_u8)

    # 2) 文字在描边纯色底上混合（局部不透明，无半透明层叠加）
    text_af = (text_alpha_u8.astype(np.float32) / 255.0)[:, :, None]
    rgb = color_arr * text_af + stroke_color_arr * (1.0 - text_af)

    out[:, :, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    out[:, :, 3] = stroke_alpha_u8
    return out


def _parse_rgb(value, fallback=(0, 0, 0)) -> tuple[int, int, int]:
    """F16：薄委托 utils.generic.parse_color（#RGB/#RRGGBB/序列、钳制、回退）。

    在公共 helper 之上保证恒返回 RGB 三元组：fallback 本身也允许是
    hex 字符串/序列，两级都解析失败时回退黑色。
    """
    color = parse_color(value, None)
    if color is None:
        color = parse_color(fallback, None)
    return tuple(color) if color is not None else (0, 0, 0)


def _style_font_size(base_font_size: int, style: TextStyle) -> int:
    if style.font_size is not None:
        return max(1, round(style.font_size))
    return max(1, round(base_font_size * (style.scale or 1.0)))


def _style_fill_color(style: TextStyle, fallback) -> tuple[int, int, int]:
    return _parse_rgb(style.color, fallback)


def _style_stroke_color(style: TextStyle, fallback):
    if style.stroke and style.stroke.color:
        return _parse_rgb(style.stroke.color, fallback or (0, 0, 0))
    return None if fallback is None else _parse_rgb(fallback, (0, 0, 0))


def _style_stroke_ratio(
    style: TextStyle, font_size: int, global_stroke_ratio: float, global_stroke_color
) -> float:
    if style.stroke:
        if style.stroke.width is not None:
            return max(0.0, float(style.stroke.width))
        return max(float(global_stroke_ratio), 0.07)
    return (
        max(float(global_stroke_ratio), 0.0) if global_stroke_color is not None else 0.0
    )


def _rgba_from_alpha_pair(
    text_alpha: np.ndarray, border_alpha: np.ndarray | None, fill_color, stroke_color
):
    if text_alpha is None or text_alpha.size == 0:
        return None
    if stroke_color is None or border_alpha is None or border_alpha.size == 0:
        border_alpha = None
    return add_color(text_alpha, fill_color, border_alpha, stroke_color)


def _rgba_for_paint_part(
    text_alpha, border_alpha, fill_color, stroke_color, paint_part: str
):
    if paint_part == "fill":
        return _colored_alpha_layer(text_alpha, fill_color)
    if paint_part == "stroke":
        if stroke_color is None or border_alpha is None or not border_alpha.size:
            return None
        return _colored_alpha_layer(border_alpha, stroke_color)
    return _rgba_from_alpha_pair(text_alpha, border_alpha, fill_color, stroke_color)


def _stroke_alpha_from_text_alpha(text_alpha: np.ndarray, stroke_px: float):
    if text_alpha is None or text_alpha.size == 0:
        return np.zeros((0, 0), dtype=np.uint8), 0, 0
    stroke_width = max(float(stroke_px), 0.0)
    pad = math.ceil(stroke_width) + 1 if stroke_width > 0.0 else 0
    if pad <= 0:
        return text_alpha.copy(), 0, 0
    padded = cv2.copyMakeBorder(
        text_alpha, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0
    )
    if not np.any(padded):
        return padded, -pad, -pad
    pixel_count = padded.size
    if pixel_count <= 160_000:
        scale = 4
    elif pixel_count <= 640_000:
        scale = 2
    else:
        scale = 1
    if scale > 1:
        up_h, up_w = padded.shape[0] * scale, padded.shape[1] * scale
        up = cv2.resize(padded, (up_w, up_h), interpolation=cv2.INTER_CUBIC)
    else:
        up = padded
    fg_mask = (up >= 96).astype(np.uint8) * 255
    if not np.any(fg_mask):
        fg_mask = (up >= 24).astype(np.uint8) * 255
    if not np.any(fg_mask):
        return padded, -pad, -pad
    dist = cv2.distanceTransform(
        cv2.bitwise_not(fg_mask), cv2.DIST_L2, cv2.DIST_MASK_PRECISE
    )
    stroke_up = np.clip(stroke_width * scale + 0.5 - dist, 0.0, 1.0) * 255.0
    stroke_up = np.maximum(stroke_up, up.astype(np.float32))
    if scale > 1:
        stroke_down = cv2.resize(
            stroke_up, (padded.shape[1], padded.shape[0]), interpolation=cv2.INTER_AREA
        )
    else:
        stroke_down = stroke_up
    stroke_alpha = np.clip(np.round(stroke_down), 0, 255).astype(np.uint8)
    return np.maximum(stroke_alpha, padded), -pad, -pad


def _crop_rgba_fixed(canvas: np.ndarray, x0: int, x1: int, y0: int, y1: int):
    """按预定包络矩形裁切（不按墨迹紧裁）。

    富文本路径的"测量 == 输出面尺寸"契约：包络由度量几何给定，测量与
    绘制共用同一套数字，输出面必须严格等于测量框，偏移/切变等把墨迹
    推到框内任意位置都不会被裁掉（全透明时仍返回 None 表示无可绘内容）。
    """
    if canvas is None or canvas.size == 0 or canvas.shape[2] != 4:
        return None
    x0 = max(0, min(int(x0), canvas.shape[1]))
    x1 = max(x0, min(int(x1), canvas.shape[1]))
    y0 = max(0, min(int(y0), canvas.shape[0]))
    y1 = max(y0, min(int(y1), canvas.shape[0]))
    if x1 <= x0 or y1 <= y0:
        return None
    region = canvas[y0:y1, x0:x1]
    return region if region[:, :, 3].any() else None


def _stroke_pad_px(font_size: int, stroke_ratio: float) -> int:
    """描边给字形图层带来的四边外扩（像素）。

    与 _rasterize_stroked_path / _stroke_alpha_from_text_alpha 的 pad 公式一致，
    度量与绘制共用。
    """
    if stroke_ratio <= 0 or font_size <= 0:
        return 0
    return math.ceil(float(stroke_ratio) * float(font_size)) + 1


def _paste_rgba(dst: np.ndarray, src: np.ndarray, x: int, y: int):
    if src is None or src.size == 0:
        return
    rows, width = src.shape[:2]
    x2, y2 = x + width, y + rows
    sx1, sy1, sx2, sy2 = (
        max(0, x),
        max(0, y),
        min(dst.shape[1], x2),
        min(dst.shape[0], y2),
    )
    if sx1 >= sx2 or sy1 >= sy2:
        return
    bx1, by1 = sx1 - x, sy1 - y
    src_view = src[by1 : by1 + (sy2 - sy1), bx1 : bx1 + (sx2 - sx1)]
    dst_view = dst[sy1:sy2, sx1:sx2]
    if not dst_view[:, :, 3].any():
        # F26 快路径：目标区域完全透明（竖排逐字符粘贴的常见情形），
        # alpha-over 退化为直接覆盖，跳过全量浮点混合
        dst_view[:] = src_view
        return
    src_crop = src_view.astype(np.float32)
    dst_crop = dst_view.astype(np.float32)
    src_a = src_crop[:, :, 3:4] / 255.0
    dst_a = dst_crop[:, :, 3:4] / 255.0
    out_a = src_a + dst_a * (1.0 - src_a)
    safe_a = np.where(out_a <= 0, 1.0, out_a)
    out_rgb = (
        src_crop[:, :, :3] * src_a + dst_crop[:, :, :3] * dst_a * (1.0 - src_a)
    ) / safe_a
    out = np.zeros_like(dst_crop)
    out[:, :, :3] = np.clip(out_rgb, 0, 255)
    out[:, :, 3:4] = np.clip(out_a * 255.0, 0, 255)
    dst[sy1:sy2, sx1:sx2] = out.astype(np.uint8)


def _warp_geometry(height: int, width: int, matrix: np.ndarray):
    """仿射变换的纯几何计算：输入框 (height, width) 经 matrix 变换后的
    输出框尺寸与偏移。渲染（_warp_rgba_layer）与度量共用，保证几何一致。"""
    corners = np.float32([[0, 0], [width, 0], [width, height], [0, height]]).reshape(
        -1, 1, 2
    )
    transformed = cv2.transform(corners, matrix).reshape(-1, 2)
    min_x, min_y = transformed.min(axis=0)
    max_x, max_y = transformed.max(axis=0)
    out_w = max(1, math.ceil(max_x - min_x))
    out_h = max(1, math.ceil(max_y - min_y))
    return out_h, out_w, min_x, min_y


def _warp_rgba_layer(layer: np.ndarray, matrix: np.ndarray):
    if layer is None or layer.size == 0:
        return layer, 0.0, 0.0
    h, w = layer.shape[:2]
    out_h, out_w, min_x, min_y = _warp_geometry(h, w, matrix)
    adjusted = matrix.copy()
    adjusted[0, 2] -= min_x
    adjusted[1, 2] -= min_y
    alpha_f = layer[:, :, 3:4].astype(np.float32) / 255.0
    premul = np.empty((h, w, 4), dtype=np.float32)
    premul[:, :, :3] = layer[:, :, :3].astype(np.float32) * alpha_f
    premul[:, :, 3:4] = layer[:, :, 3:4].astype(np.float32)
    warped_pre = cv2.warpAffine(
        premul,
        adjusted,
        (out_w, out_h),
        flags=cv2.INTER_LANCZOS4,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0.0, 0.0, 0.0, 0.0),
    )
    out_alpha = np.clip(warped_pre[:, :, 3], 0.0, 255.0)
    safe_alpha = np.where(out_alpha > 1e-3, out_alpha / 255.0, 1.0)
    warped = np.zeros((out_h, out_w, 4), dtype=np.uint8)
    unpremul_rgb = np.clip(warped_pre[:, :, :3], 0.0, out_alpha[..., None]) / safe_alpha[..., None]
    warped[:, :, :3] = np.clip(np.round(unpremul_rgb), 0, 255).astype(np.uint8)
    warped[:, :, 3] = np.round(out_alpha).astype(np.uint8)
    return warped, float(min_x), float(min_y)


DEFAULT_ITALIC_ANGLE = 10.0
_MAX_ITALIC_ANGLE = 85.0


def _style_italic_shear(style: TextStyle) -> float:
    """italic 协议值 → 字形轮廓切变系数（Photoshop 仿斜体语义）。

    True = PS 仿斜体实测默认 10°（见 test/ps_italic_angle.py）；数字 = 角度
    （度）。切变在字形路径阶段施加（基线原点坐标系 x' = x + shear·y），
    天然绕基线、advance 不变；竖排横躺字先剪切后旋转（R·S）。路径坐标
    y 向下，向右倾斜的系数为 -tan(angle)。
    """
    italic = style.italic
    if italic is True:
        angle = DEFAULT_ITALIC_ANGLE
    elif isinstance(italic, (int, float)) and not isinstance(italic, bool):
        angle = float(italic)
    else:
        return 0.0
    angle = max(-_MAX_ITALIC_ANGLE, min(_MAX_ITALIC_ANGLE, angle))
    if not angle:
        return 0.0
    return -math.tan(math.radians(angle))


def _apply_style_layer_effects(layer: np.ndarray, style: TextStyle, font_size: int):
    """镜像和自由旋转的图层几何后处理。斜体与拉伸已在字形轮廓阶段完成。"""
    if layer is None or layer.size == 0:
        return layer, 0.0, 0.0

    result = layer
    offset_x = 0.0
    offset_y = 0.0

    if style.transform.mirror_x:
        result = cv2.flip(result, 1)
    if style.transform.mirror_y:
        result = cv2.flip(result, 0)

    if style.transform.rotation:
        height, width = result.shape[:2]
        matrix = cv2.getRotationMatrix2D(
            (width / 2.0, height / 2.0),
            float(style.transform.rotation),
            1.0,
        )
        result, dx, dy = _warp_rgba_layer(result, matrix)
        offset_x += dx
        offset_y += dy

    return result, offset_x, offset_y


def _style_layer_effects_geometry(
    height: int,
    width: int,
    style: TextStyle,
    font_size: int,
    *,
    include_paint_effects: bool = True,
):
    """_apply_style_layer_effects 的纯几何版本（度量用，F21）。

    mirror 不改变尺寸；rotation 用与渲染路径相同的矩阵经 _warp_geometry 按
    角点计算输出框与偏移，不做实际 warp。斜体与拉伸已在字形轮廓阶段完成。
    返回 (height, width, offset_x, offset_y)。
    """
    if height <= 0 or width <= 0:
        return height, width, 0.0, 0.0

    pad_x, pad_y = (
        _style_paint_effect_pad_xy(style, font_size)
        if include_paint_effects
        else (0, 0)
    )
    if pad_y:
        height += pad_y * 2
    if pad_x:
        width += pad_x * 2
    offset_x = float(-pad_x)
    offset_y = float(-pad_y)

    if style.transform.rotation:
        matrix = cv2.getRotationMatrix2D(
            (width / 2.0, height / 2.0), float(style.transform.rotation), 1.0
        )
        height, width, dx, dy = _warp_geometry(height, width, matrix)
        offset_x += float(dx)
        offset_y += float(dy)

    return height, width, offset_x, offset_y


def _effective_motion_blur_distance(style: TextStyle, font_size: int) -> float:
    """Resolve vertical shake distance in px (explicit legacy px or blur * 2em)."""
    explicit = max(
        0.0, float(getattr(style, "blur_motion_distance", 0.0) or 0.0)
    )
    if explicit > 0.0:
        return explicit
    blur_px = max(0.0, float(getattr(style, "blur", 0.0) or 0.0)) * max(
        float(font_size), 1.0
    )
    return blur_px * 2.0


def _style_paint_effect_pad_xy(style: TextStyle, font_size: int) -> tuple[int, int]:
    """局部外描边/发光/模糊按字号比例换算后的 (水平, 垂直) 像素包络。"""
    outer_px = 0.0
    if style.outer_stroke and style.outer_stroke.width is not None:
        outer_px = max(0.0, float(style.outer_stroke.width)) * max(
            float(font_size), 1.0
        )
    glow_px = 0.0
    if style.glow:
        glow_px = max(0.0, float(style.glow.blur)) * max(float(font_size), 1.0)
    blur_px = max(0.0, float(getattr(style, "blur", 0.0) or 0.0)) * max(
        float(font_size), 1.0
    )
    base_pad = max(outer_px + 1.0 if outer_px else 0.0, glow_px * 3.0)
    if getattr(style, "blur_motion", False) and blur_px > 0:
        effective_motion = _effective_motion_blur_distance(style, font_size)
        # Vertical shake spreads along Y only; do not add horizontal dead air.
        return math.ceil(base_pad), math.ceil(base_pad + effective_motion * 0.5 + 1.0)
    if (
        getattr(style, "blur_angle", None) is not None
        or getattr(style, "blur_radial", False)
    ):
        # Directional/radial blur is applied to the effects layer as well; the
        # glow / outer-stroke extent alone does not leave room for the blur tail.
        pad = math.ceil(base_pad + blur_px * 3.0)
        return pad, pad
    pad = math.ceil(max(base_pad, blur_px * 3.0))
    return pad, pad


def _style_paint_effect_pad(style: TextStyle, font_size: int) -> int:
    """局部外描边/发光/模糊按字号比例换算后的最大单边像素包络。"""
    pad_x, pad_y = _style_paint_effect_pad_xy(style, font_size)
    return max(pad_x, pad_y)


def _colored_alpha_layer(alpha: np.ndarray, color) -> np.ndarray:
    layer = np.zeros((alpha.shape[0], alpha.shape[1], 4), dtype=np.uint8)
    layer[:, :, :3] = np.asarray(_parse_rgb(color), dtype=np.uint8)
    layer[:, :, 3] = alpha
    return layer


def _fast_gaussian_blur(arr: np.ndarray, sigma: float) -> np.ndarray:
    """Gaussian blur with mip-downsampling for large sigmas (4-10x faster)."""
    sigma = float(sigma)
    if sigma <= 0.0:
        return arr
    h, w = arr.shape[:2]
    scale = 1
    if sigma >= 12.0 and min(h, w) >= 32:
        scale = 4
    elif sigma >= 4.0 and min(h, w) >= 16:
        scale = 2
    if scale == 1:
        return cv2.GaussianBlur(arr, (0, 0), sigmaX=sigma, sigmaY=sigma)
    small_w = max(1, (w + scale - 1) // scale)
    small_h = max(1, (h + scale - 1) // scale)
    small = cv2.resize(arr, (small_w, small_h), interpolation=cv2.INTER_AREA)
    blurred_small = cv2.GaussianBlur(
        small, (0, 0), sigmaX=sigma / scale, sigmaY=sigma / scale
    )
    return cv2.resize(blurred_small, (w, h), interpolation=cv2.INTER_LINEAR)


def _blur_rgba_layer(layer: np.ndarray, sigma: float) -> np.ndarray:
    """对 RGBA 图层做预乘高斯模糊，避免透明边缘发黑。"""
    if layer is None or layer.size == 0 or sigma <= 0:
        return layer
    pre_rgba = layer.astype(np.float32)
    alpha = pre_rgba[:, :, 3] * (1.0 / 255.0)
    pre_rgba[:, :, :3] *= alpha[..., None]
    pre_rgba[:, :, 3] = alpha
    blurred = _fast_gaussian_blur(pre_rgba, float(sigma))
    blurred_alpha = blurred[:, :, 3]
    safe_alpha = np.maximum(blurred_alpha, 1e-6)
    out = np.empty_like(layer)
    out[:, :, :3] = np.clip(
        blurred[:, :, :3] / safe_alpha[..., None], 0, 255
    ).astype(np.uint8)
    out[:, :, 3] = np.clip(blurred_alpha * 255.0, 0, 255).astype(np.uint8)
    return out


def _motion_blur_canvas(layer: np.ndarray, distance: float) -> np.ndarray:
    """Vertical motion blur: average shifted copies along Y for a short trail."""
    if layer is None or layer.size == 0 or distance < 0.5:
        return layer
    radius = max(1, int(round(float(distance) * 0.5)))
    pre_rgba = layer.astype(np.float32)
    alpha = pre_rgba[:, :, 3] * (1.0 / 255.0)
    pre_rgba[:, :, :3] *= alpha[..., None]
    pre_rgba[:, :, 3] = alpha
    blurred = cv2.boxFilter(
        pre_rgba,
        -1,
        (1, radius * 2 + 1),
        normalize=True,
        borderType=cv2.BORDER_CONSTANT,
    )
    blurred_alpha = blurred[:, :, 3]
    safe_alpha = np.maximum(blurred_alpha, 1e-6)
    out = np.empty_like(layer)
    out[:, :, :3] = np.clip(
        blurred[:, :, :3] / safe_alpha[..., None], 0, 255
    ).astype(np.uint8)
    out[:, :, 3] = np.clip(blurred_alpha * 255.0, 0, 255).astype(np.uint8)
    return out


def _gradient_blur_canvas(
    layer: np.ndarray,
    sigma_max: float,
    box: tuple[float, float, float, float],
    angle_deg: float,
    levels: int = 4,
    radial: bool = False,
) -> np.ndarray:
    """沿 box 内的一条方向渐变模糊：一端清晰，另一端达到 sigma_max。

    ``radial=True`` 时改为以 box 中心为原点的径向渐变：中心清晰，边缘
    逐渐达到 sigma_max。逐像素变 sigma 无法用单次卷积表达，这里用 K 层
    不同 sigma 的模糊按 smoothstep 权重混合；每层算完即累加，避免同时
    保留所有层。
    """
    if layer is None or layer.size == 0 or sigma_max <= 0:
        return layer
    height, width = layer.shape[:2]
    box_x, box_y, box_w, box_h = (float(value) for value in box)
    box_w = max(box_w, 1.0)
    box_h = max(box_h, 1.0)

    yy = np.arange(height, dtype=np.float32)[:, None]
    xx = np.arange(width, dtype=np.float32)[None, :]
    center_x = box_x + box_w / 2.0
    center_y = box_y + box_h / 2.0
    if radial:
        dx = (xx - center_x) / max(box_w * 0.5, 1e-6)
        dy = (yy - center_y) / max(box_h * 0.5, 1e-6)
        t = np.sqrt(dx * dx + dy * dy)
    else:
        radians = math.radians(float(angle_deg))
        cos_a = math.cos(radians)
        sin_a = math.sin(radians)
        half_extent = 0.5 * (abs(box_w * cos_a) + abs(box_h * sin_a))
        if half_extent <= 1e-6:
            return layer
        t = 0.5 + ((xx - center_x) * cos_a + (yy - center_y) * sin_a) / (
            2.0 * half_extent
        )
    t = np.clip(t, 0.0, 1.0)
    t = t * t * (3.0 - 2.0 * t)

    pre_rgba = layer.astype(np.float32)
    alpha = pre_rgba[:, :, 3] * (1.0 / 255.0)
    pre_rgba[:, :, :3] *= alpha[..., None]
    pre_rgba[:, :, 3] = alpha

    count = max(2, int(levels))
    position = t * (count - 1)
    lower = np.floor(position).astype(np.int32)
    upper = np.minimum(lower + 1, count - 1)
    fraction = position - lower

    blended = np.zeros_like(pre_rgba)
    for index in range(count):
        if index == 0:
            level_rgba = pre_rgba
        else:
            sigma = sigma_max * index / (count - 1)
            level_rgba = _fast_gaussian_blur(pre_rgba, sigma)
        weight = (lower == index).astype(np.float32) * (1.0 - fraction)
        weight += (upper == index).astype(np.float32) * fraction
        blended += level_rgba * weight[..., None]

    blurred_alpha = blended[:, :, 3]
    safe_alpha = np.maximum(blurred_alpha, 1e-6)
    out = np.empty_like(layer)
    out[:, :, :3] = np.clip(
        blended[:, :, :3] / safe_alpha[..., None], 0, 255
    ).astype(np.uint8)
    out[:, :, 3] = np.clip(blurred_alpha * 255.0, 0, 255).astype(np.uint8)
    return out


def _apply_style_paint_effects(
    layer: np.ndarray,
    style: TextStyle,
    font_size: int,
    paint_part: str = "all",
    gradient_box: tuple[float, float, float, float] | None = None,
):
    """构造同尺寸的特效/正文图层，供渲染器执行全局先特效后正文。"""
    if layer is None or layer.size == 0:
        return layer
    pad_x, pad_y = _style_paint_effect_pad_xy(style, font_size)
    if pad_x <= 0 and pad_y <= 0:
        return None if paint_part == "effects" else layer

    has_glow = paint_part != "body" and bool(style.glow and style.glow.blur > 0)
    has_outer_stroke = paint_part != "body" and bool(
        style.outer_stroke
        and style.outer_stroke.width is not None
        and style.outer_stroke.width > 0
    )
    if paint_part == "effects" and not (has_glow or has_outer_stroke):
        return None

    canvas = np.zeros(
        (layer.shape[0] + pad_y * 2, layer.shape[1] + pad_x * 2, 4), dtype=np.uint8
    )
    alpha = layer[:, :, 3]

    if has_glow:
        blur = max(0.0, float(style.glow.blur)) * max(float(font_size), 1.0)
        padded_alpha = cv2.copyMakeBorder(
            alpha, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_CONSTANT, value=0
        )
        glow_alpha = cv2.GaussianBlur(padded_alpha, (0, 0), sigmaX=blur, sigmaY=blur)
        _paste_rgba(
            canvas,
            _colored_alpha_layer(glow_alpha, style.glow.color or "#000000"),
            0,
            0,
        )

    if has_outer_stroke:
        width = max(
            1, round(float(style.outer_stroke.width) * max(float(font_size), 1.0))
        )
        padded_alpha = cv2.copyMakeBorder(
            alpha, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_CONSTANT, value=0
        )
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (width * 2 + 1, width * 2 + 1)
        )
        outer_alpha = cv2.dilate(padded_alpha, kernel)
        _paste_rgba(
            canvas,
            _colored_alpha_layer(outer_alpha, style.outer_stroke.color or "#000000"),
            0,
            0,
        )

    if paint_part != "effects":
        _paste_rgba(canvas, layer, pad_x, pad_y)

    blur_px = max(0.0, float(getattr(style, "blur", 0.0) or 0.0)) * max(
        float(font_size), 1.0
    )
    if blur_px > 0:
        blur_angle = getattr(style, "blur_angle", None)
        blur_radial = bool(getattr(style, "blur_radial", False))
        blur_motion = bool(getattr(style, "blur_motion", False))
        if blur_motion:
            motion_distance = _effective_motion_blur_distance(style, font_size)
            canvas = _motion_blur_canvas(canvas, motion_distance)
        elif blur_angle is None and not blur_radial:
            # Preserve the existing uniform-blur semantics: only the text
            # body is blurred, not the separately composited effects layer.
            if paint_part != "effects":
                canvas = _blur_rgba_layer(canvas, blur_px)
        else:
            # 方向/径向模糊按当前 span/字符图层处理，不能对整张文档画布
            # 统一模糊，否则会波及没有设置该样式的文字。
            if gradient_box is None:
                # The canvas is the text layer grown by ``(pad_x, pad_y)``;
                # gradient coordinates span the text itself, while the pad
                # is where the blurred ink is allowed to spread.
                box = (
                    float(pad_x),
                    float(pad_y),
                    float(max(1, canvas.shape[1] - pad_x * 2)),
                    float(max(1, canvas.shape[0] - pad_y * 2)),
                )
            else:
                box = (
                    float(gradient_box[0]) + pad_x,
                    float(gradient_box[1]) + pad_y,
                    float(gradient_box[2]),
                    float(gradient_box[3]),
                )
            canvas = _gradient_blur_canvas(
                canvas,
                blur_px,
                box,
                float(blur_angle or 0.0),
                radial=blur_radial,
            )
    return canvas


def _draw_rgba_disc(
    dst: np.ndarray, center_x: float, center_y: float, radius: float, color
):
    radius = max(1, round(radius))
    size = radius * 2 + 3
    alpha = np.zeros((size, size), dtype=np.uint8)
    cv2.circle(alpha, (size // 2, size // 2), radius, 255, -1, lineType=cv2.LINE_AA)
    layer = np.zeros((size, size, 4), dtype=np.uint8)
    layer[:, :, :3] = np.asarray(_parse_rgb(color), dtype=np.uint8)
    layer[:, :, 3] = alpha
    _paste_rgba(dst, layer, round(center_x) - size // 2, round(center_y) - size // 2)


def _draw_rgba_bar(
    dst: np.ndarray, left: float, top: float, width: float, height: float, color
):
    """实心矩形条（竖排下划线用，着重号圆点的矩形对应物）。

    与 _draw_rgba_disc 同构：只产出 fill 层的纯色不透明块，不参与描边/发光
    ——装饰与正文字形的图层职责在此保持一致。
    """
    width = max(1, round(width))
    height = max(1, round(height))
    layer = np.zeros((height, width, 4), dtype=np.uint8)
    layer[:, :, :3] = np.asarray(_parse_rgb(color), dtype=np.uint8)
    layer[:, :, 3] = 255
    _paste_rgba(dst, layer, round(left), round(top))


def _paste_bitmap(
    canvas: np.ndarray, bitmap_arr: np.ndarray, x: int, y: int, mode: str = "max"
):
    if bitmap_arr is None or bitmap_arr.size == 0:
        return
    rows, width = bitmap_arr.shape
    x2, y2 = x + width, y + rows
    sx1, sy1, sx2, sy2 = (
        max(0, x),
        max(0, y),
        min(canvas.shape[1], x2),
        min(canvas.shape[0], y2),
    )
    if sx1 >= sx2 or sy1 >= sy2:
        return
    bx1, by1 = sx1 - x, sy1 - y
    bitmap = bitmap_arr[by1 : by1 + (sy2 - sy1), bx1 : bx1 + (sx2 - sx1)]
    target = canvas[sy1:sy2, sx1:sx2]
    if mode == "add":
        # 使用 cv2.add 避免 numpy uint8 加法溢出导致的脏斑点
        cv2.add(target, bitmap, dst=target)
    else:
        np.maximum(target, bitmap, out=target)


def _crop_pair(text_canvas: np.ndarray, border_canvas: np.ndarray):
    combined = cv2.add(text_canvas, border_canvas)
    if not np.any(combined):
        return None
    x, y, w, h = cv2.boundingRect(combined)
    return (
        None
        if w == 0 or h == 0
        else (
            text_canvas[y : y + h, x : x + w],
            border_canvas[y : y + h, x : x + w],
            x,
            y,
            w,
            h,
        )
    )


def _glyph_pair_rgba(
    char_bitmap: np.ndarray,
    border_bitmap: np.ndarray | None,
    fill,
    stroke,
    paint_part: str = "all",
):
    if char_bitmap is None or char_bitmap.size == 0:
        return None
    if border_bitmap is None or border_bitmap.size == 0 or stroke is None:
        layer = (
            None if paint_part == "stroke" else _colored_alpha_layer(char_bitmap, fill)
        )
        return layer, 0, 0
    border_x = -round((border_bitmap.shape[1] - char_bitmap.shape[1]) / 2.0)
    border_y = -round((border_bitmap.shape[0] - char_bitmap.shape[0]) / 2.0)
    left = min(0, border_x)
    top = min(0, border_y)
    right = max(char_bitmap.shape[1], border_x + border_bitmap.shape[1])
    bottom = max(char_bitmap.shape[0], border_y + border_bitmap.shape[0])
    text_alpha = np.zeros((bottom - top, right - left), dtype=np.uint8)
    border_alpha = np.zeros_like(text_alpha)
    _paste_bitmap(text_alpha, char_bitmap, -left, -top)
    _paste_bitmap(
        border_alpha, border_bitmap, border_x - left, border_y - top, mode="add"
    )
    return (
        _rgba_for_paint_part(text_alpha, border_alpha, fill, stroke, paint_part),
        left,
        top,
    )


def _bitmap_ink_rect(
    bitmap: np.ndarray | None,
) -> tuple[int, int, int, int] | None:
    if bitmap is None or bitmap.size == 0:
        return None
    nz = cv2.findNonZero(bitmap)
    return None if nz is None else tuple(map(int, cv2.boundingRect(nz)))


def _stroke_bitmap_from_alpha(
    text_alpha: np.ndarray, font_size: int, stroke_ratio: float
):
    stroke_px = float(stroke_ratio) * float(font_size)
    bitmap, _, _ = _stroke_alpha_from_text_alpha(text_alpha, stroke_px)
    return None if bitmap.size == 0 else bitmap
