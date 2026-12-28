import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import _bootstrap  # noqa: F401
import cv2
import numpy as np
import pytest
import torch

from desktop_qt_ui.core.config_models import AppSettings, OcrSettings
from manga_translator import MangaTranslator
from manga_translator.config import Config, Ocr, OcrConfig, RenderConfig, TextColorMode
from manga_translator.ocr.model_api_ocr import BaseAPIOCR, ModelGeminiOCR, ModelOpenAIOCR
from manga_translator.ocr.model_hayai import ModelHayaiOCR
from manga_translator.ocr.model_manga_ocr import ModelMangaOCR
from manga_translator.ocr.model_paddleocr import (
    ModelPaddleOCR,
    ModelPaddleOCRKorean,
    ModelPaddleOCRLatin,
    ModelPaddleOCRThai,
)
from manga_translator.ocr.model_paddleocr_vl import ModelPaddleOCRVL
from manga_translator.text_color import (
    apply_pixel_text_colors,
    dispatch as dispatch_text_color,
    estimate_text_color,
    prepare as prepare_text_color,
    text_color_cache,
    unload as unload_text_color,
)
from manga_translator.text_color.model_48px_color import (
    Model48pxColorEstimator,
    select_48px_color_quad,
)
from manga_translator.utils import Context, Quadrilateral, TextBlock


def _max_diff(a, b):
    return max(abs(int(a[i]) - int(b[i])) for i in range(3))


def _render_text_sample(
    bg_rgb,
    fg_rgb,
    text="HELLO",
    outline_rgb=None,
    outline_px=0,
    font_scale=1.6,
    thickness=4,
    size=(160, 320),
):
    h, w = size
    img = np.full((h, w, 3), bg_rgb, dtype=np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    (tw, th), _ = cv2.getTextSize(text, font, font_scale, thickness)
    org = ((w - tw) // 2, (h + th) // 2)
    glyph_mask = np.zeros((h, w), dtype=np.uint8)
    cv2.putText(glyph_mask, text, org, font, font_scale, 255, thickness, cv2.LINE_AA)
    if outline_rgb is not None and outline_px > 0:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * outline_px + 1, 2 * outline_px + 1))
        halo_mask = cv2.dilate((glyph_mask > 127).astype(np.uint8) * 255, k)
        img[halo_mask > 0] = outline_rgb
    alpha = (glyph_mask.astype(np.float32) / 255.0)[:, :, None]
    fg_arr = np.asarray(fg_rgb, dtype=np.float32)[None, None, :]
    img = np.clip(np.round(img.astype(np.float32) * (1.0 - alpha) + fg_arr * alpha), 0, 255).astype(
        np.uint8
    )
    pad = max(10, outline_px + 6)
    x1 = max(2, org[0] - pad)
    y1 = max(2, org[1] - th - pad)
    x2 = min(w - 2, org[0] + tw + pad)
    y2 = min(h - 2, org[1] + pad)
    pts = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
    return img, pts


def test_pixel_estimator_plain_bw_and_colored_text():
    img_bw, pts_bw = _render_text_sample((250, 250, 250), (12, 12, 12))
    est_bw = estimate_text_color(img_bw, pts_bw)
    assert est_bw.confidence == "high"
    assert not est_bw.has_outline
    assert _max_diff(est_bw.fg, (12, 12, 12)) <= 12
    assert est_bw.bg == (255, 255, 255)

    img_inv, pts_inv = _render_text_sample((15, 15, 15), (248, 248, 248))
    est_inv = estimate_text_color(img_inv, pts_inv)
    assert est_inv.confidence == "high"
    assert not est_inv.has_outline
    assert _max_diff(est_inv.fg, (248, 248, 248)) <= 12
    assert est_inv.bg == (0, 0, 0)

    img_red, pts_red = _render_text_sample((255, 255, 255), (220, 25, 35))
    est_red = estimate_text_color(img_red, pts_red)
    assert est_red.confidence == "high"
    assert not est_red.has_outline
    assert _max_diff(est_red.fg, (220, 25, 35)) <= 18


def test_pixel_estimator_enclosed_and_outer_ring_outlines():
    # Black text with white outline on dark background
    img_dk, pts_dk = _render_text_sample(
        (15, 15, 15), (10, 10, 10), outline_rgb=(252, 252, 252), outline_px=5
    )
    est_dk = estimate_text_color(img_dk, pts_dk)
    assert est_dk.has_outline is True
    assert est_dk.confidence == "high"
    assert _max_diff(est_dk.fg, (10, 10, 10)) <= 15
    assert _max_diff(est_dk.bg, (252, 252, 252)) <= 15

    # White text with black outline on white background
    img_lt, pts_lt = _render_text_sample(
        (250, 250, 250), (250, 250, 250), outline_rgb=(12, 12, 12), outline_px=5
    )
    est_lt = estimate_text_color(img_lt, pts_lt)
    assert est_lt.has_outline is True
    assert est_lt.confidence == "high"
    assert _max_diff(est_lt.fg, (250, 250, 250)) <= 15
    assert _max_diff(est_lt.bg, (12, 12, 12)) <= 15

    # White text with black outline on mid-gray background
    img_gr, pts_gr = _render_text_sample(
        (135, 135, 135), (250, 250, 250), outline_rgb=(15, 15, 15), outline_px=4
    )
    est_gr = estimate_text_color(img_gr, pts_gr)
    assert est_gr.has_outline is True
    assert _max_diff(est_gr.fg, (250, 250, 250)) <= 15
    assert _max_diff(est_gr.bg, (15, 15, 15)) <= 20

    # Black text with white outline inside a large black bubble_mask must NOT invert to white-on-black
    bub_dk = np.full(img_dk.shape[:2], 255, dtype=np.uint8)
    est_dk_bub = estimate_text_color(img_dk, pts_dk, bubble_mask=bub_dk)
    assert est_dk_bub.has_outline is True
    assert est_dk_bub.confidence == "high"
    assert _max_diff(est_dk_bub.fg, (10, 10, 10)) <= 15
    assert _max_diff(est_dk_bub.bg, (252, 252, 252)) <= 15

    # White text with black outline inside a large white bubble_mask must NOT drop its outline
    bub_lt = np.full(img_lt.shape[:2], 255, dtype=np.uint8)
    est_lt_bub = estimate_text_color(img_lt, pts_lt, bubble_mask=bub_lt)
    assert est_lt_bub.has_outline is True
    assert est_lt_bub.confidence == "high"
    assert _max_diff(est_lt_bub.fg, (250, 250, 250)) <= 15
    assert _max_diff(est_lt_bub.bg, (12, 12, 12)) <= 15


