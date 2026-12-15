"""Helpers for mapping an editor text region back to image-mask pixels."""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np

from .document_state import normalize_binary_mask, resize_mask_nearest


def normalize_mask_for_shape(mask: Any, shape: tuple[int, int]) -> np.ndarray:
    """Return a binary mask at ``shape``, reusing canonical model data when possible."""
    normalized = normalize_binary_mask(mask)
    if normalized is None:
        return np.zeros(shape, dtype=np.uint8)
    if normalized.shape == tuple(shape):
        return normalized
    # 用统一的整数采样，不用 cv2.INTER_NEAREST：后者按浮点比例取整，非整数
    # 倍率下会和撤销补丁的映射差一列，撤销后残留笔画。
    resized = resize_mask_nearest(normalized, tuple(shape))
    return np.where(resized > 0, 255, 0).astype(np.uint8)


def build_region_mask(
    region_data: dict[str, Any], shape: tuple[int, int], expand_px: int = 0
) -> np.ndarray:
    """Build a binary image mask for the source polygons in one text region."""
    height, width = (int(shape[0]), int(shape[1]))
    result = np.zeros((max(0, height), max(0, width)), dtype=np.uint8)
    if result.size == 0 or not isinstance(region_data, dict):
        return result

    lines = region_data.get("lines", [])
    try:
        lines_array = np.asarray(lines, dtype=np.float32)
    except (TypeError, ValueError):
        return result

    if lines_array.ndim == 2:
        lines_array = lines_array[None, ...]
    if lines_array.ndim != 3 or lines_array.shape[2] != 2:
        return result

    polygons = []
    for line in lines_array:
        if line.shape[0] < 3 or not np.all(np.isfinite(line)):
            continue
        points = np.rint(line).astype(np.int32)
        points[:, 0] = np.clip(points[:, 0], 0, max(width - 1, 0))
        points[:, 1] = np.clip(points[:, 1], 0, max(height - 1, 0))
        if len(np.unique(points, axis=0)) >= 3:
            polygons.append(points)

    if not polygons:
        return result
    cv2.fillPoly(result, polygons, 255)

    expand_px = max(0, int(expand_px))
    if expand_px:
        kernel_size = expand_px * 2 + 1
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE,
            (kernel_size, kernel_size),
        )
        result = cv2.dilate(result, kernel)
    return result


def collect_region_points(region_data: dict[str, Any]) -> list[tuple[float, float]]:
    """Return every vertex that describes ``region_data`` in image coordinates."""
    if not isinstance(region_data, dict):
        return []

    points: list[tuple[float, float]] = []
    for key in ("lines", "polygons"):
        for polygon in region_data.get(key) or []:
            try:
                array = np.asarray(polygon, dtype=np.float32)
            except (TypeError, ValueError):
                continue
            if array.ndim != 2 or array.shape[1] != 2:
                continue
            for x, y in array:
                if np.isfinite(x) and np.isfinite(y):
                    points.append((float(x), float(y)))

    if points:
        return points

    # Hand-drawn boxes may only carry local frame data plus a center point.
    frame = region_data.get("white_frame_rect_local")
    center = region_data.get("center")
    if frame is None or center is None:
        return []
    try:
        left, top, right, bottom = (float(value) for value in frame)
        cx, cy = float(center[0]), float(center[1])
    except (TypeError, ValueError, IndexError):
        return []
    return [
        (cx + left, cy + top),
        (cx + right, cy + top),
        (cx + right, cy + bottom),
        (cx + left, cy + bottom),
    ]


def region_bounds(
    region_data: dict[str, Any],
) -> tuple[float, float, float, float] | None:
    """Axis-aligned bounding box of a region in image coordinates."""
    points = collect_region_points(region_data)
    if not points:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return min(xs), min(ys), max(xs), max(ys)


def local_rect_from_quad(
    points: list[list[float]] | list[tuple[float, float]],
) -> list[float] | None:
    """由图像坐标里四边形的边长还原「未旋转」的局部矩形。

    ``white_frame_rect_local`` 的语义是局部坐标：显示与蒙版都会再按 ``angle``
    旋转一次（``RegionGeometryState.local_to_world`` / ``region_frame_bounds``）。
    因此这里只能存框自身的宽高，不能存旋转后四角的外接框——90° 时 80×40 的框
    外接框是 40×80，再旋转一次又变回 80×40，和用户刚画的框、和 ``lines``
    多边形都对不上。边长按四边形顺序取，与旋转角度无关。
    """
    if not isinstance(points, (list, tuple)) or len(points) < 4:
        return None
    try:
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = (
            (float(p[0]), float(p[1])) for p in points[:4]
        )
    except (TypeError, ValueError, IndexError):
        return None
    width = math.hypot(x1 - x0, y1 - y0)
    height = math.hypot(x3 - x0, y3 - y0)
    if width <= 0 or height <= 0:
        return None
    half_w, half_h = width / 2.0, height / 2.0
    return [-half_w, -half_h, half_w, half_h]


