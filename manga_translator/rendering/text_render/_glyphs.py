"""字形层：character → GlyphSpec（字体+glyph id）→ GlyphRaster（alpha 位图与度量）。"""

import math
from dataclasses import dataclass

import cv2
import numpy as np
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import (
    QColor,
    QGlyphRun,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QRawFont,
    QTransform,
)

from ._fonts import _create_text_layout, _state
from ._shared import (
    _GLYPH_RASTER_CACHE_MAX,
    _GLYPH_SPEC_CACHE_MAX,
    _cache_get,
    _cache_put,
)


@dataclass(frozen=True)
class GlyphSpec:
    raw_font: QRawFont
    glyph_id: int
    cache_key: tuple


@dataclass(frozen=True)
class GlyphRaster:
    alpha: np.ndarray
    left: int
    top: int
    advance_x: int
    advance_y: int
    vert_bearing_y: int
    frame_width: int
    path: QPainterPath | None = None


def _glyph_has_advance(raw_font: QRawFont, glyph_id: int) -> bool:
    if not glyph_id:
        return False
    try:
        advances = raw_font.advancesForGlyphIndexes([glyph_id])
    except RuntimeError:
        return False
    return bool(advances and (advances[0].x() or advances[0].y()))


def _glyph_renderable(raw_font: QRawFont, glyph_id: int, cdpt: str = "") -> bool:
    if not glyph_id:
        return False
    if cdpt.isspace() and _glyph_has_advance(raw_font, glyph_id):
        return True
    try:
        has_path = not raw_font.pathForGlyph(glyph_id).isEmpty()
    except RuntimeError:
        has_path = False
    if has_path:
        return True
    try:
        alpha = raw_font.alphaMapForGlyph(glyph_id)
        return not alpha.isNull() and alpha.width() > 0 and alpha.height() > 0
    except RuntimeError:
        return False


def _raw_font_key(raw_font: QRawFont) -> tuple[str, str, str]:
    try:
        family = raw_font.familyName() or ""
    except RuntimeError:
        family = ""
    try:
        style = raw_font.styleName() or ""
    except RuntimeError:
        style = ""
    try:
        weight = raw_font.weight()
        weight = getattr(weight, "value", weight)
        weight = str(int(weight))
    except (RuntimeError, TypeError, ValueError, OverflowError):
        weight = ""
    return family, style, weight


def _glyph_spec_via_layout(cdpt: str, font_size: int) -> GlyphSpec | None:
    _, _, layout, _ = _create_text_layout(cdpt, font_size, 1.0)
    if layout is None:
        return None
    whitespace = None
    for run in layout.glyphRuns():
        raw_font = run.rawFont()
        for glyph_id in run.glyphIndexes():
            if _glyph_renderable(raw_font, glyph_id, cdpt):
                return GlyphSpec(
                    raw_font, int(glyph_id), ("qt-layout",) + _raw_font_key(raw_font)
                )
            if (
                whitespace is None
                and cdpt.isspace()
                and _glyph_has_advance(raw_font, glyph_id)
            ):
                whitespace = GlyphSpec(
                    raw_font, int(glyph_id), ("qt-layout",) + _raw_font_key(raw_font)
                )
    return whitespace


def _glyph_spec(cdpt: str, font_size: int) -> GlyphSpec:
    state = _state()
    # 缓存 key 含当前字体家族和样式，避免切换字体后命中旧缓存
    key = (cdpt, int(font_size), state.font_family, state.font_style, bool(state.bold))
    cached = _cache_get(state.glyph_specs, key)
    if cached is not None:
        return cached
    spec = _glyph_spec_via_layout(cdpt, font_size)
    if spec is None:
        if cdpt in (" ", "?", "□"):
            raise RuntimeError(f"Character '{cdpt}' not found in any font.")
        for placeholder in ("?", "□", " "):
            if placeholder != cdpt:
                try:
                    spec = _glyph_spec(placeholder, font_size)
                    break
                except RuntimeError:
                    continue
    if spec is None:
        raise RuntimeError("No placeholder character found in any font.")
    return _cache_put(state.glyph_specs, key, spec, _GLYPH_SPEC_CACHE_MAX)


