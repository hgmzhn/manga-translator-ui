import _bootstrap  # noqa: F401

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from manga_translator.manga_translator import MangaTranslator
from manga_translator.mask_refinement import dilate_mask_simple
from manga_translator.mask_refinement import text_mask_utils as tmu
from manga_translator.utils import replace_translation as rt


def _single_pixel_mask(size=128):
    mask = np.zeros((size, size), dtype=np.uint8)
    c = size // 2
    mask[c, c] = 255
    return mask, c


def test_dilate_mask_simple_bounds_default_offset_to_ellipse():
    mask, c = _single_pixel_mask(128)

    out = dilate_mask_simple(mask, dilation_offset=70, kernel_size=3, apply_kernel=True)

    assert out.dtype == np.uint8
    assert out.shape == mask.shape
    ys, xs = np.nonzero(out)
    radius_y = int(max(abs(ys - c)))
    radius_x = int(max(abs(xs - c)))
    # 70 * 0.3 -> diameter 21 (radius 10) + kernel_size 3 (radius 1) = 11px ellipse,
    # instead of the old 23-iteration 47x47 square blow-up.
    assert radius_y == 11
    assert radius_x == 11
    # Elliptical corner must stay 0 (square would fill (c-11, c-11))
    assert out[c - radius_y, c - radius_x] == 0


@pytest.mark.parametrize("kernel_size", [0, 1, -3, None])
@pytest.mark.parametrize("dilation_offset", [-20, 0, 20, 70])
def test_dilate_mask_simple_handles_edge_parameters_without_crashing(kernel_size, dilation_offset):
    mask, c = _single_pixel_mask(64)

    out = dilate_mask_simple(
        mask,
        dilation_offset=dilation_offset,
        kernel_size=kernel_size,
        apply_kernel=True,
    )

    assert out is not None
    assert out.dtype == np.uint8
    assert out.shape == mask.shape
    assert out[c, c] == 255
    if dilation_offset <= 0:
        assert int(np.count_nonzero(out)) == 1


def test_dilate_mask_simple_handles_none_empty_and_shape_resize():
    assert dilate_mask_simple(None, dilation_offset=70, kernel_size=3) is None

    empty = np.zeros((0, 0), dtype=np.uint8)
    assert dilate_mask_simple(empty, dilation_offset=70, kernel_size=3).shape == (0, 0)

    zeros = np.zeros((32, 32), dtype=np.uint8)
    out_zero = dilate_mask_simple(zeros, dilation_offset=70, kernel_size=3)
    assert int(np.count_nonzero(out_zero)) == 0

    small_bool = np.zeros((32, 32), dtype=bool)
    small_bool[16, 16] = True
    resized = dilate_mask_simple(
        small_bool,
        dilation_offset=0,
        kernel_size=1,
        target_shape=(64, 64),
        apply_kernel=True,
    )
    assert resized.shape == (64, 64)
    assert resized.dtype == np.uint8
    assert int(np.count_nonzero(resized)) > 0


def test_complete_mask_core_tolerates_non_positive_kernel_size(monkeypatch):
    monkeypatch.setattr(tmu, "refine_mask", lambda img_region, cc_region: cc_region)
    img = np.full((64, 64, 3), 255, dtype=np.uint8)
    mask = np.zeros((64, 64), dtype=np.uint8)
    mask[20:36, 20:36] = 255
    line = tmu.Quadrilateral(
        np.asarray([[16, 16], [40, 16], [40, 40], [16, 40]], dtype=np.float32),
        "",
        1.0,
    )

    out_k0 = tmu._complete_mask_core(
        img, mask.copy(), [line], dilation_offset=10, kernel_size=0, show_progress=False
    )
    out_k1 = tmu._complete_mask_core(
        img, mask.copy(), [line], dilation_offset=10, kernel_size=1, show_progress=False
    )
    assert out_k0 is not None
    assert out_k1 is not None
    assert np.array_equal(out_k0, out_k1)


def test_translator_fallback_simple_mask_dilation_is_safe():
    mask, c = _single_pixel_mask(64)
    translator = SimpleNamespace(kernel_size=3)
    ctx = SimpleNamespace(mask_raw=mask, img_rgb=np.zeros((64, 64, 3), dtype=np.uint8))

    cfg_zero_k = SimpleNamespace(kernel_size=0, mask_dilation_offset=70)
    out = MangaTranslator._fallback_simple_mask_dilation(translator, cfg_zero_k, ctx)
    assert out.shape == (64, 64)
    ys, xs = np.nonzero(out)
    assert int(max(abs(ys - c))) == 10
    assert int(max(abs(xs - c))) == 10

    cfg_neg = SimpleNamespace(kernel_size=3, mask_dilation_offset=-15)
    out_neg = MangaTranslator._fallback_simple_mask_dilation(translator, cfg_neg, ctx)
    assert out_neg[c, c] == 255
    assert int(max(abs(np.nonzero(out_neg)[0] - c))) == 1

    ctx_none = SimpleNamespace(mask_raw=None, img_rgb=np.zeros((64, 64, 3), dtype=np.uint8))
    assert MangaTranslator._fallback_simple_mask_dilation(translator, cfg_zero_k, ctx_none) is None