def test_pixel_estimator_ignores_detached_highlight_speck_for_outlined_text():
    img = np.full((260, 140, 3), (72, 58, 86), dtype=np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    glyph = np.zeros((260, 140), dtype=np.uint8)
    cv2.putText(glyph, "HI", (40, 92), font, 1.4, 255, 3, cv2.LINE_AA)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    halo = cv2.dilate((glyph > 127).astype(np.uint8) * 255, k)
    img[halo > 0] = (252, 250, 254)
    img[glyph > 127] = (12, 12, 12)

    # Detached bright highlight caught far below inside the same page_mask (~20% of band area)
    cv2.circle(img, (70, 210), 8, (252, 250, 254), -1)
    page_mask = np.zeros((260, 140), dtype=np.uint8)
    page_mask[halo > 0] = 255
    cv2.circle(page_mask, (70, 210), 8, 255, -1)
    pts = np.array([[28, 42], [112, 42], [112, 228], [28, 228]], dtype=np.int32)

    est = estimate_text_color(img, pts, page_mask=page_mask)
    assert est.has_outline is True
    assert est.confidence == "high"
    assert _max_diff(est.fg, (12, 12, 12)) <= 18
    assert _max_diff(est.bg, (252, 250, 254)) <= 18


def test_pixel_estimator_rejects_closed_loop_counters_and_keeps_ellipsis_outline():
    # Plain text made entirely of closed-loop characters must NOT invert to white-with-black-outline
    img_loops, pts_loops = _render_text_sample(
        (252, 252, 252), (12, 12, 12), text="O8008", font_scale=1.5, thickness=4
    )
    est_loops = estimate_text_color(img_loops, pts_loops)
    assert not est_loops.has_outline
    assert _max_diff(est_loops.fg, (12, 12, 12)) <= 15

    # Black ellipsis dots with white outline over mid-gray art must stay black + white outline
    img_dots = np.full((120, 220, 3), 130, dtype=np.uint8)
    for cx in (60, 95, 130, 165):
        cv2.circle(img_dots, (cx, 60), 10, (250, 250, 250), -1, cv2.LINE_AA)
        cv2.circle(img_dots, (cx, 60), 5, (10, 10, 10), -1, cv2.LINE_AA)
    pts_dots = np.array([[42, 42], [183, 42], [183, 78], [42, 78]], dtype=np.int32)
    est_dots = estimate_text_color(img_dots, pts_dots)
    assert est_dots.has_outline is True
    assert _max_diff(est_dots.fg, (10, 10, 10)) <= 20
    assert _max_diff(est_dots.bg, (250, 250, 250)) <= 20


def test_pixel_estimator_rejects_drop_shadow_black_text_inversion():
    # Bold black lettering with a thin white separation seam + offset black
    # drop-shadow border (common comic emphasis style) must stay black, not
    # invert to white-with-black-outline via the trapped shadow slits.
    h, w = 220, 150
    img = np.full((h, w, 3), (255, 255, 255), dtype=np.uint8)
    base = np.zeros((h, w), dtype=np.uint8)
    for y_off, ch in ((58, "B"), (116, "R"), (174, "8")):
        cv2.putText(base, ch, (46, y_off), cv2.FONT_HERSHEY_SIMPLEX, 1.5, 255, 5, cv2.LINE_AA)
    gap = cv2.warpAffine(base, np.float32([[1, 0, 2], [0, 1, 2]]), (w, h))
    shadow = cv2.warpAffine(base, np.float32([[1, 0, 4], [0, 1, 4]]), (w, h))
    img[shadow > 100] = (20, 20, 20)
    img[gap > 100] = (255, 255, 255)
    img[base > 100] = (15, 15, 15)

    pts = np.array([[30, 10], [120, 10], [120, 196], [30, 196]], dtype=np.int32)
    bub = np.full((h, w), 255, dtype=np.uint8)

    for bm in (None, bub):
        est = estimate_text_color(img, pts, bubble_mask=bm)
        assert not est.has_outline
        assert _max_diff(est.fg, (15, 15, 15)) <= 20
        assert est.bg == (255, 255, 255)


def test_pixel_estimator_rejects_small_speech_bubble_enclosed_inversion():
    # Small white speech bubble enclosed inside padded crop must keep black text
    # rather than mistaking the bubble interior for a white glyph with black outline.
    im_w = np.full((180, 180, 3), 240, dtype=np.uint8)
    cv2.ellipse(im_w, (90, 90), (35, 42), 0, 0, 360, (15, 15, 15), 3)
    cv2.putText(im_w, "AB", (66, 84), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (15, 15, 15), 2, cv2.LINE_AA)
    cv2.putText(im_w, "CD", (66, 112), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (15, 15, 15), 2, cv2.LINE_AA)
    pts = np.array([[62, 62], [118, 62], [118, 120], [62, 120]], dtype=np.int32)
    bm_w = np.zeros((180, 180), dtype=np.uint8)
    cv2.ellipse(bm_w, (90, 90), (34, 41), 0, 0, 360, 255, -1)

    for bm in (None, bm_w):
        est = estimate_text_color(im_w, pts, bubble_mask=bm)
        assert not est.has_outline
        assert _max_diff(est.fg, (15, 15, 15)) <= 25
        assert est.bg == (255, 255, 255)

    # Small white speech bubble floating on a pure black manga background.
    im_w_darkbg = np.full((180, 180, 3), 15, dtype=np.uint8)
    cv2.ellipse(im_w_darkbg, (90, 90), (35, 42), 0, 0, 360, (250, 250, 250), -1)
    cv2.putText(im_w_darkbg, "AB", (66, 84), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (15, 15, 15), 2, cv2.LINE_AA)
    cv2.putText(im_w_darkbg, "CD", (66, 112), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (15, 15, 15), 2, cv2.LINE_AA)
    for bm in (None, bm_w):
        est = estimate_text_color(im_w_darkbg, pts, bubble_mask=bm)
        assert _max_diff(est.fg, (15, 15, 15)) <= 25
        assert _max_diff(est.bg, (250, 250, 250)) <= 25

    # Small black speech bubble with plain white text must keep white text.
    im_b = np.full((180, 180, 3), 245, dtype=np.uint8)
    cv2.ellipse(im_b, (90, 90), (35, 42), 0, 0, 360, (15, 15, 15), -1)
    cv2.putText(im_b, "AB", (66, 84), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (250, 250, 250), 2, cv2.LINE_AA)
    cv2.putText(im_b, "CD", (66, 112), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (250, 250, 250), 2, cv2.LINE_AA)
    for bm in (None, bm_w):
        est = estimate_text_color(im_b, pts, bubble_mask=bm)
        assert _max_diff(est.fg, (250, 250, 250)) <= 25
        assert _max_diff(est.bg, (15, 15, 15)) <= 25

    # Genuine thick single white letter with thin black outline must stay outlined white-on-black,
    # even with a tight page_mask inside a large bubble_mask.
    im_o = np.full((160, 160, 3), 250, dtype=np.uint8)
    g = np.zeros((160, 160), dtype=np.uint8)
    cv2.putText(g, "B", (48, 110), cv2.FONT_HERSHEY_SIMPLEX, 1.8, 255, 12, cv2.LINE_AA)
    halo = cv2.dilate((g > 127).astype(np.uint8) * 255, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    im_o[halo > 0] = (15, 15, 15)
    im_o[g > 127] = (250, 250, 250)
    ys, xs = np.nonzero(halo > 0)
    pts_o = np.array(
        [[xs.min(), ys.min()], [xs.max(), ys.min()], [xs.max(), ys.max()], [xs.min(), ys.max()]],
        dtype=np.int32,
    )
    bub_full = np.full((160, 160), 255, dtype=np.uint8)
    for pm in (None, halo):
        for bm in (None, bub_full):
            est_o = estimate_text_color(im_o, pts_o, page_mask=pm, bubble_mask=bm)
            assert est_o.has_outline is True
            assert _max_diff(est_o.fg, (250, 250, 250)) <= 20
            assert _max_diff(est_o.bg, (15, 15, 15)) <= 20

    # Zero-padding tight box on a solid horizontal bar ("一"/"ー") must NOT flip polarity.
    for bg_c, fg_c in (((252, 252, 252), (12, 12, 12)), ((12, 12, 12), (248, 248, 248))):
        im_bar = np.full((160, 160, 3), bg_c, dtype=np.uint8)
        cv2.rectangle(im_bar, (40, 68), (120, 92), fg_c, -1)
        pts_bar = np.array([[40, 68], [120, 68], [120, 92], [40, 92]], dtype=np.int32)
        est_bar = estimate_text_color(im_bar, pts_bar)
        assert _max_diff(est_bar.fg, fg_c) <= 20


def test_pixel_estimator_ignores_solid_colored_symbol_for_black_text():
    # Thin black text accompanied by a large solid magenta heart inside a white bubble
    img = np.full((220, 110, 3), (255, 255, 255), dtype=np.uint8)
    font = cv2.FONT_HERSHEY_SIMPLEX
    cv2.putText(img, "A", (40, 56), font, 1.0, (6, 6, 6), 2, cv2.LINE_AA)
    cv2.putText(img, "o", (43, 102), font, 0.9, (6, 6, 6), 2, cv2.LINE_AA)
    cv2.putText(img, "c", (43, 144), font, 0.9, (6, 6, 6), 2, cv2.LINE_AA)
    cv2.circle(img, (46, 174), 9, (254, 59, 222), -1, cv2.LINE_AA)
    cv2.circle(img, (60, 174), 9, (254, 59, 222), -1, cv2.LINE_AA)
    tri = np.array([[37, 176], [69, 176], [53, 198]], dtype=np.int32)
    cv2.fillConvexPoly(img, tri, (254, 59, 222), cv2.LINE_AA)
    pts = np.array([[26, 20], [84, 20], [84, 208], [26, 208]], dtype=np.int32)
    bub = np.full(img.shape[:2], 255, dtype=np.uint8)

    est = estimate_text_color(img, pts, bubble_mask=bub)
    assert est.confidence == "high"
    assert _max_diff(est.fg, (6, 6, 6)) <= 20
    assert est.bg == (255, 255, 255)

    # Genuine solid-colored lettering with small black dots must stay colored
    img_col = np.full((140, 220, 3), (255, 255, 255), dtype=np.uint8)
    cv2.putText(img_col, "GO", (36, 94), font, 1.8, (220, 30, 80), 6, cv2.LINE_AA)
    cv2.circle(img_col, (162, 92), 4, (10, 10, 10), -1, cv2.LINE_AA)
    cv2.circle(img_col, (182, 92), 4, (10, 10, 10), -1, cv2.LINE_AA)
    pts_col = np.array([[20, 30], [200, 30], [200, 115], [20, 115]], dtype=np.int32)
    est_col = estimate_text_color(img_col, pts_col)
    assert _max_diff(est_col.fg, (220, 30, 80)) <= 25


def test_pixel_estimator_handles_grayscale_rgba_and_textblocks():
    img_rgb, pts = _render_text_sample((250, 250, 250), (15, 15, 15))
    img_gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)
    img_rgba = np.dstack([img_rgb, np.full(img_gray.shape, 255, dtype=np.uint8)])

    est_gray = estimate_text_color(img_gray, pts)
    est_rgba = estimate_text_color(img_rgba, pts)
    assert _max_diff(est_gray.fg, (15, 15, 15)) <= 15
    assert _max_diff(est_rgba.fg, (15, 15, 15)) <= 15

    q = Quadrilateral(pts=pts, text="HELLO", prob=0.95)
    q.fg_r, q.fg_g, q.fg_b = 123, 200, 50
    apply_pixel_text_colors(img_rgb, [q])
    assert _max_diff((q.fg_r, q.fg_g, q.fg_b), (15, 15, 15)) <= 15
    assert (q.bg_r, q.bg_g, q.bg_b) == (255, 255, 255)

    tb = TextBlock(lines=[pts], texts=["HELLO"], font_size=36)
    apply_pixel_text_colors(img_rgb, [tb])
    assert _max_diff(tuple(int(x) for x in tb.fg_colors), (15, 15, 15)) <= 15


def test_model_48px_color_estimator_batches_falls_back_and_desaturates():
    assert Model48pxColorEstimator._MODEL_SUB_DIR == "ocr"
    assert Model48pxColorEstimator._MODEL_MAPPING["model"]["url"][0].endswith("ocr_ar_48px.ckpt")
    assert Model48pxColorEstimator._MODEL_MAPPING["dict"]["url"][0].endswith("alphabet-all-v7.txt")

    batch_sizes = []

    class FakeColorModel:
        dictionary = ["<S>", "あ", "</S>"]

        def infer_beam_batch_tensor(self, image_tensor, widths, beams_k=5, max_seq_length=255):
            n = image_tensor.shape[0]
            batch_sizes.append(n)
            out = []
            for _ in range(n):
                pred_chars = torch.tensor([0, 1, 2])
                fg_pred = torch.tensor([[0.0, 0.0, 0.0], [0.8, 0.1, 0.2], [0.0, 0.0, 0.0]])
                bg_pred = torch.tensor([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0], [0.0, 0.0, 0.0]])
                fg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                bg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                out.append((pred_chars, 0.99, fg_pred, bg_pred, fg_ind, bg_ind))
            return out

    estimator = Model48pxColorEstimator.__new__(Model48pxColorEstimator)
    estimator.logger = SimpleNamespace(debug=lambda *a, **k: None)
    estimator.model = FakeColorModel()
    estimator.device = "cpu"
    estimator.use_gpu = False

    img = np.full((300, 300, 3), 255, dtype=np.uint8)
    img[20:40, 20:100] = (204, 25, 51)
    img[90:110, 20:120] = (204, 25, 51)
    img[160:180, 20:140] = (204, 25, 51)
    quads = [
        Quadrilateral(pts=np.array([[10, 10], [110, 10], [110, 50], [10, 50]]), text="a", prob=0.9),
        Quadrilateral(pts=np.array([[10, 80], [130, 80], [130, 120], [10, 120]]), text="b", prob=0.9),
        Quadrilateral(pts=np.array([[10, 150], [150, 150], [150, 190], [10, 190]]), text="c", prob=0.9),
    ]

    estimator.estimate_batch(img, quads)
    assert batch_sizes == [3]
    for q in quads:
        assert (q.fg_r, q.fg_g, q.fg_b) == (204, 25, 51)
        assert (q.bg_r, q.bg_g, q.bg_b) == (255, 255, 255)

    # Batch failure must run per-region fallback outside the except block
    fallback_calls = []

    class FailingColorModel:
        def infer_beam_batch_tensor(self, *args, **kwargs):
            raise RuntimeError("cuda oom")

    def fake_single(image_arg, q_arg, dir_arg):
        fallback_calls.append((q_arg, dir_arg, sys.exc_info()[1]))
        q_arg.fg_r = q_arg.fg_g = q_arg.fg_b = 12
        q_arg.bg_r = q_arg.bg_g = q_arg.bg_b = 240

    estimator.model = FailingColorModel()
    estimator._estimate_single = fake_single
    estimator.estimate_batch(img, quads)
    assert len(fallback_calls) == 3
    assert all(active_exc is None for _q, _dir, active_exc in fallback_calls)
    for q in quads:
        assert (q.fg_r, q.fg_g, q.fg_b) == (12, 12, 12)
        assert (q.bg_r, q.bg_g, q.bg_b) == (240, 240, 240)

    # Achromatic crops desaturate slight neural tint drift while chromatic crops preserve it
    class DriftingColorModel:
        dictionary = ["<S>", "あ", "</S>"]

        def infer_beam_batch_tensor(self, image_tensor, widths, beams_k=5, max_seq_length=255):
            out = []
            for _ in range(image_tensor.shape[0]):
                pred_chars = torch.tensor([0, 1, 2])
                fg_pred = torch.tensor([[0.0, 0.0, 0.0], [17 / 255, 15 / 255, 22 / 255], [0.0, 0.0, 0.0]])
                bg_pred = torch.tensor([[0.0, 0.0, 0.0], [232 / 255, 240 / 255, 210 / 255], [0.0, 0.0, 0.0]])
                fg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                bg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                out.append((pred_chars, 0.99, fg_pred, bg_pred, fg_ind, bg_ind))
            return out

    estimator.model = DriftingColorModel()
    gray_img = np.full((120, 200, 3), 240, dtype=np.uint8)
    gray_img[30:70, 30:170] = 20
    q_gray = Quadrilateral(pts=np.array([[20, 20], [180, 20], [180, 80], [20, 80]]), text="あ", prob=0.9)
    estimator.estimate_batch(gray_img, [q_gray])
    assert q_gray.fg_r == q_gray.fg_g == q_gray.fg_b
    assert q_gray.bg_r == q_gray.bg_g == q_gray.bg_b
    assert q_gray.bg_r >= 225

    color_img = gray_img.copy()
    color_img[30:70, 30:170] = (232, 40, 120)
    q_color = Quadrilateral(pts=np.array([[20, 20], [180, 20], [180, 80], [20, 80]]), text="あ", prob=0.9)
    estimator.estimate_batch(color_img, [q_color])
    assert (q_color.fg_r, q_color.fg_g, q_color.fg_b) == (17, 15, 22)
    assert (q_color.bg_r, q_color.bg_g, q_color.bg_b) == (232, 240, 210)


