import _bootstrap  # noqa: F401

import numpy as np

from manga_translator.mask_refinement import text_mask_utils as tmu


def _line(y0, y1):
    return tmu.Quadrilateral(
        np.asarray([[4, y0], [16, y0], [16, y1], [4, y1]], dtype=np.float32),
        "",
        1.0,
    )


def _horizontal_line(x0, x1):
    return tmu.Quadrilateral(
        np.asarray([[x0, 4], [x1, 4], [x1, 16], [x0, 16]], dtype=np.float32),
        "",
        1.0,
    )


def test_textline_straddling_rearrange_seam_is_assigned_to_both_stripes():
    plan = {
        "h": 100,
        "patch_size": 52,
        "ph_num": 2,
        "rel_step_list": [0.0, 0.48],
    }
    line = _line(40, 60)

    buckets, intervals = tmu._assign_textlines_to_rearrange_stripes([line], plan)

    assert intervals == [(0, 52, 26.0), (48, 100, 74.0)]
    assert buckets[0] == [line]
    assert buckets[1] == [line]


def test_seam_textline_is_reconstructed_from_an_uncut_context_crop(monkeypatch):
    for transpose in (False, True):
        if transpose:
            image = np.zeros((20, 100, 3), dtype=np.uint8)
            mask = np.zeros((20, 100), dtype=np.uint8)
            mask[4:17, 40:61] = 255
            line = _horizontal_line(40, 60)
        else:
            image = np.zeros((100, 20, 3), dtype=np.uint8)
            mask = np.zeros((100, 20), dtype=np.uint8)
            mask[40:61, 4:17] = 255
            line = _line(40, 60)

        split_image = tmu.det_rearrange_split_view(image, transpose)
        plan = {
            "transpose": transpose,
            "h": 100,
            "w": 20,
            "pw_num": 1,
            "patch_size": 52,
            "ph_num": 2,
            "ph_step": 48,
            "rel_step_list": [0.0, 0.48],
            "patch_list": [split_image[0:52].copy(), split_image[48:100].copy()],
            "p_num": 2,
            "pad_num": 0,
        }
        core_calls = []

        def fake_core(_image, local_mask, textlines, *args, **kwargs):
            core_calls.append((len(textlines), kwargs.get("show_progress", True)))
            return local_mask.copy()

        monkeypatch.setattr(tmu, "build_det_rearrange_plan", lambda *_args, **_kwargs: plan)
        monkeypatch.setattr(tmu, "_complete_mask_core", fake_core)

        result = tmu._complete_mask_with_det_rearrange(
            image,
            mask,
            [line],
            keep_threshold=1e-2,
            dilation_offset=0,
            kernel_size=3,
        )

        assert core_calls == [(1, False)]
        np.testing.assert_array_equal(result, mask)


def test_bubble_clip_line_protect_does_not_restore_empty_block_corner_over_bubble_border(monkeypatch):
    import asyncio
    from manga_translator import mask_refinement as mr
    from manga_translator.utils import TextBlock

    h, w = 160, 160
    raw_image = np.full((h, w, 3), 255, dtype=np.uint8)
    # Two adjacent bubbles separated by a vertical border gap at x=60..64.
    bubble_mask = np.zeros((h, w), dtype=np.uint8)
    bubble_mask[20:140, 10:60] = 255    # left small bubble
    bubble_mask[10:140, 65:150] = 255   # right large bubble

    # Left text strokes stay inside left bubble; right text strokes sit in upper-right
    # of right box (leaving an empty bottom-left corner in right box overlapping x=60..64).
    raw_mask = np.zeros((h, w), dtype=np.uint8)
    raw_mask[80:120, 20:52] = 255       # left bubble text
    raw_mask[20:70, 90:135] = 255       # right bubble text (top-right only)
    # Also place a genuine stroke right on the inner edge of right bubble wall (x=66)
    # where 1% erosion clips it, to verify real strokes are still protected.
    raw_mask[30:40, 65:68] = 255

    left_region = TextBlock(
        lines=[[[20, 80], [52, 80], [52, 120], [20, 120]]],
        texts=["a"],
        font_size=16,
    )
    right_region = TextBlock(
        lines=[[[58, 20], [135, 20], [135, 125], [58, 125]]],
        texts=["b"],
        font_size=20,
    )

    # Simulate over-dilated refined mask crossing the shared border at x=60..64 (y=80..120).
    def fake_complete_mask(_img, _mask, _textlines, **_kwargs):
        out = np.zeros(_mask.shape[:2], dtype=np.uint8)
        sh, sw = out.shape[:2]
        sx, sy = sw / float(w), sh / float(h)
        out[int(75 * sy):int(125 * sy), int(16 * sx):int(70 * sx)] = 255
        out[int(20 * sy):int(72 * sy), int(64 * sx):int(138 * sx)] = 255
        return out

    monkeypatch.setattr(mr, "complete_mask", fake_complete_mask)

    refined = asyncio.run(
        mr.dispatch(
            [left_region, right_region],
            raw_image,
            raw_mask,
            method="fit_text",
            limit_mask_dilation_to_bubble_mask=True,
            bubble_mask=bubble_mask,
        )
    )

    # Shared bubble border at x=60..64, y=80..120 falls inside right_region's empty
    # bottom-left corner and MUST stay unmasked (0 pixels restored onto border).
    assert int(np.count_nonzero(refined[80:120, 60:65])) == 0
    # Genuine text stroke on the right bubble edge (x=65..68, y=30..40) IS still protected.
    assert int(np.count_nonzero(refined[30:40, 65:68])) > 0


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
