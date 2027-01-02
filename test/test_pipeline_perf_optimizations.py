import copy
import dataclasses
from types import SimpleNamespace

import cv2
import numpy as np

from manga_translator.inpainting.ballon_fill import solid_fill_pure_bubbles
from manga_translator.mask_refinement.text_mask_utils import (
    _complete_mask_core,
    extend_rect,
    refine_mask,
)
from manga_translator.rendering import find_largest_inscribed_rect
from manga_translator.rendering.rich_text import (
    GlowStyle,
    StrokeStyle,
    TextStyle,
    TextTransform,
)
from manga_translator.rendering.text_render import _fonts, _layout
from manga_translator.utils import Quadrilateral
from manga_translator.utils.bubble import (
    build_region_reference_mask,
    calc_bbox_mask_overlap_ratio,
    region_intersects_bubble_mask,
)


def _reference_solid_fill_pure_bubbles(
    img, mask, text_regions, mask_tight, bubble_mask, overlap_threshold
):
    filled_img = img.copy()
    remaining_mask = mask.copy()
    rgb = (
        filled_img[:, :, :3]
        if filled_img.ndim == 3 and filled_img.shape[2] == 4
        else filled_img
    )
    tight_bin = np.where(mask_tight >= 127, 255, 0).astype(np.uint8)
    bubble_bin = np.where(bubble_mask > 0, 255, 0).astype(np.uint8)
    if not np.any(bubble_bin):
        return filled_img, remaining_mask, 0

    num_labels, label_map = cv2.connectedComponents(
        np.where(bubble_bin > 0, 1, 0).astype(np.uint8),
        connectivity=8,
    )
    overlap_threshold = max(0.0, min(float(overlap_threshold), 1.0))

    region_bboxes = []
    for region in text_regions:
        x1, y1, x2, y2 = [int(round(float(v))) for v in region.xyxy]
        if x2 > x1 and y2 > y1:
            region_bboxes.append((x1, y1, x2 - x1, y2 - y1))

    filled_regions = set()
    for label_idx in range(1, num_labels):
        region_bubble = np.where(label_map == label_idx, 255, 0).astype(np.uint8)
        matched_regions = {
            idx
            for idx, bbox in enumerate(region_bboxes)
            if calc_bbox_mask_overlap_ratio(bbox, region_bubble) >= overlap_threshold
        }
        if not matched_regions:
            continue
        non_text_mask = cv2.bitwise_and(region_bubble, 255 - tight_bin)
        non_text_px = rgb[non_text_mask > 0]
        if not non_text_px.size:
            continue
        average_bg_color = np.median(non_text_px, axis=0)
        std_rgb = np.std(non_text_px - average_bg_color, axis=0)
        inpaint_thresh = 7 if np.std(std_rgb) > 1 else 10
        if np.max(std_rgb) >= inpaint_thresh:
            continue
        fill_region = (region_bubble > 0) & (mask > 0)
        if not np.any(fill_region):
            continue
        rgb[fill_region] = np.clip(np.round(average_bg_color), 0, 255).astype(np.uint8)
        remaining_mask[fill_region] = 0
        filled_regions.update(matched_regions)
    return filled_img, remaining_mask, len(filled_regions)