def _qimage_alpha_to_array(image: QImage) -> np.ndarray:
    ptr = image.bits()
    ptr.setsize(image.sizeInBytes())
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape(
        (image.height(), image.bytesPerLine() // 4, 4)
    )
    return arr[:, : image.width(), 3].copy()


def _rasterize_glyph_runs_hinted(
    glyph_runs,
) -> tuple[np.ndarray, int, int]:
    """使用系统原生字体引擎（DirectWrite / FreeType，带 Hinting）光栅化字形序列。

    返回紧裁非零墨迹后的 ``(alpha, left, top)``，其中 ``(left, top)`` 与
    ``glyph_runs`` 的原始坐标空间一致（单字时相对基线 ``(0, 0)``，横排行时相对
    ``QTextLine`` 左上原点 ``(0, 0)``）。
    """
    runs = list(glyph_runs or ())
    if not runs:
        return np.zeros((0, 0), dtype=np.uint8), 0, 0

    min_x = math.inf
    min_y = math.inf
    max_x = -math.inf
    max_y = -math.inf
    max_pixel_size = 0.0
    valid_runs = []
    for run in runs:
        raw_font = run.rawFont()
        gids = run.glyphIndexes()
        positions = run.positions()
        if not gids or not positions:
            continue
        has_any = False
        for gid, pos in zip(gids, positions):
            if not gid:
                continue
            try:
                br = raw_font.boundingRect(gid)
            except RuntimeError:
                continue
            if br.isEmpty() or br.width() <= 0 or br.height() <= 0:
                continue
            px, py = float(pos.x()), float(pos.y())
            min_x = min(min_x, px + br.left())
            min_y = min(min_y, py + br.top())
            max_x = max(max_x, px + br.right())
            max_y = max(max_y, py + br.bottom())
            has_any = True
        if has_any:
            try:
                max_pixel_size = max(max_pixel_size, float(raw_font.pixelSize()))
            except RuntimeError:
                pass
            valid_runs.append(run)

    if not valid_runs or not math.isfinite(min_x) or max_x <= min_x or max_y <= min_y:
        return np.zeros((0, 0), dtype=np.uint8), 0, 0

    margin = max(4, math.ceil(max_pixel_size * 0.12))
    canvas_left = math.floor(min_x) - margin
    canvas_top = math.floor(min_y) - margin
    width = max(1, math.ceil(max_x) - canvas_left + margin)
    height = max(1, math.ceil(max_y) - canvas_top + margin)

    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setPen(QColor(255, 255, 255, 255))
        origin = QPointF(float(-canvas_left), float(-canvas_top))
        for run in valid_runs:
            painter.drawGlyphRun(origin, run)
    finally:
        painter.end()

    alpha = _qimage_alpha_to_array(image)
    nz = cv2.findNonZero(alpha)
    if nz is None:
        return np.zeros((0, 0), dtype=np.uint8), int(canvas_left), int(canvas_top)
    x0, y0, bw, bh = cv2.boundingRect(nz)
    return (
        alpha[y0 : y0 + bh, x0 : x0 + bw].copy(),
        int(canvas_left + x0),
        int(canvas_top + y0),
    )


def _rasterize_single_glyph_hinted(
    raw_font: QRawFont, glyph_id: int
) -> tuple[np.ndarray, int, int]:
    if not glyph_id:
        return np.zeros((0, 0), dtype=np.uint8), 0, 0
    glyph_run = QGlyphRun()
    glyph_run.setRawFont(raw_font)
    glyph_run.setGlyphIndexes([int(glyph_id)])
    glyph_run.setPositions([QPointF(0.0, 0.0)])
    return _rasterize_glyph_runs_hinted((glyph_run,))


def _rasterize_path(path: QPainterPath) -> tuple[np.ndarray, int, int]:
    if path.isEmpty():
        return np.zeros((0, 0), dtype=np.uint8), 0, 0
    rect = path.boundingRect()
    left, top = math.floor(rect.left()), math.floor(rect.top())
    width = max(0, math.ceil(rect.right()) - left)
    height = max(0, math.ceil(rect.bottom()) - top)
    if width <= 0 or height <= 0:
        return np.zeros((0, 0), dtype=np.uint8), left, top
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(255, 255, 255, 255))
    painter.translate(-left, -top)
    painter.drawPath(path)
    painter.end()
    return _qimage_alpha_to_array(image), left, top


def _rasterize_stroked_path(
    path: QPainterPath,
    stroke_width_px: float,
    pad: int | None = None,
) -> tuple[np.ndarray, int, int]:
    """光栅化矢量路径的外扩描边（含实心内部），避免位图二值化与半透明灰边。"""
    if path is None or path.isEmpty():
        return np.zeros((0, 0), dtype=np.uint8), 0, 0
    stroke_width = max(float(stroke_width_px), 0.0)
    if stroke_width <= 0.0:
        return _rasterize_path(path)
    rect = path.boundingRect()
    fill_left, fill_top = math.floor(rect.left()), math.floor(rect.top())
    fill_width = max(0, math.ceil(rect.right()) - fill_left)
    fill_height = max(0, math.ceil(rect.bottom()) - fill_top)
    if fill_width <= 0 or fill_height <= 0:
        return np.zeros((0, 0), dtype=np.uint8), fill_left, fill_top
    stroke_pad = math.ceil(stroke_width) + 1 if pad is None else max(int(pad), 0)
    left = fill_left - stroke_pad
    top = fill_top - stroke_pad
    width = fill_width + stroke_pad * 2
    height = fill_height + stroke_pad * 2
    pen = QPen(QColor(255, 255, 255, 255))
    pen.setWidthF(2.0 * stroke_width)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(255, 255, 255, 255))
        painter.setPen(pen)
        painter.translate(-left, -top)
        painter.drawPath(path)
    finally:
        painter.end()
    return _qimage_alpha_to_array(image), left, top


