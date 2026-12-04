import cv2
import numpy as np


SFX_BUBBLE_MIN_GLYPH_SHARE = 0.85
SFX_BUBBLE_MIN_TOLERANT_GLYPH_SHARE = 0.92


def sfx_bubble_edge_tolerance(image_shape: tuple[int, ...]) -> int:
    # A webtoon strip's length does not determine the accuracy of a local bubble edge.
    return max(1, min(16, round(4 * min(image_shape[:2]) / 1024)))


def has_colored_glyphs(image: np.ndarray, glyph_mask: np.ndarray, x: int, y: int) -> bool:
    """Detect chromatic strokes with a contrasting local background."""
    if image.ndim != 3 or image.shape[2] < 3 or not glyph_mask.size:
        return False

    height, width = glyph_mask.shape
    radius = max(2, min(6, round(min(height, width) / 10)))
    left, top = max(0, x - radius), max(0, y - radius)
    right = min(image.shape[1], x + width + radius)
    bottom = min(image.shape[0], y + height + radius)
    x0, y0 = max(left, x), max(top, y)
    x1, y1 = min(right, x + width), min(bottom, y + height)
    if x0 >= x1 or y0 >= y1:
        return False

    glyphs = np.zeros((bottom - top, right - left), dtype=np.uint8)
    glyphs[y0 - top:y1 - top, x0 - left:x1 - left] = glyph_mask[y0 - y:y1 - y, x0 - x:x1 - x] > 0
    crop = image[top:bottom, left:right, :3]
    foreground = crop[glyphs > 0]
    # Ignore small RGB shifts from compression and grayscale antialiasing.
    chromatic = np.ptp(foreground, axis=1) >= 32
    if np.count_nonzero(chromatic) < max(8, 0.35 * len(foreground)):
        return False

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    background = crop[cv2.dilate(glyphs, kernel) > glyphs]
    if len(background) < 8:
        return False

    background_color = np.median(background, axis=0)
    colored_strokes = np.max(np.abs(foreground[chromatic] - background_color), axis=1) >= 24
    # Require more contrasting color in the glyph than in its surroundings.
    varied_background = (np.ptp(background, axis=1) >= 32) & (
        np.max(np.abs(background - background_color), axis=1) >= 24
    )
    return np.count_nonzero(colored_strokes) >= max(
        8, len(foreground) * max(0.35, np.mean(varied_background) + 0.20)
    )


