"""Standalone text color & outline estimation stage.

Supports two selectable modes:
  - ``"image"``: Pure OpenCV/NumPy original-image pixel estimator (default; zero
    model downloads, zero VRAM, fast on CPU).
  - ``"48px"``: Legacy 48px neural color predictor reusing
    ``models/ocr/ocr_ar_48px.ckpt`` and ``models/ocr/alphabet-all-v7.txt``.
"""

from __future__ import annotations

from typing import Any, List, Optional, Union

import numpy as np

from ..config import Ocr, TextColorMode
from ..utils.log import get_logger
from .pixel import TextColorEstimate, apply_pixel_text_colors, estimate_text_color

logger = get_logger("text_color")

# OCR backends that natively produce 48px/32px color predictions alongside text.
NATIVE_COLOR_OCR_ENGINES = {
    Ocr.ocr32px,
    Ocr.ocr48px,
    Ocr.ocr48px_ctc,
    "32px",
    "48px",
    "48px_ctc",
}

text_color_cache: dict[TextColorMode, Any] = {}


def normalize_text_color_mode(mode: Union[TextColorMode, str, None]) -> TextColorMode:
    if isinstance(mode, TextColorMode):
        return mode
    if mode is None:
        return TextColorMode.image
    text = str(mode).strip().lower()
    for member in TextColorMode:
        if text == member.value or text == member.name:
            return member
    raise ValueError(
        f"Unsupported text_color_mode: {mode!r}. "
        f"Supported modes: {', '.join(m.value for m in TextColorMode)}"
    )


def get_text_color_estimator(mode: Union[TextColorMode, str] = TextColorMode.image):
    resolved = normalize_text_color_mode(mode)
    if resolved == TextColorMode.image:
        return None
    if resolved not in text_color_cache:
        from .model_48px_color import Model48pxColorEstimator

        text_color_cache[resolved] = Model48pxColorEstimator()
    return text_color_cache[resolved]


async def _ensure_estimator_loaded(estimator: Any, device: str) -> None:
    is_loaded_fn = getattr(estimator, "is_loaded", None)
    is_loaded = bool(is_loaded_fn()) if callable(is_loaded_fn) else False
    if is_loaded:
        resolve_fn = getattr(estimator, "resolve_device", None)
        target_device = resolve_fn(device) if callable(resolve_fn) else (device or "cpu")
        if getattr(estimator, "device", None) != target_device and hasattr(estimator, "reload"):
            await estimator.reload(device)
            return
    await estimator.load(device)


async def prepare(
    mode: Union[TextColorMode, str] = TextColorMode.image,
    device: str = "cpu",
) -> None:
    resolved = normalize_text_color_mode(mode)
    if resolved == TextColorMode.image:
        return
    estimator = get_text_color_estimator(resolved)
    if estimator is not None:
        await estimator.download()
        await _ensure_estimator_loaded(estimator, device)


async def dispatch(
    mode: Union[TextColorMode, str],
    image: np.ndarray,
    textlines: List[Any],
    device: str = "cpu",
    mask_raw: Optional[np.ndarray] = None,
    bubble_mask: Optional[np.ndarray] = None,
    skip_native_colored: bool = False,
    verbose: bool = False,
) -> List[Any]:
    if not textlines:
        return textlines

    resolved = normalize_text_color_mode(mode)
    if resolved == TextColorMode.image:
        apply_pixel_text_colors(
            image,
            textlines,
            mask_raw=mask_raw,
            bubble_mask=bubble_mask,
            logger=logger if verbose else None,
        )
        return textlines

    if skip_native_colored:
        targets = [tl for tl in textlines if not getattr(tl, "_has_native_color", False)]
        if not targets:
            return textlines
    else:
        targets = textlines

    estimator = get_text_color_estimator(resolved)
    await _ensure_estimator_loaded(estimator, device)
    await estimator.infer(image, targets)
    return textlines


async def unload(mode: Optional[Union[TextColorMode, str]] = None) -> None:
    if mode is None:
        keys = list(text_color_cache.keys())
    else:
        keys = [normalize_text_color_mode(mode)]

    for key in keys:
        estimator = text_color_cache.pop(key, None)
        if estimator is not None:
            await estimator.unload()


__all__ = [
    "NATIVE_COLOR_OCR_ENGINES",
    "TextColorEstimate",
    "apply_pixel_text_colors",
    "dispatch",
    "estimate_text_color",
    "get_text_color_estimator",
    "normalize_text_color_mode",
    "prepare",
    "text_color_cache",
    "unload",
]
