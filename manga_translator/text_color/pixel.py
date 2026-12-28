"""Standalone original-image text color & outline estimation.

Pure OpenCV + NumPy, zero model/VRAM overhead, detector-agnostic (works with
tight glyph masks, coarse line masks, or polygon boxes alone).

Pipeline:
  0. Polygon-aware ROI cropping & adaptive working-scale resize (before heavy
     morphology) to keep runtime fast on CPU.
  1. Enclosed-stroke topology (`outlined_enclosed`) for lettering whose outline
     separates glyph fill from a similar-tone background, supporting both thick
     outlines (>= 3px) and thin outlines (1.5-2.5px) while strictly rejecting
     plain-text hollow counters (O/0/8/B/D/口/日/国) and tight speech bubbles.
  2. Plain ink/paper separation (`plain_ink` / `plain_chroma`) with:
     - Distance-transform stroke-core extraction & 3D RGB mode clustering
       (resistant to anti-aliasing washout and gradient/noise contamination).
     - Interior-core vs outer-shell reversal check (`outlined_core_chroma`) for
       thin colored/dark hairlines or equal-luma bright colored text wrapped in
       a bright/neutral outline (e.g., yellow+white or thin purple+white on dark).
     - Concentric outer-ring outline detection (`plain_with_outer_outline`),
       including an anti-AA segment-collinearity guard that safely enables 1px
       ring detection for thin 1.5-2px outlines.
  3. Calibrated confidence ("high" / "low") computed strictly on core ink pixels
     and a tight local paper ring.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np


RGB = Tuple[int, int, int]


@dataclass(frozen=True)
class TextColorEstimate:
    fg: RGB
    bg: Optional[RGB]
    has_outline: bool
    confidence: str  # "high" | "low"
    method: str
    outline_width: float = 0.0
    debug: str = ""


def _median_rgb(pixels: np.ndarray) -> RGB:
    pts = pixels.reshape(-1, 3)
    if pts.shape[0] == 0:
        return (0, 0, 0)
    med = np.median(pts, axis=0)
    return (
        int(round(float(med[0]))),
        int(round(float(med[1]))),
        int(round(float(med[2]))),
    )


def _dominant_rgb(pixels: np.ndarray, radius: int = 32) -> RGB:
    """Fast 3D RGB mode-cluster median (avoids blending multi-modal or AA pixels)."""
    pts = pixels.reshape(-1, 3)
    n = pts.shape[0]
    if n == 0:
        return (0, 0, 0)
    if n < 24:
        return _median_rgb(pts)

    # Quantize to 16-level bins per channel -> 12-bit key in [0, 4095]
    q = (pts >> 4).astype(np.int32)
    keys = (q[:, 0] << 8) | (q[:, 1] << 4) | q[:, 2]
    uniq, counts = np.unique(keys, return_counts=True)
    if uniq.size == 1:
        return _median_rgb(pts)

    # Pick densest bin (with 3x3x3 neighbor voting over top bins for smooth mode)
    top_k = min(12, uniq.size)
    top_idx = np.argpartition(counts, -top_k)[-top_k:]
    best_score = -1
    best_key = int(uniq[top_idx[0]])
    count_map = dict(zip(uniq.tolist(), counts.tolist()))
    for idx in top_idx:
        k = int(uniq[idx])
        r0, g0, b0 = (k >> 8) & 15, (k >> 4) & 15, k & 15
        score = 0
        for dr in (-1, 0, 1):
            rr = r0 + dr
            if rr < 0 or rr > 15:
                continue
            for dg in (-1, 0, 1):
                gg = g0 + dg
                if gg < 0 or gg > 15:
                    continue
                for db in (-1, 0, 1):
                    bb = b0 + db
                    if bb < 0 or bb > 15:
                        continue
                    score += count_map.get((rr << 8) | (gg << 4) | bb, 0)
        if score > best_score:
            best_score = score
            best_key = k

    center = np.array(
        [
            ((best_key >> 8) & 15) * 16 + 8,
            ((best_key >> 4) & 15) * 16 + 8,
            (best_key & 15) * 16 + 8,
        ],
        dtype=np.int16,
    )[None, :]
    in_cluster = np.abs(pts.astype(np.int16) - center).max(axis=1) <= radius
    if int(np.count_nonzero(in_cluster)) >= max(8, n // 10):
        return _median_rgb(pts[in_cluster])
    return _median_rgb(pts)


def _unlike_subset(pixels: np.ndarray, ref_rgb: RGB, frac: float = 0.25) -> np.ndarray:
    """Return the `frac` pixels most unlike `ref_rgb` (strips AA blending)."""
    pts = pixels.reshape(-1, 3)
    if pts.shape[0] == 0:
        return pts
    ref = np.asarray(ref_rgb, dtype=np.int16)[None, :]
    diff = np.abs(pts.astype(np.int16) - ref).max(axis=1)
    k = max(1, int(np.ceil(pts.shape[0] * frac)))
    if k < pts.shape[0]:
        idx = np.argpartition(diff, -k)[-k:]
        return pts[idx]
    return pts


def _unlike_rgb(pixels: np.ndarray, ref_rgb: RGB, frac: float = 0.25) -> RGB:
    sub = _unlike_subset(pixels, ref_rgb, frac=frac)
    return _dominant_rgb(sub)


def _max_channel_diff(a: RGB, b: RGB) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _luma(rgb: RGB) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _chroma_val(rgb: RGB) -> int:
    return max(rgb) - min(rgb)


def _dist_to_rgb_segment(p: RGB, a: RGB, b: RGB) -> float:
    """Euclidean distance from RGB point `p` to closed line segment `[a, b]`.

    Linear alpha anti-aliasing `alpha * a + (1 - alpha) * b` (alpha in [0, 1])
    always stays on segment `[a, b]` (distance ~ 0). A true 3rd outline color
    (e.g., white outline around maroon ink on gray art, or black outline around
    white ink on gray art) sits far outside `[a, b]`.
    """
    pv = np.asarray(p, dtype=np.float32)
    av = np.asarray(a, dtype=np.float32)
    bv = np.asarray(b, dtype=np.float32)
    ab = bv - av
    ab2 = float(np.dot(ab, ab))
    if ab2 < 1e-6:
        return float(np.linalg.norm(pv - av))
    t = float(np.dot(pv - av, ab)) / ab2
    t_clamped = max(0.0, min(1.0, t))
    proj = av + t_clamped * ab
    return float(np.linalg.norm(pv - proj))


def _is_achromatic(crop_rgb: np.ndarray, p99_thr: float = 10.0, max_thr: int = 24) -> bool:
    chroma = crop_rgb.max(axis=-1).astype(np.int16) - crop_rgb.min(axis=-1).astype(np.int16)
    if int(chroma.max()) > max_thr:
        return False
    return float(np.percentile(chroma, 99)) <= p99_thr


def _neutralize_if_achromatic(rgb: RGB, achromatic: bool) -> RGB:
    if not achromatic:
        return rgb
    y = max(0, min(255, int(round(_luma(rgb)))))
    return (y, y, y)


def _normalize_image_rgb(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        rgb = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
    elif image.ndim == 3 and image.shape[2] == 1:
        rgb = cv2.cvtColor(image[:, :, 0], cv2.COLOR_GRAY2RGB)
    elif image.ndim == 3 and image.shape[2] >= 3:
        rgb = image[:, :, :3]
    else:
        raise ValueError(f"Unsupported image shape for text color estimation: {image.shape}")
    if rgb.dtype != np.uint8:
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
    return rgb


def _normalize_mask_2d(mask: Optional[np.ndarray], img_h: int, img_w: int) -> Optional[np.ndarray]:
    if mask is None or not isinstance(mask, np.ndarray) or mask.size == 0:
        return None
    if mask.ndim == 3:
        mask = mask[:, :, 0]
    if mask.ndim != 2 or mask.shape[:2] != (img_h, img_w):
        return None
    return mask


def _otsu_threshold_masked(values_u8: np.ndarray, mask: np.ndarray) -> Tuple[int, float]:
    """Compute Otsu threshold restricted to `mask > 0`; returns `(thr, mean_gap)`."""
    vals = values_u8[mask > 0]
    if vals.size < 16:
        return 128, 0.0
    hist = np.bincount(vals, minlength=256).astype(np.float64)
    total = float(vals.size)
    prob = hist / total
    omega = np.cumsum(prob)
    mu = np.cumsum(prob * np.arange(256, dtype=np.float64))
    mu_t = mu[-1]
    denom = omega * (1.0 - omega)
    valid = denom > 1e-12
    sigma_b = np.zeros(256, dtype=np.float64)
    sigma_b[valid] = ((mu_t * omega[valid] - mu[valid]) ** 2) / denom[valid]
    best_t = int(np.argmax(sigma_b))
    thr = best_t + 1
    dark = vals[vals < thr]
    light = vals[vals >= thr]
    if dark.size == 0 or light.size == 0:
        return thr, 0.0
    return thr, float(light.mean() - dark.mean())


def _fill_holes_u8(bin_u8: np.ndarray) -> np.ndarray:
    """Fill interior holes of a 0/255 uint8 mask via border floodfill."""
    h, w = bin_u8.shape[:2]
    padded = np.zeros((h + 2, w + 2), dtype=np.uint8)
    padded[1:-1, 1:-1] = bin_u8
    inv = (padded == 0).astype(np.uint8) * 255
    ff_mask = np.zeros((h + 4, w + 4), dtype=np.uint8)
    cv2.floodFill(inv, ff_mask, (0, 0), 128)
    filled = bin_u8.copy()
    filled[inv[1:-1, 1:-1] == 255] = 255
    return filled


def _normalize_polygons(pts: Union[np.ndarray, Sequence[np.ndarray]]) -> list[np.ndarray]:
    """Accept `(N, 2)` polygon or `(K, N, 2)` / list of `(N, 2)` polygons."""
    if isinstance(pts, np.ndarray):
        if pts.ndim == 2 and pts.shape[1] == 2:
            return [pts.astype(np.float32)] if pts.shape[0] >= 3 else []
        if pts.ndim == 3 and pts.shape[2] == 2:
            return [p.astype(np.float32) for p in pts if p.shape[0] >= 3]
        flat = pts.astype(np.float32).reshape(-1, 2)
        return [flat] if flat.shape[0] >= 3 else []
    polys: list[np.ndarray] = []
    for item in pts:
        arr = np.asarray(item, dtype=np.float32)
        if arr.ndim == 2 and arr.shape[1] == 2 and arr.shape[0] >= 3:
            polys.append(arr)
        elif arr.ndim == 3 and arr.shape[2] == 2:
            for sub in arr:
                if sub.shape[0] >= 3:
                    polys.append(sub)
        elif arr.size >= 6 and arr.size % 2 == 0:
            polys.append(arr.reshape(-1, 2))
    return polys


def _estimate_work_em(
    block_u8: np.ndarray,
    font_size_hint: Optional[float],
    scale: float,
) -> float:
    if font_size_hint is not None and font_size_hint > 0.0:
        return float(np.clip(font_size_hint * scale, 10.0, 72.0))
    ys, xs = np.nonzero(block_u8 > 0)
    if xs.size < 16:
        return 24.0
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    return float(np.clip(min(bw, bh), 12.0, 64.0))


def _detect_outer_ring_outline(
    crop_rgb: np.ndarray,
    glyphs_u8: np.ndarray,
    ink_rgb: RGB,
    char_size: float,
    tolerance: int = 44,
    allow_ring1: bool = True,
) -> Optional[Tuple[RGB, float]]:
    """Walk concentric distance rings outside closed glyph body.

    Supports both standard outlines (seeded at ring 2 to skip 1px AA) and thin
    1.5-2px outlines (seeded at ring 1 with an anti-AA RGB segment-collinearity
    guard so linear AA blending between ink and paper can never false-trigger).
    """
    h, w = glyphs_u8.shape[:2]
    if int(np.count_nonzero(glyphs_u8)) < 12:
        return None

    far = max(4, min(22, int(np.ceil(0.38 * char_size))))
    close_r = max(2, min(14, int(round(0.24 * char_size))))

    pad = close_r + 2
    padded = cv2.copyMakeBorder(glyphs_u8, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * close_r + 1, 2 * close_r + 1))
    body_pad = cv2.morphologyEx(padded, cv2.MORPH_CLOSE, k_close)
    body_pad = _fill_holes_u8(body_pad)
    body = body_pad[pad : pad + h, pad : pad + w]

    inv_glyphs = np.where(glyphs_u8 > 0, np.uint8(0), np.uint8(255))
    dist = cv2.distanceTransform(inv_glyphs, cv2.DIST_L2, 5)
    ring_idx = np.ceil(dist).astype(np.int32)
    outside_body = body == 0

    max_ring = far + 2
    ring_pixels = {}
    for r in range(1, max_ring + 1):
        m = outside_body & (ring_idx == r)
        if np.any(m):
            ring_pixels[r] = crop_rgb[m]
        else:
            ring_pixels[r] = np.empty((0, 3), dtype=np.uint8)

    def _try_seed(
        seed_r: int, min_share: float, min_drop: float, min_diff: int
    ) -> Optional[Tuple[RGB, float]]:
        band_pts = ring_pixels.get(seed_r)
        if band_pts is None or band_pts.shape[0] < 14:
            return None
        outline_rgb = _dominant_rgb(band_pts) if band_pts.shape[0] >= 24 else _median_rgb(band_pts)
        if _max_channel_diff(outline_rgb, ink_rgb) < min_diff:
            return None

        ref = np.asarray(outline_rgb, dtype=np.int16)[None, :]

        def _share(pts: np.ndarray) -> float:
            if pts.shape[0] == 0:
                return 0.0
            near = np.abs(pts.astype(np.int16) - ref).max(axis=1) <= tolerance
            return float(near.mean())

        shares = {r: _share(ring_pixels[r]) for r in range(1, max_ring + 1)}
        if shares[seed_r] < min_share:
            return None

        best_end = None
        best_drop = -1.0
        max_scan = min(far, 3) if seed_r == 1 else far
        for r in range(seed_r, max_scan + 1):
            if ring_pixels[r + 2].shape[0] < 12:
                continue
            drop = shares[r] - shares[r + 2]
            if drop > best_drop:
                best_drop = drop
                best_end = r

        if best_end is None or best_drop < min_drop:
            return None
        held = float(np.mean([shares[r] for r in range(seed_r, best_end + 1)]))
        if held < min_share:
            return None

        # Anti-AA check for ring 1: reject if `outline_rgb` is merely a linear
        # blend between `ink_rgb` and the outer background past the drop.
        if seed_r == 1:
            outer_pts = ring_pixels[best_end + 2]
            outer_rgb = _median_rgb(outer_pts)
            if _dist_to_rgb_segment(outline_rgb, ink_rgb, outer_rgb) < 34.0:
                return None

        return outline_rgb, float(best_end)

    res = _try_seed(seed_r=2, min_share=0.72, min_drop=0.18, min_diff=42)
    if res is not None:
        return res
    if allow_ring1:
        res = _try_seed(seed_r=1, min_share=0.72, min_drop=0.28, min_diff=60)
        if res is not None:
            return res
    return None


def _is_bubble_interior_not_outline(
    band_mask: np.ndarray,
    whole_enclosed: np.ndarray,
    ow: float,
    char_size: float,
    local_bubble_u8: Optional[np.ndarray],
    crop_rgb: Optional[np.ndarray] = None,
    outline_rgb: Optional[RGB] = None,
) -> bool:
    """Reject a tight speech-bubble interior mistaken for a thick outline.

    Real outlines have width proportional to stroke/character size and hug the
    glyphs uniformly; a speech bubble interior spans far wider or belongs to a
    known bubble mask substantially larger than the lettering itself AND shares
    the same tone as the candidate outline band (so a real white outline inside
    a black bubble, or a real black outline inside a white bubble, is kept).
    """
    if ow > max(16.0, 0.42 * char_size):
        return True
    if local_bubble_u8 is not None:
        n_band = int(np.count_nonzero(band_mask))
        if n_band > 0:
            in_bub = int(np.count_nonzero(band_mask & (local_bubble_u8 > 0)))
            if in_bub >= 0.75 * n_band:
                inv_g = np.where(whole_enclosed > 0, np.uint8(0), np.uint8(255))
                dt_g = cv2.distanceTransform(inv_g, cv2.DIST_L2, 3)
                bub_dists = dt_g[local_bubble_u8 > 0]
                if bub_dists.size > 0 and float(np.percentile(bub_dists, 90)) > max(
                    12.0, 0.45 * char_size
                ):
                    if crop_rgb is not None and outline_rgb is not None:
                        far_dist = max(ow + 2.0, 0.35 * char_size)
                        far_bub = (local_bubble_u8 > 0) & (dt_g > far_dist)
                        if int(np.count_nonzero(far_bub)) >= 16:
                            far_rgb = _dominant_rgb(crop_rgb[far_bub])
                            if _max_channel_diff(far_rgb, outline_rgb) > 48:
                                return False
                    return True
    return False


def _detect_enclosed_outlined(
    crop_rgb: np.ndarray,
    gray: np.ndarray,
    block_u8: np.ndarray,
    thr: int,
    char_size: float,
    local_bubble_u8: Optional[np.ndarray] = None,
) -> Optional[Tuple[np.ndarray, RGB, RGB, float, str]]:
    """Detect lettering whose strokes are enclosed inside a solid opposite-tone band.

    Runs connected-components on the full padded crop (rejecting only components
    that reach the outer crop border, and requiring >= 50% overlap with
    `block_u8`). This prevents slightly tight detector masks from falsely
    discarding real glyph strokes as border-touching while still keeping
    exterior background art out.
    """
    h, w = gray.shape[:2]
    dark_bool = gray < thr
    inside = block_u8 > 0
    band_region = cv2.dilate(block_u8, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))) > 0

    min_len = max(3, int(round(0.08 * char_size)))
    k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    k_near3 = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    k_near2 = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))

    border_vals = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
    border_is_dark = float(np.mean(border_vals < thr)) >= 0.5
    order = [True, False] if border_is_dark else [False, True]

    crop_border = np.zeros((h, w), dtype=bool)
    crop_border[0, :] = True
    crop_border[-1, :] = True
    crop_border[:, 0] = True
    crop_border[:, -1] = True

    best_result: Optional[Tuple[int, float, Tuple[np.ndarray, RGB, RGB, float, str]]] = None

    for enclosed_is_dark in order:
        tone_full = dark_bool if enclosed_is_dark else ~dark_bool
        band_full = (~dark_bool) if enclosed_is_dark else dark_bool
        band_mask = band_full & band_region

        n_band_total = int(np.count_nonzero(band_mask))
        if n_band_total < 24:
            continue

        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(
            tone_full.astype(np.uint8) * 255, connectivity=8
        )
        if num_labels <= 1:
            continue

        leaving_labels = set(np.unique(labels[crop_border]).tolist())
        leaving_labels.discard(0)

        # Standard solid band (kills 1-2px screentone dots)
        band_u8 = band_mask.astype(np.uint8) * 255
        solid_band = cv2.morphologyEx(band_u8, cv2.MORPH_OPEN, k_open) > 0
        n_solid = int(np.count_nonzero(solid_band))

        # Thin-outline fallback band when the outline is 1.5-2.5px wide:
        # keep only large connected components of `band_u8` (drops tiny screentone dots)
        using_thin_band = False
        if n_solid < max(24, int(0.35 * n_band_total)):
            bn, blbl, bstats, _ = cv2.connectedComponentsWithStats(band_u8, connectivity=8)
            if bn > 1:
                min_b_area = max(20, int(0.04 * n_band_total))
                min_b_span = max(8, int(round(0.28 * char_size)))
                b_keep = np.zeros(bn, dtype=bool)
                for bi in range(1, bn):
                    ba = int(bstats[bi, cv2.CC_STAT_AREA])
                    bsp = max(
                        int(bstats[bi, cv2.CC_STAT_WIDTH]),
                        int(bstats[bi, cv2.CC_STAT_HEIGHT]),
                    )
                    if ba >= min_b_area and bsp >= min_b_span:
                        b_keep[bi] = True
                thin_solid = b_keep[blbl]
                if int(np.count_nonzero(thin_solid)) >= max(24, int(0.45 * n_band_total)):
                    solid_band = thin_solid
                    using_thin_band = True

        in_counts = np.bincount(labels[inside].ravel(), minlength=num_labels)

        keep_whole = np.zeros(num_labels, dtype=np.uint8)
        max_encl_cc_area = 0
        banded_candidates = []  # (length, area, label)
        near_k = k_near2 if using_thin_band else k_near3
        near_pad = 2 if using_thin_band else 3
        solid_req = 0.80 if using_thin_band else 0.70

        for lbl in range(1, num_labels):
            if lbl in leaving_labels:
                continue
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            if area < 4:
                continue
            if int(in_counts[lbl]) < 0.50 * area:
                continue
            bx = int(stats[lbl, cv2.CC_STAT_LEFT])
            by = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            comp_len = max(bw, bh)
            if comp_len < min_len:
                continue
            keep_whole[lbl] = 255
            if area > max_encl_cc_area:
                max_encl_cc_area = area

            x0, y0 = max(0, bx - near_pad), max(0, by - near_pad)
            x1, y1 = min(w, bx + bw + near_pad), min(h, by + bh + near_pad)
            sub_part = (labels[y0:y1, x0:x1] == lbl).astype(np.uint8) * 255
            sub_dil = cv2.dilate(sub_part, near_k)
            ring = (sub_dil > 0) & (sub_part == 0)
            n_ring = int(np.count_nonzero(ring))
            if n_ring > 0:
                held_solid = int(np.count_nonzero(solid_band[y0:y1, x0:x1] & ring))
                if held_solid >= solid_req * n_ring:
                    banded_candidates.append((comp_len, area, lbl))

        whole_enclosed = keep_whole[labels]
        encl_area = int(np.count_nonzero(whole_enclosed))
        if encl_area < 14:
            continue

        keep_glyph = np.zeros(num_labels, dtype=np.uint8)
        if banded_candidates:
            banded_candidates.sort(key=lambda t: t[0])
            tot_a = sum(t[1] for t in banded_candidates)
            seen = 0
            long_len = 0
            for clen, carea, _ in banded_candidates:
                seen += carea
                if 4 * seen >= 3 * tot_a:
                    long_len = clen
                    break
            for clen, _, lbl in banded_candidates:
                if 3 * clen >= long_len:
                    keep_glyph[lbl] = 255
        glyphs_u8 = keep_glyph[labels]
        if int(np.count_nonzero(glyphs_u8)) < 14:
            if using_thin_band:
                continue
            glyphs_u8 = whole_enclosed

        if int(np.count_nonzero(glyphs_u8)) < 14:
            continue

        band_in_block = band_full & inside
        if int(np.count_nonzero(band_in_block)) < 24:
            band_in_block = band_mask
        band_in_u8 = band_in_block.astype(np.uint8) * 255

        # Band-wrapping completeness guard:
        # In genuine outlined lettering, almost every band component (outline shell)
        # wraps at least one enclosed stroke (>= 82% of band CC area).
        bn_in, blbl_in, bstats_in, _ = cv2.connectedComponentsWithStats(band_in_u8, connectivity=8)
        if bn_in > 1:
            we_touch = cv2.dilate(whole_enclosed, np.ones((5, 5), dtype=np.uint8)) > 0
            touch_ids = set(np.unique(blbl_in[we_touch]).tolist())
            touch_ids.discard(0)
            tot_band_cc = 0
            wrap_band_cc = 0
            for bi in range(1, bn_in):
                ba = int(bstats_in[bi, cv2.CC_STAT_AREA])
                if ba < 6:
                    continue
                tot_band_cc += ba
                if bi in touch_ids:
                    wrap_band_cc += ba
            if tot_band_cc > 0:
                wrap_ratio = float(wrap_band_cc) / float(tot_band_cc)
                if wrap_ratio < 0.75:
                    continue
                if wrap_ratio < 0.90 and touch_ids:
                    # Exclude detached non-wrapping art specks (e.g. a nearby highlight
                    # caught in page_mask) from distorting span/near metrics when the
                    # text outline itself wraps cleanly.
                    wrapped_mask = np.isin(blbl_in, list(touch_ids))
                    if int(np.count_nonzero(wrapped_mask)) >= 24:
                        band_in_block = wrapped_mask
                        band_in_u8 = band_in_block.astype(np.uint8) * 255

        stroke_pixels = crop_rgb[glyphs_u8 > 0]
        raw_stroke_med = _median_rgb(stroke_pixels)
        outer_found = _detect_outer_ring_outline(
            crop_rgb, glyphs_u8, raw_stroke_med, char_size, allow_ring1=True
        )

        inv_whole = np.where(whole_enclosed > 0, np.uint8(0), np.uint8(255))
        dist_from_enclosed = cv2.distanceTransform(inv_whole, cv2.DIST_L2, 5)
        band_dists = dist_from_enclosed[band_in_block]

        if outer_found is not None:
            outline_rgb, ow = outer_found
            max_d = ow + 1.5
        else:
            ow = 2.0
            max_d = 3.5
            border_band_ratio = float(
                np.mean(
                    np.concatenate(
                        [band_full[0, :], band_full[-1, :], band_full[:, 0], band_full[:, -1]]
                    )
                )
            )
            if border_band_ratio > (0.55 if using_thin_band else 0.65):
                continue

        near_mask = band_dists <= max_d
        near_share = float(np.mean(near_mask))
        min_near_share = 0.70 if using_thin_band else 0.60
        if near_share < min_near_share:
            continue

        by_b, bx_b = np.nonzero(band_in_block)
        by_g, bx_g = np.nonzero(whole_enclosed > 0)
        band_span = max(int(bx_b.max() - bx_b.min() + 1), int(by_b.max() - by_b.min() + 1))
        glyph_span = max(int(bx_g.max() - bx_g.min() + 1), int(by_g.max() - by_g.min() + 1))
        span_ratio = float(glyph_span) / float(max(1, band_span))
        if span_ratio < 0.50:
            continue

        cand_out_rgb = outline_rgb if outer_found is not None else _median_rgb(crop_rgb[band_in_block])
        if _is_bubble_interior_not_outline(
            band_in_block,
            whole_enclosed,
            ow,
            char_size,
            local_bubble_u8,
            crop_rgb=crop_rgb,
            outline_rgb=cand_out_rgb,
        ):
            continue

        # Sparse-fragment / asymmetric drop-shadow guard:
        # In genuine outlined lettering, the banded interior strokes cover a
        # substantial share of the outline area, and dilating the enclosed core
        # by `ow` closely reconstructs `whole_enclosed | band_in_block`. Bold
        # drop-shadow lettering (thick main stroke + thin opposite-tone gap +
        # thin offset shadow border) traps only tiny non-convex slits/pinholes
        # whose dilation poorly matches the surrounding ink.
        band_area = max(1, int(np.count_nonzero(band_in_block)))
        glyphs_area = int(np.count_nonzero(glyphs_u8))
        if glyphs_area < 0.15 * band_area or encl_area < 0.20 * band_area:
            r_dil = max(1, int(round(ow)))
            act_u = (whole_enclosed > 0) | band_in_block
            best_iou = 0.0
            for r_try in (r_dil, r_dil + 1):
                k_dil = cv2.getStructuringElement(
                    cv2.MORPH_ELLIPSE, (2 * r_try + 1, 2 * r_try + 1)
                )
                pred_u = cv2.dilate(whole_enclosed, k_dil) > 0
                iou_try = float(np.count_nonzero(pred_u & act_u)) / float(
                    max(1, np.count_nonzero(pred_u | act_u))
                )
                if iou_try > best_iou:
                    best_iou = iou_try
            if best_iou < 0.75:
                continue

        # Anti-counter guard (rejects plain text made almost entirely of closed loops,
        # e.g. "O8B0QPD", "OO8800", "80880", "目日田口回国の", at both large & small fonts).
        solidities = []
        internal_holes = 0
        cnts, hier = cv2.findContours(glyphs_u8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if cnts and hier is not None:
            for ci, hinfo in enumerate(hier[0]):
                area_c = cv2.contourArea(cnts[ci])
                if hinfo[3] == -1:
                    if area_c >= 6.0:
                        hull_a = cv2.contourArea(cv2.convexHull(cnts[ci]))
                        if hull_a > 0.0:
                            solidities.append(area_c / hull_a)
                elif area_c >= 4.0:
                    internal_holes += 1

        # Speech-bubble / narration-box interior guard:
        # When the padded crop encloses a small speech bubble or box, its entire
        # background paper can form a single non-border-touching component in
        # `whole_enclosed` that dominates the block area and traps the actual
        # text strokes as internal holes, fooling enclosed-outline detection
        # into inverting fg/bg colors (even if `glyphs_u8` kept only counters).
        is_enclosed_bubble_bg = False
        largest_encl_share = float(max_encl_cc_area) / float(max(1, encl_area))
        if largest_encl_share >= 0.80:
            filled_encl = _fill_holes_u8(whole_enclosed)
            encl_holes = (filled_encl > 0) & (whole_enclosed == 0)
            if int(np.count_nonzero(encl_holes)) >= 12:
                inside_area = max(1, int(np.count_nonzero(inside)))
                encl_in_blk_ratio = float(np.count_nonzero((whole_enclosed > 0) & inside)) / float(inside_area)
                encl_to_band_ratio = float(encl_area) / float(band_area)
                is_enclosed_bubble_bg = encl_in_blk_ratio >= 0.62 and encl_to_band_ratio >= 2.5
                if not is_enclosed_bubble_bg and span_ratio > 1.05 and encl_to_band_ratio >= 2.5:
                    if float(np.count_nonzero(band_in_block & encl_holes)) / float(band_area) >= 0.30:
                        is_enclosed_bubble_bg = True
        # Also reject enclosed bubble interior when a stroke splits a narrow speech
        # bubble into 2+ white fragments (where largest_encl_share < 0.80 or a
        # glyph touches the bubble wall so encl_holes < 12).
        if not is_enclosed_bubble_bg and local_bubble_u8 is not None:
            bub_bool = local_bubble_u8 > 0
            we_bool = whole_enclosed > 0
            we_in_bub = int(np.count_nonzero(we_bool & bub_bool))
            bub_in_blk = bub_bool & inside
            n_bub_in_blk = int(np.count_nonzero(bub_in_blk))
            if we_in_bub >= 0.70 * encl_area and n_bub_in_blk >= 24:
                _, blbl_b, bstats_b, _ = cv2.connectedComponentsWithStats(
                    local_bubble_u8, connectivity=8
                )
                hit_b = set(np.unique(blbl_b[we_bool & bub_bool]).tolist())
                hit_b.discard(0)
                touched_bub_area = sum(int(bstats_b[bi, cv2.CC_STAT_AREA]) for bi in hit_b)
                if (
                    touched_bub_area > 0
                    and we_in_bub >= 0.50 * touched_bub_area
                    and int(np.count_nonzero(we_bool & bub_in_blk)) >= 0.60 * n_bub_in_blk
                ):
                    is_enclosed_bubble_bg = True
        if is_enclosed_bubble_bg:
            continue

        if solidities and internal_holes <= max(2, len(solidities) // 4):
            med_sol = float(np.median(solidities))
            if med_sol >= 0.80:
                # A hollow counter inside a plain letter is the background paper
                # showing through the hole. Sample the immediate background paper
                # right outside the candidate lettering (preferring the bubble's
                # own interior when present) rather than the distant crop border,
                # which falls outside narrow speech bubbles onto dark page art.
                # If the enclosed ink color still differs substantially from that
                # immediate paper (e.g., black ellipsis dots "……" with white
                # outline over mid-gray art), it cannot be hollow counters.
                cand_body = (whole_enclosed > 0) | band_in_block
                near_outer_bg = (
                    cv2.dilate(
                        cand_body.astype(np.uint8) * 255,
                        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)),
                    )
                    > 0
                ) & (~cand_body)
                if local_bubble_u8 is not None:
                    bub_near_bg = near_outer_bg & (local_bubble_u8 > 0)
                    if int(np.count_nonzero(bub_near_bg)) >= 24:
                        outer_bg_pts = crop_rgb[bub_near_bg]
                    elif int(np.count_nonzero(near_outer_bg)) >= 24:
                        outer_bg_pts = crop_rgb[near_outer_bg]
                    else:
                        outer_bg_pts = np.concatenate(
                            [crop_rgb[0, :], crop_rgb[-1, :], crop_rgb[:, 0], crop_rgb[:, -1]],
                            axis=0,
                        )
                elif int(np.count_nonzero(near_outer_bg)) >= 24:
                    outer_bg_pts = crop_rgb[near_outer_bg]
                else:
                    outer_bg_pts = np.concatenate(
                        [crop_rgb[0, :], crop_rgb[-1, :], crop_rgb[:, 0], crop_rgb[:, -1]],
                        axis=0,
                    )
                outer_bg_rgb = _dominant_rgb(outer_bg_pts)
                encl_matches_outer_bg = _max_channel_diff(raw_stroke_med, outer_bg_rgb) <= 55
                if encl_matches_outer_bg:
                    dt_in_encl = cv2.distanceTransform(glyphs_u8, cv2.DIST_L2, 5)
                    dt_in_band = cv2.distanceTransform(band_in_u8, cv2.DIST_L2, 5)
                    encl_r90 = float(np.percentile(dt_in_encl[glyphs_u8 > 0], 90))
                    band_r90 = float(np.percentile(dt_in_band[band_in_block], 90))
                    area_ratio = float(encl_area) / float(max(1, int(np.count_nonzero(band_in_block))))
                    small_hollow_blobs = internal_holes == 0 and area_ratio < 0.55
                    fat_hollow_blobs = encl_r90 > 1.35 * max(band_r90, 1.0)
                    if small_hollow_blobs or fat_hollow_blobs:
                        r_dil = max(1, int(round(ow)))
                        k_dil = cv2.getStructuringElement(
                            cv2.MORPH_ELLIPSE, (2 * r_dil + 1, 2 * r_dil + 1)
                        )
                        pred_u = cv2.dilate(whole_enclosed, k_dil) > 0
                        act_u = (whole_enclosed > 0) | band_in_block
                        iou_dil = float(np.count_nonzero(pred_u & act_u)) / float(
                            max(1, np.count_nonzero(pred_u | act_u))
                        )
                        if iou_dil < 0.94:
                            continue

        if outer_found is None:
            near_band_pixels = crop_rgb[band_in_block][near_mask]
            outline_rgb = _unlike_rgb(near_band_pixels, raw_stroke_med)
            ow = float(2.0 * np.median(band_dists[near_mask]))

        fg_rgb = _unlike_rgb(stroke_pixels, outline_rgb)
        if _max_channel_diff(fg_rgb, outline_rgb) < 35:
            continue

        dbg = (
            f"encl_dark={int(enclosed_is_dark)} thin={int(using_thin_band)} "
            f"near={near_share:.2f} span={span_ratio:.2f} ow={ow:.1f} outer={outer_found is not None}"
        )
        cand = (glyphs_u8, fg_rgb, outline_rgb, ow, dbg)
        if outer_found is not None:
            return cand
        outer_ring_m = (cv2.dilate(block_u8, np.ones((11, 11), np.uint8)) > 0) & (~inside)
        if int(np.count_nonzero(outer_ring_m)) >= 16:
            outer_med = _dominant_rgb(crop_rgb[outer_ring_m])
            if _max_channel_diff(outline_rgb, outer_med) < 42:
                continue
        score = (0, near_share)
        if best_result is None or score > (best_result[0], best_result[1]):
            best_result = (score[0], score[1], cand)

    return best_result[2] if best_result is not None else None


def _detect_core_outline_reversal(
    crop_rgb: np.ndarray,
    ink_u8: np.ndarray,
    paper_rgb: RGB,
    achromatic: bool,
) -> Optional[Tuple[RGB, RGB, float, str]]:
    """Recover thin colored/dark strokes merged into a bright outline by 2-class Otsu."""
    n_ink = int(np.count_nonzero(ink_u8))
    if n_ink < 32:
        return None

    dt = cv2.distanceTransform(ink_u8, cv2.DIST_L2, 5)
    dt_vals = dt[ink_u8 > 0]
    max_r = float(dt_vals.max())
    if max_r < 2.3:
        return None

    shell_mask = (dt >= 1.2) & (dt <= min(2.4, 0.55 * max_r))
    core_thr = max(2.2, float(np.percentile(dt_vals, 72)))
    core_mask = dt >= core_thr

    if int(np.count_nonzero(shell_mask)) < 20 or int(np.count_nonzero(core_mask)) < 12:
        return None

    shell_pts = crop_rgb[shell_mask]
    core_pts = crop_rgb[core_mask]

    shell_rgb = _dominant_rgb(shell_pts)
    shell_ref = np.asarray(shell_rgb, dtype=np.int16)[None, :]
    shell_uniform = float(np.mean(np.abs(shell_pts.astype(np.int16) - shell_ref).max(axis=1) <= 36))
    if shell_uniform < 0.55:
        return None

    core_diffs = np.abs(core_pts.astype(np.int16) - shell_ref).max(axis=1)
    distinct_core = core_pts[core_diffs >= 42]
    distinct_share = float(distinct_core.shape[0]) / float(core_pts.shape[0])
    if distinct_core.shape[0] < 10 or distinct_share < 0.25:
        return None

    core_rgb = _unlike_rgb(distinct_core, shell_rgb, frac=0.45)
    core_shell_diff = _max_channel_diff(core_rgb, shell_rgb)
    if core_shell_diff < 50:
        return None

    shell_paper_diff = _max_channel_diff(shell_rgb, paper_rgb)
    core_chroma = _chroma_val(core_rgb)
    shell_chroma = _chroma_val(shell_rgb)

    if achromatic:
        return None
    is_chroma_core_in_neutral_shell = (core_chroma >= shell_chroma + 35) and (core_chroma >= 45)
    is_dark_core_in_bright_shell = (
        (_luma(shell_rgb) >= 210.0)
        and (_luma(core_rgb) <= 135.0)
        and (_luma(core_rgb) <= _luma(shell_rgb) - 70.0)
        and (shell_paper_diff >= 60)
    )

    if not (is_chroma_core_in_neutral_shell or is_dark_core_in_bright_shell):
        return None

    all_diffs = np.abs(crop_rgb.astype(np.int16) - shell_ref).max(axis=-1)
    distinct_in_ink = (ink_u8 > 0) & (all_diffs >= 42)
    distinct_core_only = distinct_in_ink & (dt >= 1.5)
    n_distinct_core = int(np.count_nonzero(distinct_core_only))
    if n_distinct_core < 10:
        return None
    shell_in_ink = (ink_u8 > 0) & (all_diffs <= 36)
    # Require the colored/dark core and neutral shell to coexist inside the same
    # connected component(s) so a separate solid symbol (e.g. a filled heart next
    # to black text) cannot masquerade as an outlined core.
    n_cc, cc_lbl = cv2.connectedComponents(ink_u8, connectivity=8)
    if n_cc > 2:
        shell_cc_cnt = np.bincount(cc_lbl[shell_in_ink].ravel(), minlength=n_cc)
        dist_cc_cnt = np.bincount(cc_lbl[distinct_core_only].ravel(), minlength=n_cc)
        shared_cc = (shell_cc_cnt >= 12) & (dist_cc_cnt >= 6)
        shared_cc[0] = False
        if not np.any(shared_cc):
            return None
        shared_mask = shared_cc[cc_lbl]
        shared_distinct = int(np.count_nonzero(distinct_core_only & shared_mask))
        if shared_distinct < max(10, int(0.5 * n_distinct_core)):
            return None
        distinct_core_only = distinct_core_only & shared_mask
        shell_in_ink = shell_in_ink & shared_mask
    mean_dt_distinct = float(dt[distinct_core_only].mean())
    mean_dt_shell = float(dt[shell_in_ink].mean()) if np.any(shell_in_ink) else 0.0
    if mean_dt_distinct <= mean_dt_shell + 0.35:
        return None

    return (
        core_rgb,
        shell_rgb,
        float(max(1.5, core_thr)),
        f"core_share={distinct_share:.2f} dt_d={mean_dt_distinct:.2f}>{mean_dt_shell:.2f} ch={core_chroma}/{shell_chroma}",
    )


def _prefer_text_stroke_cc_fg(
    crop_rgb: np.ndarray,
    ink_u8: np.ndarray,
    dt_ink: np.ndarray,
    paper_rgb: RGB,
    fg_rgb: RGB,
) -> Optional[Tuple[RGB, np.ndarray]]:
    """Recover thin text color when a solid symbol (e.g. a filled heart) dominates dt_ink >= 1.8."""
    n_ink = int(np.count_nonzero(ink_u8))
    if n_ink < 64:
        return None
    n_cc, labels, stats, _ = cv2.connectedComponentsWithStats(ink_u8, connectivity=8)
    if n_cc <= 3:
        return None

    min_cc_area = max(24, int(0.05 * n_ink))
    fg_ccs = []  # (area, dt_vals, lbl)
    alt_ccs = []  # (area, cc_rgb, dt_vals, lbl)
    for lbl in range(1, n_cc):
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if area < min_cc_area:
            continue
        mask = labels == lbl
        cc_pts = crop_rgb[mask]
        cc_rgb = _unlike_rgb(cc_pts, paper_rgb, frac=0.45)
        dt_vals = dt_ink[mask]
        diff = _max_channel_diff(cc_rgb, fg_rgb)
        if diff <= 45:
            fg_ccs.append((area, dt_vals, lbl))
        elif diff >= 60:
            alt_ccs.append((area, cc_rgb, dt_vals, lbl))

    if not fg_ccs or len(alt_ccs) < 2 or len(alt_ccs) <= len(fg_ccs):
        return None

    alt_mask = np.isin(labels, [c[3] for c in alt_ccs])
    alt_core_pts = _unlike_subset(crop_rgb[alt_mask], paper_rgb, frac=0.38)
    alt_fg_rgb = _dominant_rgb(alt_core_pts)
    if _max_channel_diff(alt_fg_rgb, fg_rgb) < 60:
        return None

    agree_alt = [c for c in alt_ccs if _max_channel_diff(c[1], alt_fg_rgb) <= 45]
    if len(agree_alt) < 2 or len(agree_alt) <= len(fg_ccs):
        return None

    fg_area = sum(c[0] for c in fg_ccs)
    alt_area = sum(c[0] for c in agree_alt)
    if alt_area < 0.55 * fg_area:
        return None

    fg_dt = np.concatenate([c[1] for c in fg_ccs])
    alt_dt = np.concatenate([c[2] for c in agree_alt])
    if float(np.percentile(fg_dt, 75)) < 1.6 * float(np.percentile(alt_dt, 75)):
        return None

    agree_mask = np.isin(labels, [c[3] for c in agree_alt])
    chosen_pts = _unlike_subset(crop_rgb[agree_mask], paper_rgb, frac=0.38)
    return _dominant_rgb(chosen_pts), chosen_pts


def _recover_ink_after_peeling_escaped_bg(
    crop: np.ndarray,
    gray: np.ndarray,
    block_u8: np.ndarray,
    poly_u8: np.ndarray,
    around_mask: np.ndarray,
    escaped_mask: np.ndarray,
    n_ink: int,
    n_int: int,
    light_ink: bool,
    char_size: float,
    local_bubble_u8: Optional[np.ndarray],
    achromatic: bool,
    scale: float,
) -> Optional[
    Tuple[
        Optional[TextColorEstimate],
        Optional[Tuple[np.ndarray, int, np.ndarray, np.ndarray, RGB, RGB, float]],
    ]
]:
    """Recover mid-tone/colored text hidden by a tri-modal border-escaping background slab.

    When >88% of Stage-2 candidate ink escapes the padded crop border (e.g. a pure
    black panel gutter invading a corner next to coral-red text on white outline),
    2-class grayscale Otsu splits the gutter from everything else and merges the
    actual text into the opposite class. Peeling the verified exterior slab and
    re-running Otsu on the remaining interior recovers the true lettering while
    strictly rejecting cropped-at-edge glyphs and random background textures.
    """
    ch, cw = gray.shape[:2]
    cb = np.zeros((ch, cw), dtype=bool)
    cb[0, :] = cb[-1, :] = cb[:, 0] = cb[:, -1] = True

    # Guard 1: confirm `escaped_mask` genuinely extends into the exterior crop margin
    # (an invading gutter/art slab), not a glyph merely flush with the page edge.
    n_esc_outside = int(np.count_nonzero(escaped_mask & (block_u8 == 0)))
    n_esc_cb = int(np.count_nonzero(escaped_mask & cb))
    if n_esc_outside < max(64, int(0.20 * n_ink)):
        return None
    if n_esc_cb < max(8, int(0.05 * (2 * cw + 2 * ch))):
        return None

    # Guard 2: substantial block area must remain after peeling the exterior slab.
    n_blk = int(np.count_nonzero(block_u8))
    rem_block = np.where((block_u8 > 0) & (~escaped_mask), np.uint8(255), np.uint8(0))
    n_rem = int(np.count_nonzero(rem_block))
    if n_rem < max(64, int(0.35 * n_blk)):
        return None

    # Guard 3: require strong bimodal luminance separation on the remaining pixels.
    thr2, gap2 = _otsu_threshold_masked(gray, rem_block)
    if gap2 < 30.0:
        return None

    # Path A: retry enclosed-outline detection on the peeled block.
    outlined = _detect_enclosed_outlined(
        crop, gray, rem_block, thr2, char_size, local_bubble_u8
    )
    if outlined is not None:
        _glyphs, fg_rgb, out_rgb, ow, dbg = outlined
        fg_rgb = _neutralize_if_achromatic(fg_rgb, achromatic)
        out_rgb = _neutralize_if_achromatic(out_rgb, achromatic)
        return (
            TextColorEstimate(
                fg=fg_rgb,
                bg=out_rgb,
                has_outline=True,
                confidence="high",
                method="outlined_enclosed",
                outline_width=ow / max(scale, 1e-6),
                debug=f"peeled_bg {dbg}",
            ),
            None,
        )

    # Path B: inspect border-stripped interior strokes on both polarities of `thr2`.
    around_rem = around_mask & (~escaped_mask)
    if int(np.count_nonzero(around_rem)) >= 16:
        pref_light = float(np.mean(gray[around_rem] < thr2)) > 0.5
        around_paper2 = _dominant_rgb(crop[around_rem])
    else:
        around_rem = around_mask
        pref_light = light_ink
        around_paper2 = _dominant_rgb(crop[rem_block > 0])

    poly_eroded = cv2.erode(poly_u8, np.ones((5, 5), dtype=np.uint8))
    poly_rim = (poly_u8 > 0) & (poly_eroded == 0)
    has_poly_rim = int(np.count_nonzero(poly_rim)) >= 16

    candidates: dict[bool, Tuple[np.ndarray, int, RGB, float]] = {}
    for cand_light in (False, True):
        full2 = ((gray >= thr2) if cand_light else (gray < thr2)).astype(np.uint8) * 255
        n2, lbl2, _, _ = cv2.connectedComponentsWithStats(full2, connectivity=8)
        if n2 <= 1:
            continue
        lv2 = set(np.unique(lbl2[cb]).tolist())
        lv2.discard(0)
        keep2 = np.ones(n2, dtype=bool)
        keep2[0] = False
        for lv in lv2:
            keep2[lv] = False
        int2_bool = keep2[lbl2] & (rem_block > 0)
        n_int2 = int(np.count_nonzero(int2_bool))
        if n_int2 < max(48, int(0.03 * n_rem)):
            continue
        if n_int2 < 3 * max(1, n_int):
            continue
        ratio2 = float(n_int2) / float(n_rem)
        if ratio2 < 0.02 or ratio2 > 0.65:
            continue
        in_poly2 = float(np.count_nonzero(int2_bool & (poly_u8 > 0))) / float(n_int2)
        if in_poly2 < 0.60:
            continue
        if (
            has_poly_rim
            and float(np.mean(int2_bool[poly_rim])) >= 0.70
            and int(np.count_nonzero((~int2_bool) & (poly_eroded > 0))) >= 24
        ):
            continue

        # Guard 4: candidate strokes must have uniform color & strong contrast vs local paper.
        cand_ink_u8 = int2_bool.astype(np.uint8) * 255
        cand_dil = cv2.dilate(cand_ink_u8, np.ones((5, 5), dtype=np.uint8))
        clean_paper2 = (rem_block > 0) & (cand_dil == 0)
        if int(np.count_nonzero(clean_paper2)) >= 16:
            paper2_pts = crop[clean_paper2]
            paper2_rgb = _dominant_rgb(paper2_pts)
            p2_ref = np.asarray(paper2_rgb, dtype=np.int16)[None, :]
            paper2_uniform = float(
                np.mean(np.abs(paper2_pts.astype(np.int16) - p2_ref).max(axis=1) <= 32)
            )
        else:
            paper2_rgb = around_paper2
            paper2_uniform = 0.0

        dt2 = cv2.distanceTransform(cand_ink_u8, cv2.DIST_L2, 3)
        thick2 = dt2 >= 1.8
        if int(np.count_nonzero(thick2)) >= max(16, n_int2 // 6):
            core2_pts = crop[thick2]
        else:
            core2_pts = _unlike_subset(crop[cand_ink_u8 > 0], paper2_rgb, frac=0.38)
        fg2_rgb = _dominant_rgb(core2_pts)
        fg2_ref = np.asarray(fg2_rgb, dtype=np.int16)[None, :]
        fg2_uniform = float(
            np.mean(np.abs(core2_pts.reshape(-1, 3).astype(np.int16) - fg2_ref).max(axis=1) <= 34)
        )
        if fg2_uniform < 0.60 or _max_channel_diff(fg2_rgb, paper2_rgb) < 45:
            continue

        candidates[cand_light] = (cand_ink_u8, n_int2, paper2_rgb, paper2_uniform)

    if not candidates:
        return None

    if pref_light in candidates and (not pref_light) in candidates:
        n_pref = candidates[pref_light][1]
        n_opp = candidates[not pref_light][1]
        chosen_light = (not pref_light) if n_opp >= 2.5 * max(1, n_pref) else pref_light
    elif pref_light in candidates:
        chosen_light = pref_light
    else:
        chosen_light = not pref_light

    ink2_u8, n_int2, paper2_rgb, paper2_uniform = candidates[chosen_light]

    return (
        None,
        (ink2_u8, n_int2, rem_block, around_rem, paper2_rgb, around_paper2, paper2_uniform),
    )


def estimate_text_color(
    image_rgb: np.ndarray,
    pts: Union[np.ndarray, Sequence[np.ndarray]],
    page_mask: Optional[np.ndarray] = None,
    font_size: Optional[float] = None,
    bubble_mask: Optional[np.ndarray] = None,
) -> TextColorEstimate:
    """Estimate `(fg, bg, has_outline, confidence)` directly from full-res RGB pixels.

    Args:
        image_rgb: Full-page HxWx3 uint8 RGB image (grayscale/RGBA are normalized).
        pts: Polygon points `(N, 2)` or sequence/`(K, N, 2)` of polygons.
        page_mask: Optional full-page HxW uint8 text mask (e.g. `ctx.mask_raw`).
        font_size: Optional detector font-size estimate in full-page pixels.
        bubble_mask: Optional full-page HxW uint8 speech-bubble mask.
    """
    image_rgb = _normalize_image_rgb(image_rgb)
    img_h, img_w = image_rgb.shape[:2]
    page_mask = _normalize_mask_2d(page_mask, img_h, img_w)
    bubble_mask = _normalize_mask_2d(bubble_mask, img_h, img_w)

    polys = _normalize_polygons(pts)
    if not polys:
        return TextColorEstimate((0, 0, 0), (255, 255, 255), False, "low", "empty_pts")

    all_pts = np.concatenate(polys, axis=0)
    x1 = max(0, int(np.floor(all_pts[:, 0].min())))
    y1 = max(0, int(np.floor(all_pts[:, 1].min())))
    x2 = min(img_w, int(np.ceil(all_pts[:, 0].max())))
    y2 = min(img_h, int(np.ceil(all_pts[:, 1].max())))
    bw, bh = x2 - x1, y2 - y1
    if bw < 6 or bh < 6:
        return TextColorEstimate((0, 0, 0), (255, 255, 255), False, "low", "tiny_box")

    short_side = min(bw, bh)
    ref_em = float(font_size) if (font_size is not None and font_size > 0.0) else float(short_side)
    pad_px = max(10, min(48, int(round(max(0.18 * short_side, 0.55 * min(ref_em, 80.0))))))
    rx1 = max(0, x1 - pad_px)
    ry1 = max(0, y1 - pad_px)
    rx2 = min(img_w, x2 + pad_px)
    ry2 = min(img_h, y2 + pad_px)

    crop_orig = image_rgb[ry1:ry2, rx1:rx2]
    orig_ch, orig_cw = crop_orig.shape[:2]

    max_dim = max(orig_ch, orig_cw)
    scale = 1.0
    if max_dim > 600:
        base_scale = 600.0 / float(max_dim)
        if font_size is not None and font_size > 0.0:
            min_em_scale = min(1.0, 26.0 / float(font_size))
            scale = min(1.0, max(base_scale, min(min_em_scale, 720.0 / float(max_dim))))
        else:
            scale = base_scale

    if scale < 0.999:
        cw = max(16, int(round(orig_cw * scale)))
        ch = max(16, int(round(orig_ch * scale)))
        crop = cv2.resize(crop_orig, (cw, ch), interpolation=cv2.INTER_AREA)
    else:
        scale = 1.0
        cw, ch = orig_cw, orig_ch
        crop = crop_orig

    poly_u8 = np.zeros((ch, cw), dtype=np.uint8)
    for poly in polys:
        p_local = np.empty_like(poly, dtype=np.float32)
        p_local[:, 0] = (poly[:, 0] - rx1) * scale
        p_local[:, 1] = (poly[:, 1] - ry1) * scale
        cv2.fillPoly(poly_u8, [np.round(p_local).astype(np.int32)], 255)

    local_bubble_u8: Optional[np.ndarray] = None
    if bubble_mask is not None:
        bm_crop = bubble_mask[ry1:ry2, rx1:rx2]
        if scale < 0.999:
            bm_crop = cv2.resize(bm_crop, (cw, ch), interpolation=cv2.INTER_NEAREST)
        local_bubble_u8 = (bm_crop > 0).astype(np.uint8) * 255

    has_mask = False
    block_u8 = np.zeros((ch, cw), dtype=np.uint8)
    work_short = max(1.0, short_side * scale)
    work_em_est = float(np.clip(ref_em * scale, 10.0, 64.0))

    if page_mask is not None:
        raw_m = page_mask[ry1:ry2, rx1:rx2]
        if scale < 0.999:
            raw_m = (cv2.resize(raw_m, (cw, ch), interpolation=cv2.INTER_AREA) >= 48).astype(
                np.uint8
            ) * 255
        else:
            raw_m = (raw_m > 0).astype(np.uint8) * 255

        m_pad = max(2, min(14, int(round(0.08 * work_short))))
        k_mpad = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * m_pad + 1, 2 * m_pad + 1))
        poly_pad = cv2.dilate(poly_u8, k_mpad)
        clipped = cv2.bitwise_and(raw_m, poly_pad)
        if int(np.count_nonzero(clipped)) >= 24:
            r_blk = max(2, min(12, int(round(0.14 * work_em_est))))
            k_blk = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * r_blk + 1, 2 * r_blk + 1))
            bp = cv2.copyMakeBorder(
                clipped,
                r_blk * 2,
                r_blk * 2,
                r_blk * 2,
                r_blk * 2,
                cv2.BORDER_CONSTANT,
                value=0,
            )
            bp = cv2.morphologyEx(bp, cv2.MORPH_CLOSE, k_blk)
            bp = _fill_holes_u8(bp)
            block_u8 = bp[r_blk * 2 : r_blk * 2 + ch, r_blk * 2 : r_blk * 2 + cw]
            has_mask = True

    if not has_mask:
        inner_pad = (
            max(1, min(int(pad_px * scale) - 3, int(round(0.08 * work_short))))
            if pad_px * scale >= 5
            else 0
        )
        if inner_pad > 0:
            k_in = cv2.getStructuringElement(
                cv2.MORPH_ELLIPSE, (2 * inner_pad + 1, 2 * inner_pad + 1)
            )
            block_u8 = cv2.dilate(poly_u8, k_in)
        else:
            block_u8 = poly_u8.copy()
        if ch > 4 and cw > 4:
            block_u8[:2, :] = 0
            block_u8[-2:, :] = 0
            block_u8[:, :2] = 0
            block_u8[:, -2:] = 0

    if int(np.count_nonzero(block_u8)) < 16:
        return TextColorEstimate((0, 0, 0), (255, 255, 255), False, "low", "empty_block")

    achromatic = _is_achromatic(crop)
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    char_size = _estimate_work_em(block_u8, font_size, scale)

    thr, luma_gap = _otsu_threshold_masked(gray, block_u8)

    # --- Stage 1: Enclosed outlined lettering ---
    if luma_gap >= 22.0:
        outlined = _detect_enclosed_outlined(crop, gray, block_u8, thr, char_size, local_bubble_u8)
        if outlined is not None:
            _glyphs, fg_rgb, out_rgb, ow, dbg = outlined
            fg_rgb = _neutralize_if_achromatic(fg_rgb, achromatic)
            out_rgb = _neutralize_if_achromatic(out_rgb, achromatic)
            return TextColorEstimate(
                fg=fg_rgb,
                bg=out_rgb,
                has_outline=True,
                confidence="high",
                method="outlined_enclosed",
                outline_width=ow / max(scale, 1e-6),
                debug=dbg,
            )

    # --- Stage 2: Plain lettering (or outline merged with background / with fill) ---
    # Align with koharu_layout_highres._determine_light_ink: when the text sits
    # inside a known speech bubble, keep paper sampling inside that bubble's own
    # eroded interior so narrow white bubbles surrounded by dark art/hair cannot
    # spill `around_mask` outside the bubble outline and invert fg/bg colors.
    inner_bubble_bool: Optional[np.ndarray] = None
    if local_bubble_u8 is not None:
        poly_bool = poly_u8 > 0
        n_poly = int(np.count_nonzero(poly_bool))
        if n_poly >= 16:
            bub_bool = local_bubble_u8 > 0
            if float(np.count_nonzero(poly_bool & bub_bool)) >= 0.55 * float(n_poly):
                _, blbl = cv2.connectedComponents(local_bubble_u8, connectivity=8)
                hit_ids = set(np.unique(blbl[poly_bool & bub_bool]).tolist())
                hit_ids.discard(0)
                if hit_ids:
                    own_bub_u8 = np.isin(blbl, list(hit_ids)).astype(np.uint8) * 255
                    dt_bub = cv2.distanceTransform(own_bub_u8, cv2.DIST_L2, 3)
                    max_dt = float(dt_bub.max())
                    # Peel 2..6px inward to strip both the bubble outline stroke
                    # and RF-DETR 480->1920 mask quantization overhang.
                    inward = min(6.0, max(2.0, 0.22 * max_dt))
                    shrunk = dt_bub > inward
                    if int(np.count_nonzero(shrunk)) >= 64:
                        inner_bubble_bool = shrunk
                    elif int(np.count_nonzero(dt_bub > 1.0)) >= 48:
                        inner_bubble_bool = dt_bub > 1.0
                    else:
                        inner_bubble_bool = own_bub_u8 > 0

    ring_r = max(3, min(10, int(round(0.22 * char_size))))
    k_ring = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * ring_r + 1, 2 * ring_r + 1))
    local_around_mask = (cv2.dilate(block_u8, k_ring) > 0) & (block_u8 == 0)
    outside_block = block_u8 == 0
    if inner_bubble_bool is not None:
        n_inner_bub = int(np.count_nonzero(inner_bubble_bool))
        min_bub_ring = max(64, int(0.08 * n_inner_bub))
        bub_local_around = local_around_mask & inner_bubble_bool
        bub_outside = outside_block & inner_bubble_bool
        bub_box = (poly_u8 > 0) & inner_bubble_bool
        if int(np.count_nonzero(bub_local_around)) >= min_bub_ring:
            around_mask = bub_local_around
        elif int(np.count_nonzero(bub_outside)) >= min_bub_ring:
            around_mask = bub_outside
        elif int(np.count_nonzero(bub_box)) >= 24:
            around_mask = bub_box
        else:
            around_mask = (
                local_around_mask if int(np.count_nonzero(local_around_mask)) >= 24 else outside_block
            )
    else:
        around_mask = (
            local_around_mask if int(np.count_nonzero(local_around_mask)) >= 24 else outside_block
        )

    if int(np.count_nonzero(around_mask)) >= 16:
        around_pixels = crop[around_mask]
        around_gray = gray[around_mask]
        dark_around_ratio = float(np.mean(around_gray < thr))
        paper_rgb = _dominant_rgb(around_pixels)
    else:
        inside_gray = gray[block_u8 > 0]
        dark_around_ratio = float(np.mean(inside_gray < thr))
        paper_rgb = _dominant_rgb(crop[block_u8 > 0])

    used_chroma_split = False
    light_ink = False
    if luma_gap < 22.0:
        ref = np.asarray(paper_rgb, dtype=np.int16)[None, None, :]
        cdist = np.abs(crop.astype(np.int16) - ref).max(axis=-1).astype(np.uint8)
        cthr, cgap = _otsu_threshold_masked(cdist, block_u8)
        if cgap >= 26.0:
            ink_u8 = ((cdist >= cthr) & (block_u8 > 0)).astype(np.uint8) * 255
            used_chroma_split = True
        else:
            return TextColorEstimate(
                fg=(0, 0, 0),
                bg=(255, 255, 255),
                has_outline=False,
                confidence="low",
                method="low_contrast_fallback",
                debug=f"luma_gap={luma_gap:.1f} cgap={cgap:.1f}",
            )
    else:
        light_ink = dark_around_ratio > 0.5
        ink_bool = ((gray >= thr) if light_ink else (gray < thr)) & (block_u8 > 0)
        n_ink_chk = int(np.count_nonzero(ink_bool))
        n_blk_chk = max(1, int(np.count_nonzero(block_u8)))
        if n_ink_chk > 0.68 * n_blk_chk and (n_blk_chk - n_ink_chk) >= 14:
            # If `around_mask` spilled outside a small speech bubble onto
            # opposite-tone page art, polarity can flip and select the bubble's
            # own background (>68% of `block_u8`) as ink. Verify on the box's
            # own interior and rim: the selected tone must dominate the rim
            # while genuine opposite-tone strokes sit inside `poly_eroded`.
            poly_eroded = cv2.erode(poly_u8, np.ones((5, 5), dtype=np.uint8))
            poly_rim = (poly_u8 > 0) & (poly_eroded == 0)
            if (
                int(np.count_nonzero(poly_rim)) >= 16
                and float(np.mean(ink_bool[poly_rim])) >= 0.65
                and int(np.count_nonzero((~ink_bool) & (poly_eroded > 0))) >= 14
            ):
                light_ink = not light_ink
                ink_bool = ((gray >= thr) if light_ink else (gray < thr)) & (block_u8 > 0)
        ink_u8 = ink_bool.astype(np.uint8) * 255

    n_ink = int(np.count_nonzero(ink_u8))
    n_blk = int(np.count_nonzero(block_u8))
    ink_ratio = float(n_ink) / float(max(1, n_blk))
    if n_ink < 14 or ink_ratio < 0.01 or ink_ratio > 0.88:
        return TextColorEstimate(
            fg=(0, 0, 0),
            bg=(255, 255, 255),
            has_outline=False,
            confidence="low",
            method="bad_ink_ratio",
            debug=f"ink_ratio={ink_ratio:.3f}",
        )

    around_paper_rgb = paper_rgb
    ink_dil = cv2.dilate(ink_u8, np.ones((5, 5), dtype=np.uint8))
    clean_paper_mask = (block_u8 > 0) & (ink_dil == 0)
    if int(np.count_nonzero(clean_paper_mask)) >= 16:
        paper_pts = crop[clean_paper_mask]
        paper_rgb = _dominant_rgb(paper_pts)
        paper_ref = np.asarray(paper_rgb, dtype=np.int16)[None, :]
        paper_uniform = float(
            np.mean(np.abs(paper_pts.astype(np.int16) - paper_ref).max(axis=1) <= 32)
        )
    else:
        paper_uniform = 0.0

    # Strip background art / hair / speedlines that escape the padded crop border
    # while keeping all interior text strokes untouched.
    if not used_chroma_split:
        full_ink_u8 = ((gray >= thr) if light_ink else (gray < thr)).astype(np.uint8) * 255
        in_n, in_lbl, _, _ = cv2.connectedComponentsWithStats(full_ink_u8, connectivity=8)
        if in_n > 1:
            cb = np.zeros((ch, cw), dtype=bool)
            cb[0, :] = cb[-1, :] = cb[:, 0] = cb[:, -1] = True
            lv_ink = set(np.unique(in_lbl[cb]).tolist())
            lv_ink.discard(0)
            if lv_ink:
                keep_int = np.ones(in_n, dtype=bool)
                keep_int[0] = False
                for lv in lv_ink:
                    keep_int[lv] = False
                interior_ink = ((keep_int[in_lbl]) & (block_u8 > 0)).astype(np.uint8) * 255
                n_int = int(np.count_nonzero(interior_ink))
                if n_int >= max(24, int(0.12 * n_ink)):
                    ink_u8 = interior_ink
                    n_ink = n_int
                else:
                    escaped_mask = (~keep_int[in_lbl]) & (full_ink_u8 > 0)
                    recovered = _recover_ink_after_peeling_escaped_bg(
                        crop=crop,
                        gray=gray,
                        block_u8=block_u8,
                        poly_u8=poly_u8,
                        around_mask=around_mask,
                        escaped_mask=escaped_mask,
                        n_ink=n_ink,
                        n_int=n_int,
                        light_ink=light_ink,
                        char_size=char_size,
                        local_bubble_u8=local_bubble_u8,
                        achromatic=achromatic,
                        scale=scale,
                    )
                    if recovered is not None:
                        early_est, stage2_patch = recovered
                        if early_est is not None:
                            return early_est
                        if stage2_patch is not None:
                            (
                                ink_u8,
                                n_ink,
                                block_u8,
                                around_mask,
                                paper_rgb,
                                around_paper_rgb,
                                paper_uniform,
                            ) = stage2_patch

    # --- Stage 2a: Core-vs-shell reversal check ---
    core_rev = _detect_core_outline_reversal(crop, ink_u8, paper_rgb, achromatic)
    if core_rev is not None:
        fg_rgb, out_rgb, ow, rev_dbg = core_rev
        fg_rgb = _neutralize_if_achromatic(fg_rgb, achromatic)
        out_rgb = _neutralize_if_achromatic(out_rgb, achromatic)
        return TextColorEstimate(
            fg=fg_rgb,
            bg=out_rgb,
            has_outline=True,
            confidence="high",
            method="outlined_core_chroma",
            outline_width=ow / max(scale, 1e-6),
            debug=rev_dbg,
        )

    # --- Stage 2b: Distance-transform stroke-core sampling ---
    dt_ink = cv2.distanceTransform(ink_u8, cv2.DIST_L2, 3)
    thick_core = dt_ink >= 1.8
    if int(np.count_nonzero(thick_core)) >= max(16, n_ink // 6):
        core_pts = crop[thick_core]
        fg_rgb = _dominant_rgb(core_pts)
        cc_override = _prefer_text_stroke_cc_fg(crop, ink_u8, dt_ink, paper_rgb, fg_rgb)
        if cc_override is not None:
            fg_rgb, core_pts = cc_override
    else:
        core_pts = _unlike_subset(crop[ink_u8 > 0], paper_rgb, frac=0.38)
        fg_rgb = _dominant_rgb(core_pts)

    fg_ref = np.asarray(fg_rgb, dtype=np.int16)[None, :]
    fg_uniform = float(
        np.mean(np.abs(core_pts.reshape(-1, 3).astype(np.int16) - fg_ref).max(axis=1) <= 34)
    )

    # --- Stage 2c: Outer-ring outline detection ---
    outer_found = _detect_outer_ring_outline(crop, ink_u8, fg_rgb, char_size, allow_ring1=True)
    if outer_found is not None:
        out_rgb, ow = outer_found
        if not _is_bubble_interior_not_outline(
            block_u8 > 0,
            ink_u8,
            ow,
            char_size,
            local_bubble_u8,
            crop_rgb=crop,
            outline_rgb=out_rgb,
        ):
            fg_rgb = _neutralize_if_achromatic(fg_rgb, achromatic)
            out_rgb = _neutralize_if_achromatic(out_rgb, achromatic)
            return TextColorEstimate(
                fg=fg_rgb,
                bg=out_rgb,
                has_outline=True,
                confidence="high",
                method="plain_with_outer_outline",
                outline_width=ow / max(scale, 1e-6),
                debug=f"ow={ow:.1f} fg_u={fg_uniform:.2f} paper_u={paper_uniform:.2f}",
            )

    fg_rgb = _neutralize_if_achromatic(fg_rgb, achromatic)
    paper_rgb = _neutralize_if_achromatic(paper_rgb, achromatic)
    around_paper_rgb = _neutralize_if_achromatic(around_paper_rgb, achromatic)
    fg_paper_diff = _max_channel_diff(fg_rgb, paper_rgb)
    border_paper_gap = abs(_luma(around_paper_rgb) - _luma(paper_rgb))
    around_ref = np.asarray(around_paper_rgb, dtype=np.int16)[None, :]
    around_src = crop[around_mask] if int(np.count_nonzero(around_mask)) >= 16 else crop[block_u8 > 0]
    border_uniform = float(
        np.mean(np.abs(around_src.reshape(-1, 3).astype(np.int16) - around_ref).max(axis=1) <= 36)
    )

    border_clean = (
        (border_paper_gap <= 38.0 and border_uniform >= 0.60)
        or (has_mask and paper_uniform >= 0.82)
    )
    if fg_uniform >= 0.68 and paper_uniform >= 0.68 and fg_paper_diff >= 45 and border_clean:
        conf = "high"
    else:
        conf = "low"

    default_bg: RGB = (255, 255, 255) if _luma(fg_rgb) <= 127.0 else (0, 0, 0)
    return TextColorEstimate(
        fg=fg_rgb,
        bg=default_bg,
        has_outline=False,
        confidence=conf,
        method="plain_chroma" if used_chroma_split else "plain_ink",
        debug=(
            f"luma_gap={luma_gap:.1f} fg_u={fg_uniform:.2f} paper_u={paper_uniform:.2f} "
            f"b_u={border_uniform:.2f} b_gap={border_paper_gap:.1f} diff={fg_paper_diff}"
        ),
    )


def _apply_estimate_to_region(target: Any, est: TextColorEstimate) -> None:
    fg = est.fg
    if est.bg is not None:
        bg = est.bg
    else:
        bg = (255, 255, 255) if _luma(fg) <= 127.0 else (0, 0, 0)

    if hasattr(target, "fg_r") and hasattr(target, "bg_r"):
        target.fg_r, target.fg_g, target.fg_b = fg
        target.bg_r, target.bg_g, target.bg_b = bg
    elif hasattr(target, "set_font_colors"):
        target.set_font_colors(fg, bg)


def apply_pixel_text_colors(
    image: np.ndarray,
    textlines: List[Any],
    mask_raw: Optional[np.ndarray] = None,
    bubble_mask: Optional[np.ndarray] = None,
    logger: Any = None,
) -> List[Any]:
    """Estimate and assign foreground/outline colors for a list of text regions."""
    if not textlines:
        return textlines

    image_rgb = _normalize_image_rgb(image)
    img_h, img_w = image_rgb.shape[:2]
    page_mask = _normalize_mask_2d(mask_raw, img_h, img_w)
    norm_bubble = _normalize_mask_2d(bubble_mask, img_h, img_w)

    for idx, region in enumerate(textlines):
        try:
            if hasattr(region, "pts") and region.pts is not None:
                pts = region.pts
                fs_hint = getattr(region, "estimated_font_size", None)
                if fs_hint is None or fs_hint <= 0:
                    raw_fs = getattr(region, "font_size", None)
                    fs_hint = float(raw_fs) if raw_fs is not None and raw_fs > 0 else None
            elif hasattr(region, "lines") and region.lines is not None:
                pts = region.lines
                raw_fs = getattr(region, "font_size", None)
                fs_hint = float(raw_fs) if raw_fs is not None and raw_fs > 0 else None
            else:
                continue

            est = estimate_text_color(
                image_rgb,
                pts,
                page_mask=page_mask,
                font_size=fs_hint,
                bubble_mask=norm_bubble,
            )
            _apply_estimate_to_region(region, est)
            if logger is not None:
                logger.debug(
                    f"[TextColor:image] Region {idx}: fg={est.fg} bg={est.bg} "
                    f"outline={est.has_outline} conf={est.confidence} method={est.method}"
                )
        except Exception as exc:
            _apply_estimate_to_region(
                region,
                TextColorEstimate((0, 0, 0), (255, 255, 255), False, "low", "error_fallback"),
            )
            if logger is not None:
                logger.debug(f"[TextColor:image] Region {idx} failed: {exc}")

    return textlines