def _crosses_rounded_bubble_edge(
    bubble_mask: np.ndarray,
    bounds: tuple[int, int, int, int],
    glyphs: np.ndarray,
    radius: int,
) -> bool:
    """Reconstruct a round bubble edge when its segmentation bulges around lettering."""
    x0, y0, x1, y1 = bounds
    pad = max(x1 - x0, y1 - y0) // 2
    left, top = max(0, x0 - pad), max(0, y0 - pad)
    right, bottom = min(bubble_mask.shape[1], x1 + pad), min(bubble_mask.shape[0], y1 + pad)
    local = (bubble_mask[top:bottom, left:right] > 0).astype(np.uint8)
    glyph_slice = np.s_[y0 - top:y1 - top, x0 - left:x1 - left]
    contours, _ = cv2.findContours(local, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    total = np.count_nonzero(glyphs)
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if x == 0 or y == 0 or x + w == local.shape[1] or y + h == local.shape[0]:
            continue
        if x >= x1 - left or y >= y1 - top or x + w <= x0 - left or y + h <= y0 - top:
            continue
        cx, cy = contour[:, 0].T
        clear = (
            (cx < x0 - left - radius) | (cx >= x1 - left + radius)
            | (cy < y0 - top - radius) | (cy >= y1 - top + radius)
        )
        if np.count_nonzero(clear) < max(20, 0.55 * len(contour)):
            continue

        ellipse = cv2.fitEllipse(contour[clear])
        short_axis, long_axis = sorted(ellipse[1])
        if not np.isfinite((*ellipse[0], *ellipse[1], ellipse[2])).all():
            continue
        if not 0 < long_axis <= 2 * max(w, h) or short_axis < 0.75 * long_axis:
            continue
        component = cv2.drawContours(np.zeros_like(local), [contour], 0, 1, cv2.FILLED)
        if np.count_nonzero(glyphs & (component[glyph_slice] > 0)) < 0.85 * total:
            continue
        fitted = cv2.ellipse(np.zeros_like(local), ellipse, 1, cv2.FILLED)
        if np.count_nonzero(fitted & component) < 0.90 * np.count_nonzero(fitted | component):
            continue
        kernel = np.ones((2 * radius + 1, 2 * radius + 1), dtype=np.uint8)
        fitted = cv2.dilate(fitted, kernel)
        return np.count_nonzero(glyphs & (fitted[glyph_slice] > 0)) < SFX_BUBBLE_MIN_TOLERANT_GLYPH_SHARE * total
    return False


def bubble_protects_detection(
    image: np.ndarray,
    bubble_mask: np.ndarray,
    corners: np.ndarray,
    bounds: tuple[int, int, int, int],
    text_mask: np.ndarray | None,
) -> bool:
    """Keep the bubble exemption unless its candidate has colored or protruding strokes."""
    x0, y0, x1, y1 = bounds
    polygon = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
    cv2.fillConvexPoly(polygon, np.rint(corners - (x0, y0)).astype(np.int32), 1)
    region = polygon > 0
    if bubble_mask.shape != image.shape[:2] or not np.any(region):
        return True

    glyphs = np.zeros_like(region)
    if text_mask is not None and text_mask.shape == image.shape[:2]:
        local_text = text_mask[y0:y1, x0:x1]
        threshold = 0.5 if text_mask.dtype == np.bool_ or local_text.max() <= 1 else 127
        glyphs = (local_text > threshold) & region

    # Some detectors return filled line polygons. Recover local strokes for those boxes.
    local_bubble = bubble_mask[y0:y1, x0:x1] > 0
    if not np.any(glyphs) or np.count_nonzero(glyphs) >= 0.8 * np.count_nonzero(region):
        crop = image[y0:y1, x0:x1]
        rgb = crop[:, :, :3] if crop.ndim == 3 else None
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY) if rgb is not None else crop
        bubble_pixels = gray[region & local_bubble]
        if not bubble_pixels.size:
            return True
        size = max(3, min(31, (min(region.shape) // 3) | 1))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
        operation = cv2.MORPH_BLACKHAT if np.median(bubble_pixels) >= 128 else cv2.MORPH_TOPHAT
        glyphs = cv2.morphologyEx(gray, operation, kernel) >= 24
        if rgb is not None:
            chroma = np.ptp(rgb, axis=2)
            glyphs |= cv2.morphologyEx(chroma, cv2.MORPH_TOPHAT, kernel) >= 32
        glyphs &= region

    total = np.count_nonzero(glyphs)
    if total < 8:
        return True
    if np.count_nonzero(glyphs & local_bubble) < SFX_BUBBLE_MIN_GLYPH_SHARE * total:
        return False

    radius = sfx_bubble_edge_tolerance(image.shape)
    left, top = max(0, x0 - radius), max(0, y0 - radius)
    right, bottom = min(bubble_mask.shape[1], x1 + radius), min(bubble_mask.shape[0], y1 + radius)
    kernel = np.ones((2 * radius + 1, 2 * radius + 1), dtype=np.uint8)
    expanded = cv2.dilate((bubble_mask[top:bottom, left:right] > 0).astype(np.uint8), kernel)
    tolerant_bubble = expanded[y0 - top:y1 - top, x0 - left:x1 - left] > 0
    if np.count_nonzero(glyphs & tolerant_bubble) < SFX_BUBBLE_MIN_TOLERANT_GLYPH_SHARE * total:
        return False
    if (
        np.count_nonzero(region & local_bubble) < 0.95 * np.count_nonzero(region)
        and _crosses_rounded_bubble_edge(bubble_mask, bounds, glyphs, radius)
    ):
        return False
    return not has_colored_glyphs(image, glyphs, x0, y0)
