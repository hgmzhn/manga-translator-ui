"""Helpers for mapping an editor text region back to image-mask pixels."""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np

from .document_state import normalize_binary_mask, resize_mask_nearest
from .region_geometry_state import RegionGeometryState, is_quad_like


def _finite_angle(region_data: dict[str, Any]) -> float:
    try:
        angle = float(region_data.get("angle") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return angle if math.isfinite(angle) else 0.0


def _lines_world_polygons(region_data: dict[str, Any]) -> list[np.ndarray]:
    """Return finite line polygons in world/image coordinates.

    Matches ``TextBlock.to_dict()`` / ``RegionGeometryState`` convention:
    ``region_data["lines"]`` stores unrotated polygons and must be rotated by
    ``+angle`` around the lines' bounding-rect center to recover image pixels.
    """
    if not isinstance(region_data, dict):
        return []
    raw_lines = region_data.get("lines")
    if not raw_lines:
        return []

    parsed: list[np.ndarray] = []
    try:
        arr = np.asarray(raw_lines, dtype=np.float64)
    except (TypeError, ValueError):
        # Support ragged per-line polygon vertex counts cleanly
        arr = None

    if arr is not None and arr.ndim == 2 and arr.shape[1] == 2:
        if arr.shape[0] >= 3 and np.all(np.isfinite(arr)):
            parsed.append(arr)
    elif arr is not None and arr.ndim == 3 and arr.shape[2] == 2:
        for poly in arr:
            if poly.shape[0] >= 3 and np.all(np.isfinite(poly)):
                parsed.append(poly)
    else:
        for poly in raw_lines:
            try:
                poly_arr = np.asarray(poly, dtype=np.float64)
            except (TypeError, ValueError):
                continue
            if poly_arr.ndim == 2 and poly_arr.shape[1] == 2 and poly_arr.shape[0] >= 3 and np.all(np.isfinite(poly_arr)):
                parsed.append(poly_arr)

    if not parsed:
        return []

    angle = _finite_angle(region_data)
    if abs(angle) <= 1e-6:
        return parsed

    all_vertices = np.vstack(parsed).astype(np.float32)
    if len(all_vertices) >= 3:
        (cx, cy), _, _ = cv2.minAreaRect(all_vertices)
    else:
        cx = float(np.mean(all_vertices[:, 0]))
        cy = float(np.mean(all_vertices[:, 1]))

    rad = math.radians(angle)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    rotated: list[np.ndarray] = []
    for poly in parsed:
        dx = poly[:, 0] - cx
        dy = poly[:, 1] - cy
        wx = cx + dx * cos_a - dy * sin_a
        wy = cy + dx * sin_a + dy * cos_a
        rotated.append(np.column_stack((wx, wy)))
    return rotated


def _rasterize_world_polygons(
    polygons: list[np.ndarray],
    shape: tuple[int, int],
    *,
    expand_px: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> np.ndarray:
    height, width = (int(shape[0]), int(shape[1]))
    result = np.zeros((max(0, height), max(0, width)), dtype=np.uint8)
    if result.size == 0 or not polygons:
        return result

    scaled_polys: list[np.ndarray] = []
    for poly in polygons:
        pts = np.asarray(poly, dtype=np.float64)
        if pts.ndim != 2 or pts.shape[1] != 2 or pts.shape[0] < 3 or not np.all(np.isfinite(pts)):
            continue
        if scale_x != 1.0 or scale_y != 1.0:
            pts = pts.copy()
            pts[:, 0] *= scale_x
            pts[:, 1] *= scale_y
        int_pts = np.rint(pts).astype(np.int32)
        if len(np.unique(int_pts, axis=0)) >= 3:
            scaled_polys.append(int_pts)

    if not scaled_polys:
        return result
    # 逐个填充取并集；一次传入多个多边形时 OpenCV 按奇偶规则会在重叠处留空洞
    for polygon in scaled_polys:
        cv2.fillPoly(result, [polygon], 255)

    expand_px = max(0, int(expand_px))
    if expand_px:
        kernel_size = expand_px * 2 + 1
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE,
            (kernel_size, kernel_size),
        )
        result = cv2.dilate(result, kernel)
    return result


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
    region_data: dict[str, Any],
    shape: tuple[int, int],
    expand_px: int = 0,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> np.ndarray:
    """Build a binary image mask for the source polygons in one text region."""
    polygons = _lines_world_polygons(region_data)
    return _rasterize_world_polygons(
        polygons,
        shape,
        expand_px=expand_px,
        scale_x=scale_x,
        scale_y=scale_y,
    )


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


def region_frame_polygon_world(
    region_data: dict[str, Any],
) -> list[tuple[float, float]] | None:
    """Return the *visible* white frame polygon (rect, rotated rect, or perspective quad) in image coordinates.

    Delegates to ``RegionGeometryState.from_region_data`` so ``has_custom_white_frame``,
    ``white_frame_quad_local``, ``white_frame_rect_local``, ``render_box_quad_local``,
    ``render_box_rect_local``, and missing-``center`` legacy fallback stay 1-for-1 with the editor.
    """
    if not isinstance(region_data, dict):
        return None

    geo = RegionGeometryState.from_region_data(region_data)
    local_poly = geo.white_frame_polygon_local()
    if local_poly is None:
        persp = region_data.get("perspective_quad")
        if is_quad_like(persp):
            pts = [(float(p[0]), float(p[1])) for p in persp[:4]]
            if all(math.isfinite(x) and math.isfinite(y) for x, y in pts):
                return pts
        return None

    world_pts: list[tuple[float, float]] = []
    for lx, ly in local_poly:
        wx, wy = geo.local_to_world(float(lx), float(ly))
        if not (math.isfinite(wx) and math.isfinite(wy)):
            return None
        world_pts.append((float(wx), float(wy)))
    return world_pts if len(world_pts) >= 3 else None


def region_frame_bounds(
    region_data: dict[str, Any],
) -> tuple[float, float, float, float] | None:
    """Axis-aligned bounding box of the *visible* white frame in image coordinates."""
    world_pts = region_frame_polygon_world(region_data)
    if not world_pts:
        return None
    xs = [pt[0] for pt in world_pts]
    ys = [pt[1] for pt in world_pts]
    return min(xs), min(ys), max(xs), max(ys)


def build_region_rect_mask(
    region_data: dict[str, Any],
    shape: tuple[int, int],
    expand_px: int = 0,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> np.ndarray:
    """Fill the exact visible white frame of one region (rect, rotated rect, or perspective quad).

    Prefers ``RegionGeometryState``'s visible white frame so dragging, resizing, rotating,
    or perspective-warping the box is honoured; falls back to the region bounding box
    only when no frame polygon exists.
    """
    world_poly = region_frame_polygon_world(region_data)
    if world_poly is not None:
        return _rasterize_world_polygons(
            [np.asarray(world_poly, dtype=np.float64)],
            shape,
            expand_px=expand_px,
            scale_x=scale_x,
            scale_y=scale_y,
        )

    bounds = region_bounds(region_data)
    if bounds is None:
        height, width = (int(shape[0]), int(shape[1]))
        return np.zeros((max(0, height), max(0, width)), dtype=np.uint8)

    x1, y1, x2, y2 = bounds
    fallback_poly = np.array(
        [[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float64
    )
    return _rasterize_world_polygons(
        [fallback_poly],
        shape,
        expand_px=expand_px,
        scale_x=scale_x,
        scale_y=scale_y,
    )


def build_regions_mask(
    regions: Any,
    shape: tuple[int, int],
    *,
    whole_box: bool = False,
    expand_px: int = 0,
    source_shape: tuple[int, int] | None = None,
) -> np.ndarray:
    """Union mask for several regions.

    ``whole_box`` fills each region's exact visible white frame (including rotated
    and perspective quads); otherwise only the text-line polygons are used (the
    "erase text" behaviour). ``source_shape`` is the coordinate space of the regions;
    pass it when the mask resolution differs from the image so world vertices are
    scaled before rasterising.
    """
    height, width = (int(shape[0]), int(shape[1]))
    result = np.zeros((max(0, height), max(0, width)), dtype=np.uint8)
    if result.size == 0:
        return result

    scale_x, scale_y = 1.0, 1.0
    if source_shape is not None:
        source_h, source_w = int(source_shape[0]), int(source_shape[1])
        if (
            source_h > 0
            and source_w > 0
            and (source_h, source_w) != (height, width)
        ):
            scale_x = width / float(source_w)
            scale_y = height / float(source_h)

    for region_data in list(regions or []):
        if whole_box:
            part = build_region_rect_mask(
                region_data,
                (height, width),
                expand_px,
                scale_x=scale_x,
                scale_y=scale_y,
            )
        else:
            part = build_region_mask(
                region_data,
                (height, width),
                expand_px,
                scale_x=scale_x,
                scale_y=scale_y,
            )
            if not np.any(part):
                # 没有行多边形时退化成整框，避免"抹字"点不动
                part = build_region_rect_mask(
                    region_data,
                    (height, width),
                    expand_px,
                    scale_x=scale_x,
                    scale_y=scale_y,
                )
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