def test_solid_fill_pure_bubbles_roi_matches_full_page_reference():
    rng = np.random.default_rng(1234)
    h, w = 180, 240
    img = rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)
    # Bubble 1: pure white interior
    img[10:70, 15:95] = (248, 249, 250)
    # Bubble 2: pure dark gray interior
    img[95:165, 130:225] = (32, 34, 36)
    # Bubble 3: noisy/textured (should be rejected by std threshold)
    img[10:70, 130:220] = rng.integers(0, 255, size=(60, 90, 3), dtype=np.uint8)

    bubble_mask = np.zeros((h, w), dtype=np.uint8)
    bubble_mask[10:70, 15:95] = 255
    bubble_mask[95:165, 130:225] = 255
    bubble_mask[10:70, 130:220] = 255

    mask_tight = np.zeros((h, w), dtype=np.uint8)
    mask_tight[25:55, 30:80] = 255
    mask_tight[115:145, 150:200] = 255
    mask_tight[25:55, 150:200] = 255
    # Put dark text ink inside tight mask
    img[mask_tight > 0] = (10, 10, 10)

    mask = cv2.dilate(mask_tight, np.ones((7, 7), dtype=np.uint8))

    regions = [
        SimpleNamespace(xyxy=(25, 20, 85, 60)),
        SimpleNamespace(xyxy=(145, 110, 260, 150)),  # extends past right edge
        SimpleNamespace(xyxy=(145, 20, 205, 60)),  # textured bubble
        SimpleNamespace(xyxy=(0, 140, 30, 175)),  # outside any bubble
    ]

    for thresh in (0.0, 0.3, 0.7):
        ref_img, ref_mask, ref_cnt = _reference_solid_fill_pure_bubbles(
            img, mask, regions, mask_tight, bubble_mask, thresh
        )
        got_img, got_mask, got_cnt = solid_fill_pure_bubbles(
            img, mask, regions, mask_tight, bubble_mask, thresh
        )
        assert got_cnt == ref_cnt
        assert np.array_equal(got_img, ref_img)
        assert np.array_equal(got_mask, ref_mask)

    # RGBA alpha channel must remain untouched
    rgba = np.dstack([img, np.full((h, w), 200, dtype=np.uint8)])
    ref_rgba, ref_m, ref_c = _reference_solid_fill_pure_bubbles(
        rgba, mask, regions, mask_tight, bubble_mask, 0.3
    )
    got_rgba, got_m, got_c = solid_fill_pure_bubbles(
        rgba, mask, regions, mask_tight, bubble_mask, 0.3
    )
    assert got_c == ref_c
    assert np.array_equal(got_rgba, ref_rgba)
    assert np.array_equal(got_m, ref_m)