def test_replace_translation_normal_inpainter_does_not_double_dilate():
    refined_mask, c = _single_pixel_mask(128)
    refined_mask[c - 4 : c + 5, c - 4 : c + 5] = 255
    expected = refined_mask.copy()
    calls = []

    class DummyTranslator:
        verbose = False
        device = "cpu"

        async def _run_mask_refinement(self, config, ctx):
            calls.append((config.mask_dilation_offset, config.kernel_size))
            return refined_mask.copy()

    # Even with kernel_size=1 (which previously crashed with ZeroDivisionError) and offset=70,
    # the normal inpainter branch must keep the refined mask untouched.
    cfg = SimpleNamespace(kernel_size=1, mask_dilation_offset=70)
    ctx = SimpleNamespace(img_rgb=np.zeros((128, 128, 3), dtype=np.uint8), mask_raw=None, mask=None)

    asyncio.run(rt._prepare_replace_inpaint_mask(DummyTranslator(), cfg, ctx, is_none_inpainter=False))

    assert calls == [(70, 1)]
    assert ctx.mask_is_refined is True
    assert np.array_equal(ctx.mask, expected)
    assert np.array_equal(ctx.mask_raw, expected)


def test_replace_translation_none_inpainter_applies_safe_bounded_dilation(monkeypatch):
    import sys

    base_mask, c = _single_pixel_mask(128)

    class DummyDetector:
        def is_loaded(self):
            return True

    async def fake_detect(detector, img_rgb, detect_size=1536, verbose=False):
        return [], base_mask.copy(), base_mask.copy()

    import manga_translator.detection as det_mod

    monkeypatch.setattr(det_mod, "get_detector", lambda _d: DummyDetector())
    monkeypatch.setitem(
        sys.modules,
        "manga_translator.utils.ctd_replace",
        SimpleNamespace(detect_for_replace_translation=fake_detect),
    )

    translator = SimpleNamespace(device="cpu", verbose=False)

    # kernel_size=1 + offset=70 used to raise ZeroDivisionError; kernel_size=3 + offset=70
    # used to run 35 square iterations (radius 35px). Now bounded to 10px ellipse.
    cfg = SimpleNamespace(
        kernel_size=1,
        mask_dilation_offset=70,
        detector=SimpleNamespace(detection_size=1536),
    )
    ctx = SimpleNamespace(img_rgb=np.zeros((128, 128, 3), dtype=np.uint8), mask_raw=None, mask=None)
    asyncio.run(rt._prepare_replace_inpaint_mask(translator, cfg, ctx, is_none_inpainter=True))

    assert ctx.mask_is_refined is True
    ys, xs = np.nonzero(ctx.mask)
    assert int(max(abs(ys - c))) == 10
    assert int(max(abs(xs - c))) == 10
    assert ctx.mask[c - 10, c - 10] == 0

    # offset <= 0 skips extra dilation cleanly
    cfg_zero = SimpleNamespace(
        kernel_size=1,
        mask_dilation_offset=0,
        detector=SimpleNamespace(detection_size=1536),
    )
    ctx_zero = SimpleNamespace(img_rgb=np.zeros((128, 128, 3), dtype=np.uint8), mask_raw=None, mask=None)
    asyncio.run(rt._prepare_replace_inpaint_mask(translator, cfg_zero, ctx_zero, is_none_inpainter=True))
    assert np.array_equal(ctx_zero.mask, base_mask)

    # Exception fallback path (e.g., detector load/import failure) still applies safe 5x5 + bounded offset
    async def broken_detect(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setitem(
        sys.modules,
        "manga_translator.utils.ctd_replace",
        SimpleNamespace(detect_for_replace_translation=broken_detect),
    )
    ctx_fb = SimpleNamespace(
        img_rgb=np.zeros((128, 128, 3), dtype=np.uint8),
        mask_raw=base_mask.copy(),
        mask=None,
    )
    asyncio.run(rt._prepare_replace_inpaint_mask(translator, cfg, ctx_fb, is_none_inpainter=True))
    assert ctx_fb.mask_is_refined is True
    ys_fb, xs_fb = np.nonzero(ctx_fb.mask)
    # 5x5 ellipse fallback (radius 2) + offset=70 ellipse (radius 10) = 12px radius
    assert int(max(abs(ys_fb - c))) == 12
    assert int(max(abs(xs_fb - c))) == 12
    assert ctx_fb.mask[c - 12, c - 12] == 0