def test_select_48px_color_quad_prefers_largest_matching_subline():
    parent = Quadrilateral(pts=np.array([[0, 0], [200, 0], [200, 200], [0, 200]]), text="", prob=1.0)
    sub_small = Quadrilateral(pts=np.array([[10, 10], [60, 10], [60, 30], [10, 30]]), text="", prob=1.0)
    sub_large = Quadrilateral(pts=np.array([[10, 60], [180, 60], [180, 90], [10, 90]]), text="", prob=1.0)
    parent.sub_textlines = [sub_small, sub_large]
    assert select_48px_color_quad(parent, "h") is sub_large


def test_non_48px_ocr_backends_have_no_embedded_48px_color_models():
    for cls in (
        ModelHayaiOCR,
        ModelPaddleOCRVL,
        ModelPaddleOCR,
        ModelPaddleOCRKorean,
        ModelPaddleOCRLatin,
        ModelPaddleOCRThai,
        BaseAPIOCR,
        ModelOpenAIOCR,
        ModelGeminiOCR,
        ModelMangaOCR,
    ):
        mapping = cls._MODEL_MAPPING
        for key, entry in mapping.items():
            urls = entry.get("url", [])
            if isinstance(urls, str):
                urls = [urls]
            for url in urls:
                assert "ocr_ar_48px.ckpt" not in url, f"{cls.__name__}.{key} still references ocr_ar_48px.ckpt"
                assert "alphabet-all-v7.txt" not in url, f"{cls.__name__}.{key} still references alphabet-all-v7.txt"

    assert BaseAPIOCR._MODEL_MAPPING == {}
    assert "manga_ocr_model" in ModelMangaOCR._MODEL_MAPPING