def _map_path_about_center(path: QPainterPath, transform: QTransform) -> QPainterPath:
    """Apply a vector transform while preserving the current ink-box center."""
    if path.isEmpty() or transform.isIdentity():
        return path
    center = path.boundingRect().center()
    mapped = transform.map(path)
    mapped_center = mapped.boundingRect().center()
    mapped.translate(center.x() - mapped_center.x(), center.y() - mapped_center.y())
    return mapped


def _scale_path_about_center(
    path: QPainterPath, scale_x: float, scale_y: float
) -> QPainterPath:
    if scale_x == 1.0 and scale_y == 1.0:
        return path
    return _map_path_about_center(
        path, QTransform.fromScale(float(scale_x), float(scale_y))
    )


def _glyph_raster(
    cdpt: str,
    font_size: int,
    shear: float = 0.0,
    rotation: float = 0.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> GlyphRaster:
    """字形 alpha 位图与度量；剪切、旋转、拉伸均在矢量轮廓上完成。

    pathForGlyph 的轮廓坐标以基线为原点。斜体先绕基线剪切；竖排自动旋转
    和宽高拉伸随后以墨迹框中心为锚点执行，最后只光栅化一次，避免位图二次
    缩放造成边缘模糊。advance 不随这些视觉变换改变。
    """
    spec = _glyph_spec(cdpt, font_size)
    state = _state()
    key = (
        spec.cache_key,
        spec.glyph_id,
        int(font_size),
        round(float(shear), 4),
        round(float(rotation), 4),
        round(float(scale_x), 4),
        round(float(scale_y), 4),
    )
    cached = _cache_get(state.glyphs, key)
    if cached is not None:
        return cached

    advances = (
        spec.raw_font.advancesForGlyphIndexes([spec.glyph_id]) if spec.glyph_id else []
    )
    advance = advances[0] if advances else QPointF(float(font_size), float(font_size))

    use_hinted_raster = (
        not shear
        and scale_x == 1.0
        and scale_y == 1.0
        and rotation in (0.0, 90.0)
    )
    if use_hinted_raster:
        alpha, left, top = _rasterize_single_glyph_hinted(
            spec.raw_font, spec.glyph_id
        )
        if rotation == 90.0 and alpha.size:
            old_h, old_w = alpha.shape[:2]
            cx = float(left) + old_w / 2.0
            cy = float(top) + old_h / 2.0
            alpha = np.ascontiguousarray(np.rot90(alpha, k=-1))
            left = round(cx - alpha.shape[1] / 2.0)
            top = round(cy - alpha.shape[0] / 2.0)
        ink_w = alpha.shape[1] if alpha.size else 0
        ink_h = alpha.shape[0] if alpha.size else 0
        # 仅当主体实墨（而非边缘低透明度抗锯齿像素）真正超出字号框时才扩大槽位推进，
        # 避免 14~18px 小字号下个别字因 1px 抗锯齿灰边使竖排 advance_y 跳大 1~2px。
        solid_nz = (
            cv2.findNonZero((alpha >= 96).astype(np.uint8))
            if alpha.size
            else None
        )
        solid_h = int(cv2.boundingRect(solid_nz)[3]) if solid_nz is not None else ink_h
        advance_x = (
            round(advance.x()) if advance.x() else max(ink_w, font_size)
        )
        advance_y = (
            round(advance.y()) if advance.y() else max(solid_h, font_size)
        )
        raster = GlyphRaster(
            alpha,
            int(left),
            int(-top),
            int(advance_x),
            int(advance_y),
            int(top),
            max(ink_w, int(advance_x), 1),
            path=None,
        )
        return _cache_put(state.glyphs, key, raster, _GLYPH_RASTER_CACHE_MAX)

    path = spec.raw_font.pathForGlyph(spec.glyph_id)
    if shear:
        path = QTransform(1.0, 0.0, float(shear), 1.0, 0.0, 0.0).map(path)
    if rotation:
        rotation_transform = QTransform()
        rotation_transform.rotate(float(rotation))
        path = _map_path_about_center(path, rotation_transform)
    path = _scale_path_about_center(path, scale_x, scale_y)
    alpha, left, top = _rasterize_path(path)
    metrics = path.boundingRect()
    advance_x = (
        round(advance.x()) if advance.x() else max(round(metrics.width()), font_size)
    )
    advance_y = (
        round(advance.y()) if advance.y() else max(round(metrics.height()), font_size)
    )
    raster = GlyphRaster(
        alpha,
        int(left),
        int(-top),
        int(advance_x),
        int(advance_y),
        int(top),
        max(round(metrics.width()), int(advance_x), 1),
        path=path,
    )
    return _cache_put(state.glyphs, key, raster, _GLYPH_RASTER_CACHE_MAX)
