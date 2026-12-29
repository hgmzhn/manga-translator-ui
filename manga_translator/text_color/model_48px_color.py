"""Standalone 48px neural text color & outline estimator.

Reuses the existing ``models/ocr/ocr_ar_48px.ckpt`` and
``models/ocr/alphabet-all-v7.txt`` weights so users who switch
``ocr.text_color_mode`` to ``"48px"`` never duplicate downloads.
"""

from __future__ import annotations

import os
from typing import Any, List, Optional, Tuple

import einops
import numpy as np
import torch

from ..utils import (
    InfererModule,
    ModelWrapper,
    Quadrilateral,
    TextBlock,
    chunks,
    ensure_serial_mps_loading,
)
from ..utils.generic import AvgMeter


def select_48px_color_quad(textline: Quadrilateral, direction: str) -> Quadrilateral:
    """Pick a representative single-line sub-quad when a block detector supplies sub_textlines.

    Avoids squashing multi-line block crops into 48px height, which would distort
    stroke and outline color predictions. Single-line boxes return unchanged.
    """
    subs = getattr(textline, "sub_textlines", None)
    if not isinstance(subs, (list, tuple)) or len(subs) < 2:
        return textline
    pts = getattr(textline, "pts", None)
    if pts is None or getattr(pts, "size", 0) == 0:
        return textline
    px1 = float(pts[:, 0].min())
    py1 = float(pts[:, 1].min())
    px2 = float(pts[:, 0].max())
    py2 = float(pts[:, 1].max())

    best_sq = None
    best_area = 0.0
    for sq in subs:
        sq_pts = getattr(sq, "pts", None)
        if sq_pts is None or getattr(sq_pts, "size", 0) == 0:
            continue
        sq_dir = getattr(sq, "direction", None) or getattr(sq, "assigned_direction", None)
        if sq_dir in ("h", "v") and sq_dir != direction:
            continue
        sx1 = float(sq_pts[:, 0].min())
        sy1 = float(sq_pts[:, 1].min())
        sx2 = float(sq_pts[:, 0].max())
        sy2 = float(sq_pts[:, 1].max())
        if sx2 - sx1 < 2.0 or sy2 - sy1 < 2.0:
            continue
        scx = 0.5 * (sx1 + sx2)
        scy = 0.5 * (sy1 + sy2)
        if scx < px1 or scx > px2 or scy < py1 or scy > py2:
            continue
        area = (sx2 - sx1) * (sy2 - sy1)
        if area > best_area:
            best_area = area
            best_sq = sq

    return best_sq if best_sq is not None else textline


def get_48px_color_region(
    image: np.ndarray,
    textline: Any,
    direction: str,
    text_height: int = 48,
    max_width: int = 768,
) -> Optional[np.ndarray]:
    """Extract a 48px-tall strip for the 48px color model, cropping ultra-long strips to center."""
    if isinstance(textline, TextBlock):
        if not getattr(textline, "lines", None):
            return None
        region = textline.get_transformed_region(image, 0, text_height)
    else:
        target_q = select_48px_color_quad(textline, direction)
        region = target_q.get_transformed_region(image, direction, text_height)
        if region is None or region.size == 0 or (region.ndim >= 2 and region.shape[1] <= 0):
            region = textline.get_transformed_region(image, direction, text_height)

    if region is not None and region.ndim >= 2 and max_width > 0 and region.shape[1] > max_width:
        start = (region.shape[1] - max_width) // 2
        region = region[:, start : start + max_width].copy()
    return region