def test_manga_ocr_runs_standalone_without_48px_model():
    ocr = ModelMangaOCR.__new__(ModelMangaOCR)
    ocr.logger = SimpleNamespace(info=lambda *a, **k: None, debug=lambda *a, **k: None)
    ocr.use_gpu = False

    call_responses = iter([("こんにちは", 0.92), ("低置信度", 0.05)])
    ocr.mocr = lambda _pil_img, return_prob=False: next(call_responses)

    img = np.full((120, 200, 3), 255, dtype=np.uint8)
    quads = [
        Quadrilateral(pts=np.array([[10, 10], [100, 10], [100, 40], [10, 40]]), text="", prob=1.0),
        Quadrilateral(pts=np.array([[10, 60], [100, 60], [100, 90], [10, 90]]), text="", prob=1.0),
    ]
    res = asyncio.run(ocr._infer(img, quads, OcrConfig(ocr=Ocr.mocr, prob=0.2)))
    assert len(res) == 2
    assert res[0].text == "こんにちは"
    assert res[0].prob == pytest.approx(0.92)
    assert getattr(res[0], "_has_native_color", False) is False
    assert res[1].text == ""
    assert res[1].prob == pytest.approx(0.05)


def test_internal_manga_ocr_beam_search_prob_uses_beam_indices():
    from manga_translator.ocr.model_manga_ocr import InternalMangaOcr

    mocr = InternalMangaOcr.__new__(InternalMangaOcr)
    mocr.device = "cpu"
    mocr.tokenizer = SimpleNamespace(
        all_special_ids=[0, 2, 3],
        eos_token_id=3,
        sep_token_id=3,
        decode=lambda _ids, skip_special_tokens=True: "テスト",
    )

    # Beam 0 has terrible logit for token 5 at step 1, while winning beam 2 has high logit.
    step0 = torch.full((4, 10), -10.0)
    step0[0, 4] = 10.0  # winning beam 0 picks tok 4
    step1 = torch.full((4, 10), -10.0)
    step1[2, 5] = 10.0  # winning beam 2 picks tok 5 (beam 0 has -10.0!)
    step2 = torch.full((4, 10), -10.0)
    step2[1, 3] = 10.0  # EOS on beam 1

    fake_outputs = SimpleNamespace(
        sequences=torch.tensor([[2, 4, 5, 3]]),
        scores=(step0, step1, step2),
        beam_indices=torch.tensor([[0, 2, 1]], dtype=torch.int32),
    )

    class FakeModel:
        def generate(self, pixel_values, **kwargs):
            return fake_outputs

        def compute_transition_scores(self, sequences, scores, beam_indices=None, normalize_logits=False):
            # Mimic HuggingFace compute_transition_scores along beam_indices
            vals = []
            for t, step_logits in enumerate(scores):
                b = int(beam_indices[0, t].item()) if beam_indices is not None else 0
                tok = int(sequences[0, t + 1].item())
                lp = torch.log_softmax(step_logits[b].float(), dim=-1)[tok]
                vals.append(lp)
            return torch.stack(vals).unsqueeze(0)

    mocr.model = FakeModel()
    mocr.processor = lambda _img, return_tensors="pt": SimpleNamespace(
        pixel_values=torch.zeros((1, 3, 224, 224))
    )

    from PIL import Image

    txt, prob = mocr(Image.new("RGB", (32, 32), (255, 255, 255)), return_prob=True)
    assert txt == "テスト"
    assert prob > 0.99

    # Also verify fallback path (without compute_transition_scores) still respects beam_indices
    mocr.model = SimpleNamespace(generate=lambda _pv, **kwargs: fake_outputs)
    txt_fb, prob_fb = mocr(Image.new("RGB", (32, 32), (255, 255, 255)), return_prob=True)
    assert txt_fb == "テスト"
    assert prob_fb > 0.99


