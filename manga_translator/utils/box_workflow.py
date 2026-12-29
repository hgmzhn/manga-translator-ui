"""Utilities for detect-only and translate-from-boxes workflows."""

from __future__ import annotations

import base64
import json
import logging
import math
import os
from typing import Any, List, Optional, Tuple

import cv2
import numpy as np

from .path_manager import find_json_path

logger = logging.getLogger("manga_translator")

_MASK_COVERAGE_MIN_PIXELS = 16


def encode_single_channel_mask_b64(mask: Optional[np.ndarray]) -> Optional[str]:
    """Encode a 2D/3D mask array into a base64 PNG string (single-channel uint8)."""
    if mask is None:
        return None
    arr = np.asarray(mask)
    if arr.size == 0:
        return None
    if arr.ndim == 3:
        arr = arr[..., 0]
    if arr.ndim != 2:
        return None
    arr_u8 = arr.astype(np.uint8, copy=False)
    ok, buf = cv2.imencode(".png", arr_u8)
    if not ok:
        return None
    return base64.b64encode(buf.tobytes()).decode("utf-8")


def decode_single_channel_mask_b64(raw_value: Any) -> Optional[np.ndarray]:
    """Decode a base64 PNG string or array back into a 2D uint8 mask."""
    if raw_value is None:
        return None
    if isinstance(raw_value, np.ndarray):
        arr = raw_value
    elif isinstance(raw_value, str) and raw_value:
        try:
            raw_bytes = base64.b64decode(raw_value)
            arr = cv2.imdecode(
                np.frombuffer(raw_bytes, dtype=np.uint8),
                cv2.IMREAD_UNCHANGED,
            )
        except Exception as exc:
            logger.warning("Failed to decode base64 mask: %s", exc)
            return None
    elif isinstance(raw_value, list):
        arr = np.asarray(raw_value, dtype=np.uint8)
    else:
        return None

    if arr is None or arr.size == 0:
        return None
    if arr.ndim == 3:
        arr = arr[..., 0]
    if arr.ndim != 2:
        return None
    return arr.astype(np.uint8, copy=False)


def serialize_detected_panels(panels: Any) -> Optional[List[List[int]]]:
    """Convert detected panel boxes into a JSON-serializable [[x1, y1, x2, y2], ...] list."""
    if not panels:
        return None
    out: List[List[int]] = []
    for item in panels:
        try:
            if len(item) >= 4:
                x1, y1, x2, y2 = (int(round(float(item[i]))) for i in range(4))
                if x2 > x1 and y2 > y1:
                    out.append([x1, y1, x2, y2])
        except (TypeError, ValueError):
            continue
    return out or None


def parse_detected_panels(raw_panels: Any) -> Optional[List[Tuple[int, int, int, int]]]:
    """Parse JSON-stored panel boxes back into a list of (x1, y1, x2, y2) tuples."""
    if not isinstance(raw_panels, list):
        return None
    out: List[Tuple[int, int, int, int]] = []
    for item in raw_panels:
        if not isinstance(item, (list, tuple)) or len(item) < 4:
            continue
        try:
            x1, y1, x2, y2 = (int(round(float(item[i]))) for i in range(4))
            if x2 > x1 and y2 > y1:
                out.append((x1, y1, x2, y2))
        except (TypeError, ValueError):
            continue
    return out or None


def _is_valid_point_pair(value: Any) -> bool:
    if not isinstance(value, (list, tuple, np.ndarray)) or len(value) < 2:
        return False
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return False
    return math.isfinite(x) and math.isfinite(y)


def _is_valid_rect4(value: Any) -> bool:
    if not isinstance(value, (list, tuple, np.ndarray)) or len(value) != 4:
        return False
    try:
        l, t, r, b = (float(value[i]) for i in range(4))
    except (TypeError, ValueError):
        return False
    return all(math.isfinite(v) for v in (l, t, r, b)) and r > l and b > t


def _is_valid_quad4(value: Any) -> bool:
    if not isinstance(value, (list, tuple, np.ndarray)) or len(value) != 4:
        return False
    return all(_is_valid_point_pair(pt) for pt in value)