def test_complete_mask_core_local_bilateral_matches_full_page_filter():
    rng = np.random.default_rng(7)
    h, w = 160, 200
    img = rng.integers(180, 255, size=(h, w, 3), dtype=np.uint8)
    mask = np.zeros((h, w), dtype=np.uint8)

    # Line 1: touches top-left border (tests BORDER_REFLECT_101 edge equivalence)
    img[2:28, 2:60] = 20
    mask[4:26, 4:58] = 255
    # Line 2: interior
    img[70:105, 65:145] = 30
    mask[72:102, 68:142] = 255
    # Line 3: touches bottom-right edge
    img[130:158, 135:198] = 15
    mask[132:156, 138:196] = 255

    tls = [
        Quadrilateral(np.array([[0, 0], [64, 0], [64, 32], [0, 32]]), "a", 1.0),
        Quadrilateral(np.array([[62, 66], [150, 66], [150, 108], [62, 108]]), "b", 1.0),
        Quadrilateral(np.array([[132, 128], [200, 128], [200, 160], [132, 160]]), "c", 1.0),
    ]
    for q in tls:
        q.font_size = 22

    # Reference: run full-page bilateralFilter first and replicate original loop
    img_full_bf = cv2.bilateralFilter(img, 17, 80, 80)
    got = _complete_mask_core(img.copy(), mask.copy(), tls, show_progress=False)

    # Verify per-crop bilateral output matches full-page bilateralFilter with 0 diff
    for q in tls:
        x, y, bw, bh = q.aabb.xywh
        x1, y1, w1, h1 = extend_rect(x, y, bw, bh, w, h, int(min(bw, bh, q.font_size) * 0.1))
        px1, py1 = max(0, x1 - 8), max(0, y1 - 8)
        px2, py2 = min(w, x1 + w1 + 8), min(h, y1 + h1 + 8)
        crop_bf = cv2.bilateralFilter(img[py1:py2, px1:px2], 17, 80, 80)
        local_reg = crop_bf[y1 - py1 : y1 - py1 + h1, x1 - px1 : x1 - px1 + w1]
        assert np.array_equal(local_reg, img_full_bf[y1 : y1 + h1, x1 : x1 + w1])

    # Run reference implementation with pre-filtered full image directly
    from shapely.geometry import Polygon

    m_ref = mask.copy()
    for q in tls:
        x, y, bw, bh = q.aabb.xywh
        cv2.rectangle(m_ref, (x, y), (x + bw, y + bh), (0), 1)
    n_lbl, lbls, st, _ = cv2.connectedComponentsWithStats(m_ref)
    polys = [Polygon(q.pts) for q in tls]
    ccs = [np.zeros_like(mask) for _ in range(len(tls))]
    iinfo = np.iinfo(lbls.dtype)
    rects = np.full((len(tls), 4), [iinfo.max, iinfo.max, iinfo.min, iinfo.min], dtype=lbls.dtype)
    for lbl in range(1, n_lbl):
        if st[lbl, cv2.CC_STAT_AREA] <= 9:
            continue
        x1, y1, w1, h1, a1 = st[lbl]
        cp = Polygon(np.array([[x1, y1], [x1 + w1, y1], [x1 + w1, y1 + h1], [x1, y1 + h1]]))
        ratios = [p.intersection(cp).area / min(a1, p.area) for p in polys]
        avg = int(np.argmax(ratios))
        if ratios[avg] < 0.1 or a1 >= polys[avg].area:
            continue
        ccs[avg][y1 : y1 + h1, x1 : x1 + w1][lbls[y1 : y1 + h1, x1 : x1 + w1] == lbl] = 255
        rects[avg, 0] = min(rects[avg, 0], x1)
        rects[avg, 1] = min(rects[avg, 1], y1)
        rects[avg, 2] = max(rects[avg, 2], x1 + w1)
        rects[avg, 3] = max(rects[avg, 3], y1 + h1)
    rects[:, 2] -= rects[:, 0]
    rects[:, 3] -= rects[:, 1]
    ref_final = np.zeros_like(mask)
    for i, cc in enumerate(ccs):
        x1, y1, w1, h1 = map(int, rects[i])
        ts = min(w1, h1, tls[i].font_size)
        x1, y1, w1, h1 = extend_rect(x1, y1, w1, h1, w, h, int(ts * 0.1))
        ds = max((int(ts * 0.3) // 2) * 2 + 1, 3)
        kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ds, ds))
        cr = np.ascontiguousarray(cc[y1 : y1 + h1, x1 : x1 + w1])
        if cr.size == 0:
            continue
        ir = np.ascontiguousarray(img_full_bf[y1 : y1 + h1, x1 : x1 + w1])
        cc[y1 : y1 + h1, x1 : x1 + w1] = refine_mask(ir, cr)
        x2, y2, w2, h2 = extend_rect(x1, y1, w1, h1, w, h, -(-ds // 2))
        cc[y2 : y2 + h2, x2 : x2 + w2] = cv2.dilate(cc[y2 : y2 + h2, x2 : x2 + w2], kern)
        ref_final[y2 : y2 + h2, x2 : x2 + w2] = cv2.bitwise_or(
            ref_final[y2 : y2 + h2, x2 : x2 + w2], cc[y2 : y2 + h2, x2 : x2 + w2]
        )
    ref_final = cv2.dilate(ref_final, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    assert np.array_equal(got, ref_final)


def test_build_region_reference_mask_with_stats_matches_full_lookup():
    h, w = 200, 300
    bubble_mask = np.zeros((h, w), dtype=np.uint8)
    bubble_mask[10:60, 20:90] = 255
    bubble_mask[100:180, 150:260] = 255
    count, label_map, stats, _ = cv2.connectedComponentsWithStats(
        (bubble_mask > 0).astype(np.uint8), connectivity=8
    )

    inside_one = SimpleNamespace(lines=[[[25, 20], [80, 20], [80, 50], [25, 50]]])
    spanning_two = SimpleNamespace(
        lines=[
            [[25, 20], [80, 20], [80, 50], [25, 50]],
            [[160, 110], [240, 110], [240, 160], [160, 160]],
        ]
    )
    outside = SimpleNamespace(lines=[[[5, 150], [40, 150], [40, 190], [5, 190]]])

    assert region_intersects_bubble_mask(inside_one, bubble_mask, label_map) is True
    assert region_intersects_bubble_mask(spanning_two, bubble_mask, label_map) is True
    assert region_intersects_bubble_mask(outside, bubble_mask, label_map) is False

    for region in (inside_one, spanning_two, outside):
        full = build_region_reference_mask(region, bubble_mask, label_map, count)
        fast = build_region_reference_mask(
            region, bubble_mask, label_map, count, label_stats=stats
        )
        assert np.array_equal(fast, full)

    # find_largest_inscribed_rect matches across uint8, bool, and empty masks
    assert find_largest_inscribed_rect(bubble_mask) == find_largest_inscribed_rect(
        bubble_mask > 0
    )
    assert find_largest_inscribed_rect(np.zeros((h, w), dtype=np.uint8)) == (0, 0, 0, 0)


def test_text_style_fast_copy_matches_deepcopy_and_isolates_nested():
    original = TextStyle(
        bold=True,
        italic=12.5,
        underline=True,
        color="#112233",
        scale=1.25,
        font_size=28.0,
        font_family="SimHei",
        stroke=StrokeStyle(color="#ffffff", width=0.1),
        outer_stroke=StrokeStyle(color="#000000", width=0.2),
        glow=GlowStyle(color="#ffee00", blur=0.15),
        emphasis=True,
        no_tcy=True,
        vertical_advance="half",
        kerning=0.05,
        pre_kerning=-0.02,
        line_kerning=0.1,
        next_kerning=0.2,
        transform=TextTransform(
            offset_x=1.5,
            offset_y=-2.5,
            rotation=15.0,
            mirror_x=True,
            mirror_y=False,
            scale_x=0.9,
            scale_y=1.1,
        ),
        strikethrough=True,
        blur=0.08,
        blur_angle=90.0,
        blur_radial=True,
        blur_motion=True,
        blur_motion_distance=12.0,
        ruby_inherit=False,
    )
    # Guard against future fields being added to TextStyle without updating copy()
    default_style = TextStyle()
    for f in dataclasses.fields(TextStyle):
        assert getattr(original, f.name) != getattr(default_style, f.name), (
            f"Test fixture should set non-default value for TextStyle.{f.name}"
        )

    copied = original.copy()
    deep = copy.deepcopy(original)
    assert copied == deep
    assert copied is not original
    assert copied.stroke is not original.stroke
    assert copied.outer_stroke is not original.outer_stroke
    assert copied.glow is not original.glow
    assert copied.transform is not original.transform

    copied.stroke.color = "#999999"
    copied.outer_stroke.width = 0.5
    copied.glow.blur = 0.9
    copied.transform.rotation = 45.0
    assert original.stroke.color == "#ffffff"
    assert original.outer_stroke.width == 0.2
    assert original.glow.blur == 0.15
    assert original.transform.rotation == 15.0


def test_line_ink_geometry_cache_equivalence_and_invalidation():
    _fonts.set_font("Arial-Unicode-Regular.ttf")
    state = _fonts._state()
    state.line_ink.clear()

    g1 = _layout._line_ink_geometry("测试Text!", 32, stroke_ratio=0.07, reversed_direction=False)
    assert len(state.line_ink) == 1
    assert g1["fill_alpha"] is not None
    assert not g1["fill_alpha"].flags.writeable

    # Cache hit with different stroke_ratio and reversed_direction must match fresh computation
    g2 = _layout._line_ink_geometry("测试Text!", 32, stroke_ratio=0.14, reversed_direction=True)
    assert len(state.line_ink) == 1

    state.line_ink.clear()
    g2_uncached = _layout._line_ink_geometry("测试Text!", 32, stroke_ratio=0.14, reversed_direction=True)
    for key in (
        "logical_width",
        "ascent",
        "descent",
        "left_rel",
        "top_rel",
        "width",
        "height",
        "has_ink",
        "frame_left",
        "frame_top",
        "fill_left",
        "fill_top",
        "pad",
    ):
        assert g2[key] == g2_uncached[key], f"mismatch on {key}"
    assert np.array_equal(g2["fill_alpha"], g2_uncached["fill_alpha"])

    # Switching bold/family must NOT wipe cached entries whose keys include (family, style, bold)
    _fonts.set_bold(True)
    assert len(state.line_ink) == 1
    _fonts.set_bold(False)
    assert len(state.line_ink) == 1

    # Registry revision bump MUST clear line_ink and reset byte counter
    _fonts._font_registry_changed()
    state = _fonts._state()
    assert len(state.line_ink) == 0
    assert state.line_ink_nbytes == 0


def test_line_ink_geometry_cache_enforces_total_byte_budget(monkeypatch):
    _fonts.set_font("Arial-Unicode-Regular.ttf")
    state = _fonts._state()
    state.line_ink.clear()
    state.line_ink_nbytes = 0

    g1 = _layout._line_ink_geometry("第一行ABC", 32)
    n1 = g1["fill_alpha"].nbytes
    assert n1 > 0
    assert state.line_ink_nbytes == n1

    # Cap total budget to fit at most ~1.5x one line so inserting a 2nd/3rd line evicts oldest
    budget = int(n1 * 1.5)
    monkeypatch.setattr(_layout, "_LINE_INK_TOTAL_MAX_NBYTES", budget)

    g2 = _layout._line_ink_geometry("第二行DEF", 32)
    g3 = _layout._line_ink_geometry("第三行GHI", 32)
    assert g2["fill_alpha"] is not None and g3["fill_alpha"] is not None
    assert state.line_ink_nbytes <= budget
    assert len(state.line_ink) == 1
    assert state.line_ink_nbytes == g3["fill_alpha"].nbytes