def test_text_color_dispatch_skip_native_and_translator_integration(monkeypatch):
    img, pts = _render_text_sample((250, 250, 250), (200, 20, 30))

    # 1. image mode: zero model cache, replaces even native-colored 48px boxes
    q_native = Quadrilateral(pts=pts, text="HELLO", prob=0.95, fg_r=10, fg_g=10, fg_b=10, bg_r=100, bg_g=100, bg_b=100)
    q_native._has_native_color = True
    text_color_cache.clear()
    asyncio.run(prepare_text_color(TextColorMode.image, device="cpu"))
    assert text_color_cache == {}

    translator = MangaTranslator(params={})
    cfg_image = Config(ocr=OcrConfig(ocr=Ocr.ocr48px, text_color_mode=TextColorMode.image))
    assert translator._needs_standalone_48px_text_color(cfg_image) is False
    ctx = Context(img_rgb=img, textlines=[q_native], mask_raw=None, bubble_mask=None)
    asyncio.run(translator._run_text_color(cfg_image, ctx))
    assert _max_diff((q_native.fg_r, q_native.fg_g, q_native.fg_b), (200, 20, 30)) <= 20
    assert text_color_cache == {}

    # 2. 48px mode with all native-colored textlines: skips estimator without loading model
    called = []

    class SpyEstimator:
        async def load(self, device):
            called.append(("load", device))

        async def infer(self, image, targets):
            called.append(("infer", len(targets)))
            for t in targets:
                t.fg_r, t.fg_g, t.fg_b = 77, 88, 99
                t.bg_r, t.bg_g, t.bg_b = 200, 210, 220
            return targets

        async def unload(self):
            called.append(("unload",))

    monkeypatch.setattr(
        "manga_translator.text_color.get_text_color_estimator",
        lambda _mode: SpyEstimator(),
    )

    q_already = Quadrilateral(pts=pts, text="A", prob=0.9, fg_r=11, fg_g=22, fg_b=33, bg_r=240, bg_g=240, bg_b=240)
    q_already._has_native_color = True
    cfg_48 = Config(ocr=OcrConfig(ocr=Ocr.ocr48px, text_color_mode=TextColorMode.ocr48px))
    assert translator._needs_standalone_48px_text_color(cfg_48) is False
    ctx_48 = Context(img_rgb=img, textlines=[q_already], mask_raw=None, bubble_mask=None)
    asyncio.run(translator._run_text_color(cfg_48, ctx_48))
    assert called == []
    assert (q_already.fg_r, q_already.fg_g, q_already.fg_b) == (11, 22, 33)

    # 3. 48px mode with hybrid (1 native + 1 non-native): runs estimator ONLY on the non-native box
    q_non_native = Quadrilateral(pts=pts, text="B", prob=0.9)
    q_non_native._has_native_color = False
    cfg_hybrid = Config(
        ocr=OcrConfig(
            ocr=Ocr.ocr48px,
            use_hybrid_ocr=True,
            secondary_ocr=Ocr.hayai_ocr,
            text_color_mode=TextColorMode.ocr48px,
        )
    )
    assert translator._needs_standalone_48px_text_color(cfg_hybrid) is True
    ctx_hybrid = Context(img_rgb=img, textlines=[q_already, q_non_native], mask_raw=None, bubble_mask=None)
    asyncio.run(translator._run_text_color(cfg_hybrid, ctx_hybrid))
    assert called == [("load", translator.device), ("infer", 1)]
    assert (q_already.fg_r, q_already.fg_g, q_already.fg_b) == (11, 22, 33)
    assert (q_non_native.fg_r, q_non_native.fg_g, q_non_native.fg_b) == (77, 88, 99)

    # 4. Forced render.font_color overrides must be preserved
    q_forced = Quadrilateral(pts=pts, text="C", prob=0.9)
    cfg_forced = Config(
        ocr=OcrConfig(ocr=Ocr.hayai_ocr, text_color_mode=TextColorMode.image),
        render=RenderConfig(font_color="00FF00:112233"),
    )
    ctx_forced = Context(img_rgb=img, textlines=[q_forced], mask_raw=None, bubble_mask=None)
    asyncio.run(translator._run_text_color(cfg_forced, ctx_forced))
    assert (q_forced.fg_r, q_forced.fg_g, q_forced.fg_b) == (0, 255, 0)
    assert (q_forced.bg_r, q_forced.bg_g, q_forced.bg_b) == (17, 34, 51)

    # 5. Unload clears cache
    text_color_cache[TextColorMode.ocr48px] = SpyEstimator()
    asyncio.run(unload_text_color(TextColorMode.ocr48px))
    assert TextColorMode.ocr48px not in text_color_cache
    assert ("unload",) in called