def is_achromatic_region(
    region: Optional[np.ndarray],
    p99_thr: float = 10.0,
    max_thr: int = 24,
) -> bool:
    """Return True if the input crop is grayscale/achromatic (filters B&W compression chroma noise)."""
    if region is None or not isinstance(region, np.ndarray) or region.size == 0:
        return False
    if region.ndim == 2 or (region.ndim == 3 and region.shape[2] == 1):
        return True
    if region.ndim != 3 or region.shape[2] < 3:
        return False
    rgb = region[:, :, :3]
    chroma = rgb.max(axis=-1).astype(np.int16) - rgb.min(axis=-1).astype(np.int16)
    if int(chroma.max()) > max_thr:
        return False
    return float(np.percentile(chroma, 99)) <= p99_thr


def sanitize_48px_colors(
    region: Optional[np.ndarray],
    fg_rgb: Tuple[int, int, int],
    bg_rgb: Tuple[int, int, int],
) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
    """Desaturate slight neural color tints back to neutral gray when the crop itself is achromatic."""
    if not is_achromatic_region(region):
        return fg_rgb, bg_rgb
    fg_luma = min(
        max(int(round(0.299 * fg_rgb[0] + 0.587 * fg_rgb[1] + 0.114 * fg_rgb[2])), 0),
        255,
    )
    bg_luma = min(
        max(int(round(0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2])), 0),
        255,
    )
    return (fg_luma, fg_luma, fg_luma), (bg_luma, bg_luma, bg_luma)