def _compute_lines_center(lines_arr: np.ndarray) -> Tuple[float, float]:
    verts = lines_arr.reshape((-1, 2)).astype(np.float32)
    if len(verts) >= 3:
        (cx, cy), _, _ = cv2.minAreaRect(verts)
        return float(cx), float(cy)
    if len(verts) > 0:
        return float(np.mean(verts[:, 0])), float(np.mean(verts[:, 1]))
    return 0.0, 0.0


def _local_points_to_world(
    local_pts: np.ndarray,
    center: Tuple[float, float],
    angle_deg: float,
) -> np.ndarray:
    cx, cy = float(center[0]), float(center[1])
    if abs(angle_deg) <= 1e-6:
        out = local_pts.astype(np.float64, copy=True)
        out[..., 0] += cx
        out[..., 1] += cy
        return out

    rad = math.radians(angle_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    lx = local_pts[..., 0].astype(np.float64, copy=False)
    ly = local_pts[..., 1].astype(np.float64, copy=False)
    wx = cx + lx * cos_a - ly * sin_a
    wy = cy + lx * sin_a + ly * cos_a
    return np.stack([wx, wy], axis=-1)


def normalize_lines_array(raw_lines: Any) -> Optional[np.ndarray]:
    """Normalize a JSON `lines` value into shape (N, 4, 2) float64, or None."""
    if raw_lines is None:
        return None
    try:
        arr = np.asarray(raw_lines, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if arr.ndim == 2 and arr.shape == (4, 2):
        arr = arr.reshape(1, 4, 2)
    if arr.ndim != 3 or arr.shape[0] == 0 or arr.shape[1] != 4 or arr.shape[2] != 2:
        return None
    if not np.all(np.isfinite(arr)):
        return None
    return arr


def resolve_saved_region_world_lines(
    region_data: dict,
) -> Tuple[Optional[np.ndarray], bool]:
    """Resolve authoritative world-space polygons (N, 4, 2) from a saved region dict.

    Returns ``(world_lines, is_custom_box)``:
    - When the user moved/resized/created the box in the editor
      (``has_custom_white_frame=True`` with a valid local quad or rect),
      converts that local box into a single world-space quad ``(1, 4, 2)``.
    - Otherwise re-rotates stored unrotated ``lines`` around ``center`` by
      ``+angle`` back to world coordinates, preserving any center shift applied
      by alignment tools.
    """
    if not isinstance(region_data, dict):
        return None, False

    raw_angle = region_data.get("angle", 0.0)
    try:
        angle_deg = float(raw_angle) if raw_angle is not None else 0.0
        if not math.isfinite(angle_deg):
            angle_deg = 0.0
    except (TypeError, ValueError):
        angle_deg = 0.0

    lines_arr = normalize_lines_array(region_data.get("lines"))
    saved_center = region_data.get("center")
    has_saved_center = _is_valid_point_pair(saved_center)
    if has_saved_center:
        center = (float(saved_center[0]), float(saved_center[1]))
    elif lines_arr is not None:
        center = _compute_lines_center(lines_arr)
    else:
        return None, False

    has_custom = bool(region_data.get("has_custom_white_frame", False))
    custom_quad = region_data.get("white_frame_quad_local")
    custom_rect = region_data.get("white_frame_rect_local")

    if has_custom and _is_valid_quad4(custom_quad):
        local_quad = np.asarray(
            [[float(pt[0]), float(pt[1])] for pt in custom_quad],
            dtype=np.float64,
        )
        world_quad = _local_points_to_world(local_quad, center, angle_deg)
        return world_quad.reshape(1, 4, 2), True

    if has_custom and _is_valid_rect4(custom_rect):
        left, top, right, bottom = (float(v) for v in custom_rect)
        local_quad = np.array(
            [
                [left, top],
                [right, top],
                [right, bottom],
                [left, bottom],
            ],
            dtype=np.float64,
        )
        world_quad = _local_points_to_world(local_quad, center, angle_deg)
        return world_quad.reshape(1, 4, 2), True

    if lines_arr is None:
        return None, False

    lines_center = _compute_lines_center(lines_arr)
    local_lines = lines_arr.copy()
    local_lines[..., 0] -= lines_center[0]
    local_lines[..., 1] -= lines_center[1]
    world_lines = _local_points_to_world(local_lines, center, angle_deg)
    return world_lines, False


def _build_inset_polygon_mask(
    poly_pts: np.ndarray,
    img_h: int,
    img_w: int,
) -> Optional[Tuple[int, int, int, int, np.ndarray]]:
    """Render a polygon into its tight ROI and inset slightly so area1 < area2."""
    pts = np.round(np.asarray(poly_pts, dtype=np.float64).reshape(-1, 2)).astype(np.int32)
    if pts.shape[0] < 3:
        return None
    pts[:, 0] = np.clip(pts[:, 0], 0, max(img_w - 1, 0))
    pts[:, 1] = np.clip(pts[:, 1], 0, max(img_h - 1, 0))

    x0 = int(np.min(pts[:, 0]))
    y0 = int(np.min(pts[:, 1]))
    x1 = int(np.max(pts[:, 0])) + 1
    y1 = int(np.max(pts[:, 1])) + 1
    roi_w = x1 - x0
    roi_h = y1 - y0
    if roi_w <= 1 or roi_h <= 1:
        return None

    local_pts = pts.copy()
    local_pts[:, 0] -= x0
    local_pts[:, 1] -= y0
    poly_roi = np.zeros((roi_h, roi_w), dtype=np.uint8)
    cv2.fillPoly(poly_roi, [local_pts], 255)
    full_area = int(np.count_nonzero(poly_roi))
    if full_area <= 0:
        return None

    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    inset = None
    for iters in (2, 1):
        candidate = cv2.erode(poly_roi, kern, iterations=iters)
        if np.any(candidate):
            inset = candidate
            break
    if inset is None:
        # Very thin box: trim outer 1px border so connected component area stays strictly < polygon area.
        inset = poly_roi.copy()
        if roi_h > 2:
            inset[0, :] = 0
            inset[-1, :] = 0
        if roi_w > 2:
            inset[:, 0] = 0
            inset[:, -1] = 0
        if not np.any(inset):
            inset = poly_roi

    return x0, y0, x1, y1, inset


def ensure_mask_raw_covers_regions(
    mask_raw: Optional[np.ndarray],
    img_shape: Tuple[int, int],
    text_regions: List[Any],
    *,
    min_covered_pixels: int = _MASK_COVERAGE_MIN_PIXELS,
) -> np.ndarray:
    """Ensure every line polygon in ``text_regions`` has mask_raw seed pixels.

    Preserves existing detector stroke masks where present (deleted boxes are
    ignored automatically by mask refinement because they are absent from
    ``text_regions``), while seeding user-added or moved boxes that lack stroke
    pixels with a slightly inset polygon mask.
    """
    img_h, img_w = int(img_shape[0]), int(img_shape[1])
    if img_h <= 0 or img_w <= 0:
        return np.zeros((max(img_h, 0), max(img_w, 0)), dtype=np.uint8)

    if mask_raw is None or getattr(mask_raw, "size", 0) == 0:
        out = np.zeros((img_h, img_w), dtype=np.uint8)
    else:
        arr = np.asarray(mask_raw)
        if arr.ndim == 3:
            arr = arr[..., 0]
        if arr.shape[:2] != (img_h, img_w):
            arr = cv2.resize(arr, (img_w, img_h), interpolation=cv2.INTER_NEAREST)
        out = np.where(arr > 0, np.uint8(255), np.uint8(0))

    seeded_lines = 0
    expanded_seeded_lines = 0
    for region in text_regions or []:
        lines = getattr(region, "lines", None)
        if lines is None:
            continue
        lines_arr = normalize_lines_array(lines)
        if lines_arr is None:
            continue
        is_custom_box = bool(getattr(region, "_is_custom_box", False))
        for poly in lines_arr:
            roi_info = _build_inset_polygon_mask(poly, img_h, img_w)
            if roi_info is None:
                continue
            x0, y0, x1, y1, inset_roi = roi_info
            roi_h, roi_w = y1 - y0, x1 - x0

            # Measure coverage inside the full polygon bounding area.
            pts = np.round(poly).astype(np.int32)
            pts[:, 0] = np.clip(pts[:, 0], 0, img_w - 1) - x0
            pts[:, 1] = np.clip(pts[:, 1], 0, img_h - 1) - y0
            poly_mask = np.zeros((roi_h, roi_w), dtype=np.uint8)
            cv2.fillPoly(poly_mask, [pts], 255)
            existing_in_poly = (out[y0:y1, x0:x1] > 0) & (poly_mask > 0)
            covered_px = int(np.count_nonzero(existing_in_poly))
            if covered_px < min_covered_pixels:
                roi_dst = out[y0:y1, x0:x1]
                np.maximum(roi_dst, inset_roi, out=roi_dst)
                seeded_lines += 1
            elif is_custom_box:
                # User expanded or shifted an existing box: keep original crisp
                # strokes where present, and seed any newly exposed wing outside
                # the original stroke bounding box so missed glyphs still erase.
                ys, xs = np.nonzero(existing_in_poly)
                pad = max(6, int(round(0.08 * min(roi_w, roi_h))))
                mx0 = max(int(xs.min()) - pad, 0)
                my0 = max(int(ys.min()) - pad, 0)
                mx1 = min(int(xs.max()) + 1 + pad, roi_w)
                my1 = min(int(ys.max()) + 1 + pad, roi_h)
                covered_zone = np.zeros((roi_h, roi_w), dtype=bool)
                covered_zone[my0:my1, mx0:mx1] = True
                uncovered_seed = np.where(
                    (inset_roi > 0) & (~covered_zone),
                    np.uint8(255),
                    np.uint8(0),
                )
                if int(np.count_nonzero(uncovered_seed)) >= min_covered_pixels:
                    roi_dst = out[y0:y1, x0:x1]
                    np.maximum(roi_dst, uncovered_seed, out=roi_dst)
                    expanded_seeded_lines += 1

    if seeded_lines > 0 or expanded_seeded_lines > 0:
        logger.info(
            "Seeded fallback mask_raw pixels: %d new/moved line(s), %d expanded custom box(es)",
            seeded_lines,
            expanded_seeded_lines,
        )

    return out


def load_detected_boxes_payload(image_path: str) -> Optional[dict]:
    """Load raw region dicts and cached detection masks from an image's JSON file."""
    if not image_path:
        return None
    json_path = find_json_path(image_path)
    if not json_path or not os.path.exists(json_path):
        return None

    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict) or not data:
        return None

    image_data = next(iter(data.values()))
    if isinstance(image_data, list):
        regions_data = image_data
        meta = {}
    elif isinstance(image_data, dict):
        regions_data = image_data.get("regions", [])
        meta = image_data
    else:
        return None

    if not isinstance(regions_data, list):
        return None

    detect_mask_raw = decode_single_channel_mask_b64(meta.get("detect_mask_raw"))
    if detect_mask_raw is None and meta.get("mask_raw") is not None:
        # Backward compatibility: reuse unrefined mask_raw (or refined mask as seed)
        # if the JSON came from an older export or manual save.
        detect_mask_raw = decode_single_channel_mask_b64(meta.get("mask_raw"))

    detect_bubble_mask = decode_single_channel_mask_b64(meta.get("detect_bubble_mask"))
    detect_panels = parse_detected_panels(meta.get("detect_panels"))

    return {
        "json_path": json_path,
        "regions": regions_data,
        "detect_mask_raw": detect_mask_raw,
        "detect_bubble_mask": detect_bubble_mask,
        "detect_panels": detect_panels,
        "detect_only": bool(meta.get("detect_only", False)),
        "upscale_ratio": meta.get("upscale_ratio"),
        "colorizer": meta.get("colorizer"),
        "original_width": meta.get("original_width"),
        "original_height": meta.get("original_height"),
    }