def test_text_color_48px_reloads_when_device_changes(monkeypatch):
    events = []

    class DeviceTrackingEstimator:
        def __init__(self):
            self.device = None
            self._loaded = False

        def is_loaded(self):
            return self._loaded

        @staticmethod
        def resolve_device(device):
            return device

        async def load(self, device):
            events.append(("load", device))
            self.device = device
            self._loaded = True

        async def reload(self, device):
            events.append(("reload", device))
            self.device = device
            self._loaded = True

        async def infer(self, image, targets):
            events.append(("infer", self.device, len(targets)))
            return targets

    estimator = DeviceTrackingEstimator()
    monkeypatch.setattr(
        "manga_translator.text_color.get_text_color_estimator",
        lambda _mode: estimator,
    )

    img = np.full((64, 64, 3), 255, dtype=np.uint8)
    q = Quadrilateral(pts=np.array([[4, 4], [60, 4], [60, 40], [4, 40]]), text="A", prob=0.9)

    asyncio.run(dispatch_text_color(TextColorMode.ocr48px, img, [q], device="cpu"))
    asyncio.run(dispatch_text_color(TextColorMode.ocr48px, img, [q], device="cpu"))
    asyncio.run(dispatch_text_color(TextColorMode.ocr48px, img, [q], device="cuda"))

    assert events == [
        ("load", "cpu"),
        ("infer", "cpu", 1),
        ("load", "cpu"),
        ("infer", "cpu", 1),
        ("reload", "cuda"),
        ("infer", "cuda", 1),
    ]