class Model48pxColorEstimator(InfererModule, ModelWrapper):
    """Batched 48px autoregressive color predictor sharing the ``models/ocr`` checkpoint."""

    _MODEL_SUB_DIR = "ocr"
    _KEY = "text_color_48px"
    COLOR_BATCH_SIZE = 16

    _MODEL_MAPPING = {
        "model": {
            "url": [
                "https://github.com/zyddnys/manga-image-translator/releases/download/beta-0.3/ocr_ar_48px.ckpt",
                "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/ocr_ar_48px.ckpt",
            ],
            "hash": "29daa46d080818bb4ab239a518a88338cbccff8f901bef8c9db191a7cb97671d",
        },
        "dict": {
            "url": [
                "https://github.com/zyddnys/manga-image-translator/releases/download/beta-0.3/alphabet-all-v7.txt",
                "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/alphabet-all-v7.txt",
            ],
            "hash": "f5722368146aa0fbcc9f4726866e4efc3203318ebb66c811d8cbbe915576538a",
        },
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.model = None
        self.device = "cpu"
        self.use_gpu = False

    @staticmethod
    def resolve_device(device: str) -> str:
        if device == "cuda" and torch.cuda.is_available():
            return "cuda"
        if (
            device == "mps"
            and hasattr(torch.backends, "mps")
            and torch.backends.mps.is_available()
        ):
            return "mps"
        return "cpu"

    async def _load(self, device: str):
        from ..ocr.model_48px import OCR

        self.device = self.resolve_device(device)
        self.use_gpu = self.device in ("cuda", "mps")

        ensure_serial_mps_loading(self.device)

        dict_path = self._get_file_path("alphabet-all-v7.txt")
        ckpt_path = self._get_file_path("ocr_ar_48px.ckpt")

        with open(dict_path, "r", encoding="utf-8") as fp:
            dictionary = [s[:-1] for s in fp.readlines()]

        model = OCR(dictionary, 768)
        sd = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        if "state_dict" in sd:
            sd = sd["state_dict"]

        cleaned_sd = {}
        for k, v in sd.items():
            if k.startswith("model."):
                cleaned_sd[k[6:]] = v
            else:
                cleaned_sd[k] = v

        model.load_state_dict(cleaned_sd)
        model.eval()
        if self.use_gpu:
            model = model.to(self.device)
        self.model = model

    async def _unload(self):
        if self.model is not None:
            del self.model
            self.model = None

    def _get_ocr_canvas_width(
        self, valid_widths: List[int], base_align: int = 4, extra_pad: int = 0
    ) -> int:
        max_content_width = max(valid_widths) + max(0, int(extra_pad))
        base_align = max(1, int(base_align))
        aligned_width = base_align * ((max_content_width + base_align - 1) // base_align)

        if not self.use_gpu:
            return aligned_width

        fixed_width = int(os.environ.get("MANGA_OCR_FIXED_WIDTH", "0") or 0)
        if fixed_width > 0:
            return max(aligned_width, fixed_width)

        bucket = int(os.environ.get("MANGA_OCR_WIDTH_BUCKET", "256") or 1)
        if bucket <= 1:
            return aligned_width
        return bucket * ((aligned_width + bucket - 1) // bucket)

    @staticmethod
    def _set_default_colors(target: Any) -> None:
        if hasattr(target, "fg_r") and hasattr(target, "bg_r"):
            target.fg_r = target.fg_g = target.fg_b = 0
            target.bg_r = target.bg_g = target.bg_b = 255
        elif hasattr(target, "set_font_colors"):
            target.set_font_colors((0, 0, 0), (255, 255, 255))

    @staticmethod
    def _set_colors(
        target: Any,
        fg_rgb: Tuple[int, int, int],
        bg_rgb: Tuple[int, int, int],
    ) -> None:
        if hasattr(target, "fg_r") and hasattr(target, "bg_r"):
            target.fg_r, target.fg_g, target.fg_b = fg_rgb
            target.bg_r, target.bg_g, target.bg_b = bg_rgb
        elif hasattr(target, "set_font_colors"):
            target.set_font_colors(fg_rgb, bg_rgb)

    @staticmethod
    def _resolve_direction(target: Any) -> str:
        assigned = getattr(target, "assigned_direction", None)
        if assigned in ("h", "v"):
            return assigned
        direction = getattr(target, "direction", "h")
        if direction in ("h", "v"):
            return direction
        return "h"

    def _apply_prediction(
        self,
        target: Any,
        prediction: tuple[Any, ...],
        region: Optional[np.ndarray] = None,
    ) -> None:
        pred_chars_index, _prob, fg_pred, bg_pred, fg_ind_pred, bg_ind_pred = prediction
        has_fg = fg_ind_pred[:, 1] > fg_ind_pred[:, 0]
        has_bg = bg_ind_pred[:, 1] > bg_ind_pred[:, 0]

        fr, fg, fb = AvgMeter(), AvgMeter(), AvgMeter()
        br, bg, bb = AvgMeter(), AvgMeter(), AvgMeter()

        for chid, c_fg, c_bg, h_fg, h_bg in zip(
            pred_chars_index, fg_pred, bg_pred, has_fg, has_bg
        ):
            ch = self.model.dictionary[int(chid)]
            if ch == "<S>":
                continue
            if ch == "</S>":
                break
            if h_fg.item():
                fr(int(c_fg[0] * 255))
                fg(int(c_fg[1] * 255))
                fb(int(c_fg[2] * 255))
            if h_bg.item():
                br(int(c_bg[0] * 255))
                bg(int(c_bg[1] * 255))
                bb(int(c_bg[2] * 255))
            else:
                br(int(c_fg[0] * 255))
                bg(int(c_fg[1] * 255))
                bb(int(c_fg[2] * 255))

        if fr.count == 0 and br.count == 0:
            self._set_default_colors(target)
            return

        fg_rgb, bg_rgb = sanitize_48px_colors(
            region,
            (
                min(max(int(fr()), 0), 255),
                min(max(int(fg()), 0), 255),
                min(max(int(fb()), 0), 255),
            ),
            (
                min(max(int(br()), 0), 255),
                min(max(int(bg()), 0), 255),
                min(max(int(bb()), 0), 255),
            ),
        )
        self._set_colors(target, fg_rgb, bg_rgb)

    def _run_batch(
        self,
        chunk: list[tuple[Any, str, np.ndarray, int]],
        text_height: int = 48,
    ) -> Optional[list[Any]]:
        """Run one batched 48px color pass in its own frame so temporary tensors drop on error."""
        widths = [entry[3] for entry in chunk]
        canvas_w = self._get_ocr_canvas_width(widths, base_align=4)
        batch_region = np.zeros((len(chunk), text_height, canvas_w, 3), dtype=np.uint8)
        for i, (_target, _direction, region_resized, width) in enumerate(chunk):
            batch_region[i, :, :width, :] = region_resized

        image_tensor = (torch.from_numpy(batch_region).float() - 127.5) / 127.5
        image_tensor = einops.rearrange(image_tensor, "N H W C -> N C H W")
        if self.use_gpu:
            image_tensor = image_tensor.to(self.device)

        with torch.no_grad():
            return self.model.infer_beam_batch_tensor(
                image_tensor, widths, beams_k=5, max_seq_length=255
            )

    def _estimate_single(self, image: np.ndarray, target: Any, direction: str) -> None:
        try:
            if self.model is None:
                self._set_default_colors(target)
                return

            text_height = 48
            region_resized = get_48px_color_region(image, target, direction, text_height)
            if region_resized is None or region_resized.size == 0 or region_resized.shape[1] <= 0:
                self._set_default_colors(target)
                return

            new_w = int(region_resized.shape[1])
            canvas_w = self._get_ocr_canvas_width([new_w], base_align=4)
            batch_region = np.zeros((1, text_height, canvas_w, 3), dtype=np.uint8)
            batch_region[0, :, :new_w, :] = region_resized
            image_tensor = (torch.from_numpy(batch_region).float() - 127.5) / 127.5
            image_tensor = einops.rearrange(image_tensor, "N H W C -> N C H W")
            if self.use_gpu:
                image_tensor = image_tensor.to(self.device)

            with torch.no_grad():
                ret = self.model.infer_beam_batch_tensor(
                    image_tensor, [new_w], beams_k=5, max_seq_length=255
                )

            if ret and len(ret) > 0:
                self._apply_prediction(target, ret[0], region_resized)
            else:
                self._set_default_colors(target)
        except Exception as exc:
            self._set_default_colors(target)
            self.logger.debug(f"48px single-region color prediction failed: {exc}")

    def estimate_batch(self, image: np.ndarray, textlines: List[Any]) -> List[Any]:
        """Batch 48px text color estimation with per-region fallback on batch failure."""
        if not textlines:
            return textlines
        if self.model is None:
            for target in textlines:
                self._set_default_colors(target)
            return textlines

        text_height = 48
        prepared: list[tuple[Any, str, np.ndarray, int]] = []
        for target in textlines:
            direction = self._resolve_direction(target)
            try:
                region_resized = get_48px_color_region(image, target, direction, text_height)
                if region_resized is None or region_resized.size == 0 or region_resized.shape[1] <= 0:
                    self._set_default_colors(target)
                    continue
                prepared.append((target, direction, region_resized, int(region_resized.shape[1])))
            except Exception as exc:
                self._set_default_colors(target)
                self.logger.debug(f"48px color crop preparation failed: {exc}")

        if not prepared:
            return textlines

        # Sort by width to minimize canvas padding inside each chunk.
        prepared.sort(key=lambda entry: entry[3])

        for chunk in chunks(prepared, self.COLOR_BATCH_SIZE):
            ret = None
            chunk_failed = False
            try:
                ret = self._run_batch(chunk, text_height=text_height)
            except Exception as exc:
                self.logger.debug(f"48px batch color prediction failed: {exc}; falling back per region")
                chunk_failed = True

            if not chunk_failed and ret and len(ret) == len(chunk):
                for (target, _direction, region_crop, _width), pred in zip(chunk, ret):
                    self._apply_prediction(target, pred, region_crop)
                continue

            if chunk_failed and self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()

            for target, direction, _region, _width in chunk:
                self._estimate_single(image, target, direction)

        return textlines

    async def _infer(self, image: np.ndarray, textlines: List[Any], **kwargs) -> List[Any]:
        return self.estimate_batch(image, textlines)