def region_frame_bounds(
    region_data: dict[str, Any],
) -> tuple[float, float, float, float] | None:
    """Bounding box of the *visible* white frame in image coordinates.

    白框被拖动/缩放后只会改写 ``white_frame_rect_local`` / ``white_frame_quad_local``，
    ``lines`` 仍是 OCR 时的文字顶点。整框涂抹要跟随用户看到的框，所以这里单独解析
    白框并把本地坐标按 ``center`` 与 ``angle`` 换算回图像坐标。
    """
    if not isinstance(region_data, dict):
        return None

    local_points: list[tuple[float, float]] | None = None
    quad = region_data.get("white_frame_quad_local")
    if isinstance(quad, (list, tuple)) and len(quad) >= 4:
        try:
            local_points = [(float(point[0]), float(point[1])) for point in quad[:4]]
        except (TypeError, ValueError, IndexError):
            local_points = None

    if local_points is None:
        frame = region_data.get("white_frame_rect_local")
        if isinstance(frame, (list, tuple)) and len(frame) == 4:
            try:
                left, top, right, bottom = (float(value) for value in frame)
            except (TypeError, ValueError):
                return None
            local_points = [
                (left, top),
                (right, top),
                (right, bottom),
                (left, bottom),
            ]

    if local_points is None:
        return None

    center = region_data.get("center")
    try:
        center_x, center_y = float(center[0]), float(center[1])
    except (TypeError, ValueError, IndexError):
        return None

    try:
        angle = float(region_data.get("angle") or 0.0)
    except (TypeError, ValueError):
        angle = 0.0
    if angle:
        radians = math.radians(angle)
        cos_a, sin_a = math.cos(radians), math.sin(radians)
    else:
        cos_a, sin_a = 1.0, 0.0

    xs = []
    ys = []
    for local_x, local_y in local_points:
        xs.append(center_x + local_x * cos_a - local_y * sin_a)
        ys.append(center_y + local_x * sin_a + local_y * cos_a)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def build_region_rect_mask(
    region_data: dict[str, Any], shape: tuple[int, int], expand_px: int = 0
) -> np.ndarray:
    """Fill the whole visible box of one region (box mode).

    Prefers the current white frame so dragging or resizing the box is honoured;
    falls back to the text-line bounding box for regions without a frame.
    """
    height, width = (int(shape[0]), int(shape[1]))
    result = np.zeros((max(0, height), max(0, width)), dtype=np.uint8)
    bounds = region_frame_bounds(region_data) or region_bounds(region_data)
    if result.size == 0 or bounds is None:
        return result

    x1, y1, x2, y2 = bounds
    expand_px = max(0, int(expand_px))
    left = int(np.floor(x1)) - expand_px
    top = int(np.floor(y1)) - expand_px
    right = int(np.ceil(x2)) + expand_px
    bottom = int(np.ceil(y2)) + expand_px
    left = max(0, left)
    top = max(0, top)
    right = min(width - 1, right)
    bottom = min(height - 1, bottom)
    if right <= left or bottom <= top:
        return result
    cv2.rectangle(result, (left, top), (right, bottom), 255, thickness=-1)
    return result


def scale_region_geometry(
    region_data: dict[str, Any], scale_x: float, scale_y: float
) -> dict[str, Any]:
    """Return a copy of ``region_data`` with raster coordinates scaled."""
    if not isinstance(region_data, dict):
        return region_data
    scaled = dict(region_data)
    frame = region_data.get("white_frame_rect_local")
    if frame is not None:
        try:
            left, top, right, bottom = (float(value) for value in frame)
            scaled["white_frame_rect_local"] = [
                left * scale_x,
                top * scale_y,
                right * scale_x,
                bottom * scale_y,
            ]
        except (TypeError, ValueError):
            scaled.pop("white_frame_rect_local", None)
    for key in ("lines", "polygons"):
        polygons = region_data.get(key)
        if not polygons:
            continue
        copied = []
        for polygon in polygons:
            points = []
            for point in polygon:
                try:
                    points.append([float(point[0]) * scale_x, float(point[1]) * scale_y])
                except (TypeError, ValueError, IndexError):
                    continue
            if points:
                copied.append(points)
        if copied:
            scaled[key] = copied
    center = region_data.get("center")
    try:
        scaled["center"] = [float(center[0]) * scale_x, float(center[1]) * scale_y]
    except (TypeError, ValueError, IndexError):
        pass
    return scaled


def build_regions_mask(
    regions: Any,
    shape: tuple[int, int],
    *,
    whole_box: bool = False,
    expand_px: int = 0,
    source_shape: tuple[int, int] | None = None,
) -> np.ndarray:
    """Union mask for several regions.

    ``whole_box`` fills each region's bounding rectangle, otherwise only the
    text-line polygons are used (the "erase text" behaviour).  ``source_shape``
    is the coordinate space of the regions; pass it when the mask resolution
    differs from the image so points are scaled before rasterising.
    """
    height, width = (int(shape[0]), int(shape[1]))
    result = np.zeros((max(0, height), max(0, width)), dtype=np.uint8)
    if result.size == 0:
        return result

    region_list = list(regions or [])
    if source_shape is not None:
        source_h, source_w = int(source_shape[0]), int(source_shape[1])
        if (
            source_h > 0
            and source_w > 0
            and (source_h, source_w) != (height, width)
        ):
            scale_x = width / float(source_w)
            scale_y = height / float(source_h)
            region_list = [
                scale_region_geometry(region, scale_x, scale_y)
                for region in region_list
            ]

    for region_data in region_list:
        if whole_box:
            part = build_region_rect_mask(region_data, (height, width), expand_px)
        else:
            part = build_region_mask(region_data, (height, width), expand_px)
            if not np.any(part):
                # 没有行多边形时退化成整框，避免"抹字"点不动
                part = build_region_rect_mask(region_data, (height, width), expand_px)
        if np.any(part):
            result = cv2.bitwise_or(result, part)
    return result


def remove_region_from_mask(
    mask: Any, region_data: dict[str, Any], expand_px: int = 0
) -> np.ndarray | None:
    """Return ``mask`` with pixels belonging to ``region_data`` cleared."""
    if mask is None:
        return None
    try:
        normalized = normalize_binary_mask(mask)
    except ValueError:
        return None
    region_mask = build_region_mask(region_data, normalized.shape, expand_px)
    return cv2.bitwise_and(normalized, cv2.bitwise_not(region_mask))