def test_text_color_mode_config_validation_and_locales():
    assert OcrConfig().text_color_mode is TextColorMode.image
    assert OcrSettings().text_color_mode == "image"
    assert AppSettings().ocr.text_color_mode == "image"
    assert OcrConfig(text_color_mode="48px").text_color_mode is TextColorMode.ocr48px
    assert OcrSettings(text_color_mode="48px").text_color_mode == "48px"

    with pytest.raises(ValueError):
        OcrSettings(text_color_mode="invalid_mode")

    locales_dir = Path(__file__).resolve().parents[1] / "desktop_qt_ui" / "locales"
    required_keys = {
        "label_text_color_mode",
        "text_color_mode_image",
        "text_color_mode_48px",
        "desc_ocr_text_color_mode",
    }
    for path in sorted(locales_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert required_keys.issubset(data.keys()), f"Missing text_color_mode keys in {path.name}"

    layout_path = Path(__file__).resolve().parents[1] / "desktop_qt_ui" / "ui" / "main_page" / "settings_tab_layout.json"
    layout = json.loads(layout_path.read_text(encoding="utf-8"))
    ocr_tab = next(tab for tab in layout["tabs"] if tab["title"] == "OCR")
    items = ocr_tab["items"]
    advanced_idx = next(
        i for i, item in enumerate(items) if isinstance(item, dict) and item.get("kind") == "divider" and item.get("title") == "Advanced"
    )
    assert items.index("ocr.text_color_mode") > advanced_idx


def test_pixel_estimator_bubble_mask_prevents_narrow_bubble_inversion():
    # 1. Narrow vertical white speech bubble on pitch-black background (matching
    #    both exact and coarse +3px RF-DETR 480->1920 bubble masks, with tight,
    #    wide-dilated, or absent page_mask) must keep black ink.
    img = np.full((240, 180, 3), 12, dtype=np.uint8)
    cv2.ellipse(img, (90, 120), (20, 56), 0, 0, 360, (252, 252, 252), -1)
    cv2.ellipse(img, (90, 120), (20, 56), 0, 0, 360, (10, 10, 10), 4)
    for y, ch in ((96, "H"), (126, "A"), (154, "O")):
        cv2.putText(img, ch, (77, y), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (10, 10, 10), 3, cv2.LINE_AA)
    pts = np.array([[71, 68], [109, 68], [109, 168], [71, 168]], dtype=np.int32)
    pm = np.zeros((240, 180), dtype=np.uint8)
    for y, ch in ((96, "H"), (126, "A"), (154, "O")):
        cv2.putText(pm, ch, (77, y), cv2.FONT_HERSHEY_SIMPLEX, 0.85, 255, 7, cv2.LINE_AA)
    pm_koharu = cv2.dilate(pm, np.ones((9, 9), dtype=np.uint8))
    pm_wide = cv2.dilate(pm, np.ones((17, 17), dtype=np.uint8))

    bm_exact = np.zeros((240, 180), dtype=np.uint8)
    cv2.ellipse(bm_exact, (90, 120), (18, 54), 0, 0, 360, 255, -1)
    # Adjacent dark bubble nearby in the same bubble_mask must NOT contaminate this bubble.
    cv2.ellipse(bm_exact, (152, 120), (22, 54), 0, 0, 360, 255, -1)

    bm_coarse = np.zeros((240, 180), dtype=np.uint8)
    cv2.ellipse(bm_coarse, (90, 120), (23, 59), 0, 0, 360, 255, -1)
    cv2.ellipse(bm_coarse, (152, 120), (22, 54), 0, 0, 360, 255, -1)

    for bm_name, bm_arg in (("exact", bm_exact), ("coarse", bm_coarse)):
        for pm_name, pm_arg in (("none", None), ("koharu", pm_koharu), ("wide", pm_wide)):
            est = estimate_text_color(img, pts, page_mask=pm_arg, bubble_mask=bm_arg)
            assert _max_diff(est.fg, (10, 10, 10)) <= 25, f"{bm_name}/{pm_name} -> {est}"
            assert _max_diff(est.bg, (252, 252, 252)) <= 25

    # 2. Narrow white bubble split into 2 fragments by a horizontal stroke touching
    #    both walls must still reject enclosed-outline inversion when bubble_mask is present.
    img_split = img.copy()
    cv2.line(img_split, (70, 118), (110, 118), (10, 10, 10), 4)
    for bm_arg in (bm_exact, bm_coarse):
        for pm_arg in (None, pm_koharu):
            est_sp = estimate_text_color(img_split, pts, page_mask=pm_arg, bubble_mask=bm_arg)
            assert _max_diff(est_sp.fg, (10, 10, 10)) <= 25, f"split -> {est_sp}"

    # 3. Narrow black speech bubble on bright white page must keep white ink.
    img_bk = np.full((240, 180, 3), 250, dtype=np.uint8)
    cv2.ellipse(img_bk, (90, 120), (20, 56), 0, 0, 360, (14, 14, 14), -1)
    for y, ch in ((96, "H"), (126, "A"), (154, "O")):
        cv2.putText(img_bk, ch, (77, y), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (250, 250, 250), 3, cv2.LINE_AA)
    for bm_arg in (bm_exact, bm_coarse):
        for pm_arg in (None, pm_koharu):
            est_bk = estimate_text_color(img_bk, pts, page_mask=pm_arg, bubble_mask=bm_arg)
            assert _max_diff(est_bk.fg, (250, 250, 250)) <= 25, f"black bubble -> {est_bk}"
            assert _max_diff(est_bk.bg, (14, 14, 14)) <= 25

    # 4. Genuine white text with black outline inside a medium white speech bubble
    #    must remain outlined white-on-black (not suppressed by the bubble guard).
    img_ol = np.full((200, 200, 3), 20, dtype=np.uint8)
    cv2.ellipse(img_ol, (100, 100), (62, 74), 0, 0, 360, (252, 252, 252), -1)
    cv2.ellipse(img_ol, (100, 100), (62, 74), 0, 0, 360, (12, 12, 12), 3)
    g = np.zeros((200, 200), dtype=np.uint8)
    cv2.putText(g, "B", (76, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.8, 255, 11, cv2.LINE_AA)
    halo = cv2.dilate((g > 127).astype(np.uint8) * 255, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    img_ol[halo > 0] = (12, 12, 12)
    img_ol[g > 127] = (252, 252, 252)
    ys, xs = np.nonzero(halo > 0)
    pts_ol = np.array(
        [[xs.min(), ys.min()], [xs.max(), ys.min()], [xs.max(), ys.max()], [xs.min(), ys.max()]],
        dtype=np.int32,
    )
    bm_ol = np.zeros((200, 200), dtype=np.uint8)
    cv2.ellipse(bm_ol, (100, 100), (60, 72), 0, 0, 360, 255, -1)
    est_ol = estimate_text_color(img_ol, pts_ol, page_mask=halo, bubble_mask=bm_ol)
    assert est_ol.has_outline is True
    assert _max_diff(est_ol.fg, (252, 252, 252)) <= 20
    assert _max_diff(est_ol.bg, (12, 12, 12)) <= 20

    # 5. Plain black closed-loop characters ("O8OD" / "1回目♡"-like counters) inside a
    #    narrow white speech bubble on a pitch-black background must NOT bypass
    #    Stage 1's anti-counter guard just because the outer crop border is black.
    for rx_cnt, check_nobm in ((36, False), (46, True)):
        img_cnt = np.full((340, 220, 3), 15, dtype=np.uint8)
        cv2.ellipse(img_cnt, (110, 170), (rx_cnt, 148), 0, 0, 360, (252, 252, 252), -1)
        cv2.ellipse(img_cnt, (110, 170), (rx_cnt, 148), 0, 0, 360, (10, 10, 10), 4)
        for y, ch in ((108, "O"), (166, "8"), (224, "O"), (276, "D")):
            cv2.putText(img_cnt, ch, (90, y), cv2.FONT_HERSHEY_SIMPLEX, 1.45, (10, 10, 10), 5, cv2.LINE_AA)
        pts_cnt = np.array([[110 - rx_cnt + 4, 62], [110 + rx_cnt - 4, 62], [110 + rx_cnt - 4, 290], [110 - rx_cnt + 4, 290]], dtype=np.int32)
        bm_cnt = np.zeros((340, 220), dtype=np.uint8)
        cv2.ellipse(bm_cnt, (110, 170), (rx_cnt - 2, 146), 0, 0, 360, 255, -1)
        bm_text_only = np.zeros((340, 220), dtype=np.uint8)
        cv2.ellipse(bm_text_only, (110, 170), (rx_cnt - 5, 142), 0, 0, 360, 255, -1)
        pm_cnt = np.zeros((340, 220), dtype=np.uint8)
        pm_cnt[(img_cnt[:, :, 0] < 128) & (bm_text_only > 0)] = 255
        pm_cnt = cv2.dilate(pm_cnt, np.ones((9, 9), dtype=np.uint8))
        bm_cases = (bm_cnt, None) if check_nobm else (bm_cnt,)
        for bm_arg in bm_cases:
            est_cnt = estimate_text_color(img_cnt, pts_cnt, page_mask=pm_cnt, bubble_mask=bm_arg)
            assert not est_cnt.has_outline, f"rx={rx_cnt} bm={bm_arg is not None} -> {est_cnt}"
            assert _max_diff(est_cnt.fg, (10, 10, 10)) <= 20
            assert est_cnt.bg == (255, 255, 255)


def test_pixel_estimator_recovers_colored_text_hidden_by_border_escaping_gutter():
    # 1. Coral-red text (mid luma ~137) with white outline spanning a white speech
    #    bubble (top-left), pitch-black webtoon gutter (top-right), and warm-orange
    #    panel art (bottom). 2-class grayscale Otsu splits the black gutter from
    #    everything else; peeling the border-escaping black slab must recover the
    #    coral-red fill and white outline instead of returning black ink.
    img = np.zeros((220, 280, 3), dtype=np.uint8)
    cv2.ellipse(img, (75, 45), (115, 95), 0, 0, 360, (254, 254, 254), -1)
    img[145:, :] = (232, 168, 92)

    glyph = np.zeros((220, 280), dtype=np.uint8)
    cv2.putText(glyph, "Your face", (64, 118), cv2.FONT_HERSHEY_SIMPLEX, 0.95, 255, 3, cv2.LINE_AA)
    cv2.putText(glyph, "is so red...", (58, 158), cv2.FONT_HERSHEY_SIMPLEX, 0.95, 255, 3, cv2.LINE_AA)
    outline = cv2.dilate(
        (glyph > 127).astype(np.uint8) * 255,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)),
    )
    img[outline > 0] = (255, 252, 248)
    img[glyph > 127] = (210, 105, 90)

    pts = np.array([[52, 86], [236, 86], [236, 174], [52, 174]], dtype=np.float32)
    pm_rect = np.zeros((220, 280), dtype=np.uint8)
    pm_rect[88:172, 54:234] = 255
    for pm_arg in (None, pm_rect):
        est = estimate_text_color(img, pts, page_mask=pm_arg, font_size=26.0)
        assert est.has_outline is True, f"pm={pm_arg is not None} -> {est}"
        assert _max_diff(est.fg, (210, 105, 90)) <= 25, f"pm={pm_arg is not None} -> {est}"
        assert _max_diff(est.bg, (255, 252, 248)) <= 25, f"pm={pm_arg is not None} -> {est}"

    # 2. Mirror tri-modal scene: medium-bright green text on dark art invaded by
    #    a pure-white panel gutter on the right must still recover green ink.
    mir = np.full((180, 260, 3), 24, dtype=np.uint8)
    mir[:, 175:] = 254
    mir[125:, :] = (80, 60, 50)
    cv2.putText(mir, "WOW!", (40, 105), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (14, 14, 14), 11, cv2.LINE_AA)
    cv2.putText(mir, "WOW!", (40, 105), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (150, 210, 95), 4, cv2.LINE_AA)
    est_mir = estimate_text_color(
        mir,
        np.array([[32, 55], [205, 55], [205, 125], [32, 125]], dtype=np.float32),
        font_size=36.0,
    )
    assert _max_diff(est_mir.fg, (150, 210, 95)) <= 30, f"mirror -> {est_mir}"

    # 3. Adversarial guard: a large black glyph flush with the page edge over a
    #    two-tone gray/white background must keep black ink (never peel the glyph).
    adv = np.full((120, 160, 3), 245, dtype=np.uint8)
    adv[:60, :] = 175
    cv2.putText(adv, "A", (0, 95), cv2.FONT_HERSHEY_SIMPLEX, 3.4, (12, 12, 12), 14, cv2.LINE_AA)
    est_adv = estimate_text_color(
        adv,
        np.array([[0, 0], [110, 0], [110, 105], [0, 105]], dtype=np.float32),
    )
    assert _max_diff(est_adv.fg, (12, 12, 12)) <= 25, f"page-edge black -> {est_adv}"
