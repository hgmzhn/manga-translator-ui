"""Regression cases for #362. A and D use the published coordinates.

B and C have no published coordinates. Reconstruct their reported row membership,
gap and coverage here so the cases can run without comic pages or model weights.
"""

import _bootstrap  # noqa: F401

import asyncio
import itertools
import random

import numpy as np
import pytest

from manga_translator.config import Config, OcrConfig
from manga_translator.detection import _apply_yolo_label_infection, merge_detection_boxes
from manga_translator.ocr.model_48px import Model48pxOCR
from manga_translator.textline_merge import dispatch, merge_bboxes_text_region
from manga_translator.utils import Quadrilateral


def _box(bounds, text="", label=None, prob=0.95):
    left, top, right, bottom = bounds
    pts = np.array([[left, top], [right, top], [right, bottom], [left, bottom]], dtype=np.int32)
    line = Quadrilateral(pts, text, prob)
    line.det_label = label
    return line


def _merge(lines, helpers, assisted, **ocr_options):
    config = Config(ocr=OcrConfig(merge_special_require_full_wrap=assisted, **ocr_options))
    return asyncio.run(dispatch(lines, 3000, 5000, config, model_assisted_other_textlines=helpers))


def _crop_for_ocr(lines):
    # Exercise CommonOCR's vote and the 48px crop without loading model weights.
    ocr = Model48pxOCR.__new__(Model48pxOCR)
    image = np.zeros((1800, 1050, 3), dtype=np.uint8)
    quadrilaterals = list(ocr._generate_text_direction(lines))
    for line, direction in quadrilaterals:
        crop = line.get_transformed_region(image, direction, 48)
        assert crop.shape[0] == 48


def _assert_layout(regions, expected):
    """Check disjoint blocks and exact reading order, including repeated words."""
    def signature(direction, texts, polygons):
        return direction, tuple(texts), np.asarray(polygons).tolist()

    actual = [signature(region.direction, region.texts, region.lines) for region in regions]
    wanted = [signature(direction, [line.text for line in group], [line.pts for line in group])
              for direction, group in expected]
    assert sorted(actual) == sorted(wanted)
    for first, second in itertools.combinations(regions, 2):
        left = np.maximum(first.lines.min(axis=(0, 1)), second.lines.min(axis=(0, 1)))
        right = np.minimum(first.lines.max(axis=(0, 1)), second.lines.max(axis=(0, 1)))
        assert not np.all(left < right), (first.texts, second.texts)


def _sample_a():
    lines = [
        _box((1867, 4399, 2010, 4447), "WE'RE", "changfangtiao"),
        _box((1814, 4442, 2061, 4491), "RETURNING", "changfangtiao"),
        _box((1811, 4491, 2085, 4532), "TO THE KEEP", "changfangtiao"),
        _box((1797, 4532, 2100, 4580), "WITH A GROUP", "qipao"),
        _box((1802, 4575, 2092, 4624), "OF CIVILIANS."),
    ]
    yolo = [
        _box((1737, 4159, 2153, 4856), "", "other", 0.96),
        _box((1877, 4399, 2014, 4447), "", "changfangtiao", 0.64),
        _box((1868, 4442, 2070, 4492), "", "changfangtiao", 0.58),
        _box((1871, 4485, 2085, 4534), "", "changfangtiao", 0.47),
        _box((1798, 4466, 1877, 4628), "", "qipao", 0.41),
    ]
    return lines, yolo


def test_a_crossing_qipao_does_not_infect_horizontal_rows():
    lines, yolo = _sample_a()
    for line in lines:
        line.det_label = None
    _apply_yolo_label_infection(lines, yolo)
    assert [line.det_label for line in lines] == ["changfangtiao"] * 3 + [None, None]
    assert not any(getattr(line, "yolo_infected", False) for line in lines[3:])


def test_tilted_qipao_uses_oriented_sides_not_inflated_aabb():
    strip = Quadrilateral(np.array([[210, 6], [254, 22], [184, 215], [140, 199]], dtype=np.int32), "", 0.9)
    strip.det_label = "qipao"
    assert strip.aspect_ratio < 0.5 < strip.aabb.w / strip.aabb.h
    row = _box((100, 90, 300, 122), "TEXT")
    _apply_yolo_label_infection([row], [strip])
    assert row.det_label is None


@pytest.mark.parametrize("count", [1, 2])
def test_vertical_strip_cannot_replace_contained_horizontal_rows(count):
    strip = _box((0, 0, 160, 400), label="qipao")
    rows = [_box((left, 10, left + 60, 30), "TEXT") for left in (10, 90)[:count]]
    assert merge_detection_boxes([strip], rows) == rows
    assert all(line.det_label is None for line in rows)


def test_vertical_strip_still_replaces_aligned_column_fragments():
    strip = _box((0, 0, 35, 200), label="qipao")
    columns = [_box((2, top, 33, top + 75), "続く") for top in (5, 85)]
    assert merge_detection_boxes([strip], columns) == [strip]


@pytest.mark.parametrize("left", [10, 159], ids=["contained", "one-pixel-overlap"])
def test_mixed_strip_cannot_promote_over_protected_rows(left):
    strip = _box((0, 0, 160, 400), label="qipao")
    columns = [_box((50, top, 80, top + 100), text) for top, text in [(50, "a"), (180, "b")]]
    rows = [_box((x, 10, x + 60, 30), text) for x, text in [(left, "12"), (left + 80, "34")]]
    result = merge_detection_boxes([strip], columns + rows)
    assert result == columns + rows
    assert all(row.det_label is None for row in rows)
    assert all(a.polygon.intersection(b.polygon).area == 0 for a, b in itertools.combinations(result, 2))


def test_area_replacement_also_respects_one_pixel_of_row_overlap():
    strip = _box((0, 0, 160, 400), label="qipao")
    column = _box((50, 50, 80, 150), "台詞")
    row = _box((159, 10, 359, 42), "THOUGHT")
    assert merge_detection_boxes([strip], [column, row]) == [column, row]
    assert column.det_label == "qipao" and row.det_label is None


@pytest.mark.parametrize("left", [79, 70, 61])
def test_grazing_strip_with_no_other_coverage_survives_without_infecting_row(left):
    strip = _box((0, 0, 80, 320), label="qipao")
    row = _box((left, 10, left + 200, 42), "THOUGHT")
    assert merge_detection_boxes([strip], [row]) == [row, strip]
    assert row.det_label is None and not getattr(row, "yolo_infected", False)


def test_strip_at_overlap_threshold_is_removed_without_infecting_row():
    strip = _box((0, 0, 80, 320), label="qipao")
    row = _box((60, 10, 260, 42), "THOUGHT")
    assert merge_detection_boxes([strip], [row]) == [row]
    assert row.det_label is None


@pytest.mark.parametrize("text", ["12", "一", "——", "！？", ""])
@pytest.mark.parametrize("width", [20, 29, 30, 40, 45])
def test_vertical_strip_can_label_isolated_compact_token(text, width):
    fragment = _box((10, 120, 10 + width, 140), text)
    strip = _box((0, 0, 60, 280), label="qipao")
    _apply_yolo_label_infection([fragment], [strip])
    assert fragment.det_label == fragment.yolo_label == "qipao"


def test_compact_token_in_a_horizontal_stack_is_protected_before_ocr():
    strip = _box((0, 0, 60, 280), label="qipao")
    fragment = _box((10, 120, 50, 140))
    row = _box((5, 144, 185, 164))
    _apply_yolo_label_infection([fragment, row], [strip])
    assert fragment.det_label is row.det_label is None
    assert merge_detection_boxes([strip], [fragment, row]) == [fragment, row]


@pytest.mark.parametrize("end", [(140, 120), (120, 140), (100, 100)])
def test_degenerate_diagonal_cannot_participate_in_infection(end):
    pts = np.array([(100, 100), end, end, (100, 100)], dtype=np.int32)
    bad = Quadrilateral(pts, "token", 0.9)
    bad.det_label = None
    strip = _box((80, 80, 170, 300), label="qipao")
    with np.errstate(divide="raise", invalid="raise"):
        _apply_yolo_label_infection([bad], [strip])
        assert bad.det_label is None
        assert np.isfinite(bad.aspect_ratio)
        assert not bad.valid and np.isfinite(bad.angle)
        assert not bad.is_axis_aligned and not bad.is_approximate_axis_aligned
        assert bad.get_transformed_region(np.zeros((200, 200, 3), dtype=np.uint8), "h", 32).size
        bad.det_label = "qipao"
        row = _box((90, 90, 155, 155), "台詞")
        _apply_yolo_label_infection([row], [bad])
        assert row.det_label is None


def test_infection_chooses_compatible_column_over_higher_overlap_row():
    strip = _box((0, 0, 80, 320), label="qipao")
    row = _box((5, 10, 75, 30), "TEXT")
    column = _box((60, 40, 90, 240), "初めまして")
    _apply_yolo_label_infection([row, column], [strip])
    assert row.det_label is None
    assert column.det_label == "qipao"


@pytest.mark.parametrize("assisted", [True, False])
def test_a_mixed_labels_cannot_skip_interior_row(assisted):
    lines, yolo = _sample_a()
    _assert_layout(_merge(lines, yolo[:1], assisted), [("h", lines)])


@pytest.mark.parametrize("assisted", [True, False])
def test_b_interleaved_thirteen_rows(assisted):
    lines = []
    for index in range(13):
        label = "qipao" if index in (0, 9, 11) else ("changfangtiao" if index % 2 else None)
        top = 100 + index * 45
        lines.append(_box((80, top, 420, top + 42), f"ROW {index}", label))
    wrapper = _box((60, 75, 440, 700), label="other")
    _assert_layout(_merge(lines, [wrapper], assisted), [("h", lines)])


def test_b_four_tall_strips_cannot_overwrite_row_labels():
    lines = [_box((80, top, 420, top + 42), "TEXT", "changfangtiao") for top in range(100, 685, 45)]
    strips = [_box((left, 100, left + 70, 680), label="qipao") for left in (95, 180, 265, 350)]
    _apply_yolo_label_infection(lines, strips)
    assert all(line.det_label == "changfangtiao" for line in lines)


@pytest.mark.parametrize("assisted", [True, False])
def test_c_clipped_first_row_and_two_bubbles(assisted):
    """17/32 coverage including the 1px tolerance, and a 136px edge-to-edge gap."""
    lines = []
    for index in range(12):
        top = 100 + index * 36 + (132 if index >= 5 else 0)
        lines.append(_box((100, top, 300, top + 32), f"ROW {index}", "qipao"))
    wrapper = _box((80, 116, 320, 700), label="other")
    _assert_layout(_merge(lines, [wrapper], assisted), [("h", lines[:5]), ("h", lines[5:])])


def _sample_d(letter="I"):
    return [
        _box((828, 1366, 859, 1414), letter),
        _box((704, 1424, 990, 1480), "THOUGHT"),
        _box((760, 1484, 937, 1555), "THEY"),
        _box((741, 1552, 976, 1615), "WOULD"),
        _box((741, 1610, 966, 1685), "NEVER"),
        _box((753, 1683, 976, 1746), "LEAVE."),
    ]


@pytest.mark.parametrize("assisted", [True, False])
def test_d_narrow_first_letter(assisted):
    lines = _sample_d()
    assert lines[0].direction == "v"
    _assert_layout(_merge(lines, [], assisted), [("h", lines)])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("letter", ["I", "A", "a"])
def test_d_after_ocr_direction_and_crop(assisted, letter):
    lines = _sample_d(letter)
    _crop_for_ocr(lines)
    assert [line.assigned_direction for line in lines] == ["v"] + ["h"] * 5
    helper = _box((690, 1350, 1000, 1760), label="other")
    for helpers in ([], [helper]):
        _assert_layout(_merge(lines, helpers, assisted), [("h", lines)])
        assert lines[0].assigned_direction == lines[0].direction == "v"


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("when", ["before", "after", "detected"])
@pytest.mark.parametrize("wide", [True, False])
def test_explicit_vertical_survives_ocr_crop(assisted, when, wide):
    token, row = _sample_d()[:2]
    if wide:
        token = _box((704, 1366, 990, 1414), "VERTICAL")
    if when == "before":
        token.assigned_direction = "v"
    elif when == "detected":
        token.detected_direction = "v"
    _crop_for_ocr([token, row])
    if when == "after":
        token.assigned_direction = "v"
    helper = _box((690, 1350, 1000, 1500), label="other")
    for helpers in ([], [helper]):
        _assert_layout(_merge([token, row], helpers, assisted), [("v", [token]), ("h", [row])])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_off_center_letter_uses_row_height_without_changing_ocr(assisted, reverse):
    letter = _box((258, 100, 278, 132), "I", "qipao")
    row = _box((100, 136, 300, 168), "THOUGHT", "changfangtiao")
    row.assigned_direction = "h"
    lines = [row, letter] if reverse else [letter, row]
    regions = _merge(lines, [_box((90, 90, 310, 180), label="other")], assisted)
    _assert_layout(regions, [("h", [letter, row])])
    assert regions[0].font_size == 32
    assert (letter.direction, letter.assigned_direction, letter.font_size) == ("v", None, 20)
    assert (row.direction, row.assigned_direction, row.font_size) == ("h", "h", 32)


def test_geometric_merge_resolves_narrow_letter_before_splitting():
    letter = _box((828, 1366, 859, 1414), "I")
    row = _box((704, 1424, 990, 1480), "THOUGHT")
    groups = list(merge_bboxes_text_region([row, letter], 3000, 5000))
    assert len(groups) == 1
    assert [(line.text, line.direction) for line in groups[0][0]] == [("I", "h"), ("THOUGHT", "h")]
    assert letter.direction == "v"


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("text,assigned,label", [
    ("7", "v", None), ("!", "v", None), ("7", None, None), ("!", None, None),
    ("...", None, None), ("I", "v", None), ("A", None, "onomatopoeia"),
])
def test_non_words_and_vertical_ocr_are_not_horizontal_exemptions(assisted, text, assigned, label):
    token = _box((185, 104, 205, 136), text, label)
    row = _box((100, 140, 300, 172), "THOUGHT", "qipao")
    token.assigned_direction, row.assigned_direction = assigned, "h"
    helper = _box((90, 95, 310, 180), label="other")
    for lines in ([row, token], [token, row]):
        for helpers in ([], [helper]):
            _assert_layout(_merge(lines, helpers, assisted), [("v", [token]), ("h", [row])])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("width", [20, 33])
def test_explicit_vertical_digit_cannot_join_short_word(assisted, width):
    token = _box((200 - width // 2, 104, 200 - width // 2 + width, 136), "7")
    token.assigned_direction = "v"
    word = _box((170, 140, 230, 172), "GO", "qipao")
    wrapper = _box((160, 90, 240, 180), label="other")
    _assert_layout(_merge([token, word], [wrapper], assisted), [("v", [token]), ("h", [word])])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("count", [1, 3])
def test_vertical_neighbor_competes_with_horizontal_word(assisted, count):
    letter = _box((185, 104, 205, 136), "I")
    column = _box((209, 16, 229, 136), "台詞", "qipao")
    rows = [_box((100, 140 + 36 * i, 300, 172 + 36 * i), "THOUGHT", "qipao") for i in range(count)]
    helper = _box((90, 10, 310, 180 + 36 * (count - 1)), label="other")
    lines = rows + [letter, column]
    expected = [("v", [column, letter]), ("h", rows)]
    _assert_layout(_merge(lines, [helper], assisted), expected)
    _crop_for_ocr(lines)
    # The OCR majority flips as horizontal rows are added to this mixed group.
    assert column.assigned_direction == ("v" if count == 1 else "h")
    _assert_layout(_merge(lines, [helper], assisted), expected)


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("word", ["I", "A", "a"])
def test_larger_single_letter_does_not_override_resolved_direction(assisted, word):
    letter = _box((105, 100, 149, 148), word)
    row = _box((100, 152, 164, 184), "GO", "qipao")
    assert letter.area == 2112 > row.area == 2048
    regions = _merge([row, letter], [_box((90, 90, 180, 200), label="other")], assisted)
    _assert_layout(regions, [("h", [letter, row])])
    assert regions[0].detected_direction == "h"


@pytest.mark.parametrize("degrees", [0, 25, 30, 40])
@pytest.mark.parametrize("indent", [0, -70])
def test_parallel_obb_rows_in_one_wrapper(degrees, indent):
    angle = np.deg2rad(degrees)
    c, s = np.cos(angle), np.sin(angle)
    rows = []
    for i, x in enumerate([0, indent]):
        pts = _box((x, 36 * i, x + 200, 36 * i + 32)).pts
        rotated = np.rint(pts @ [[c, s], [-s, c]] + [300, 200]).astype(np.int32)
        row = Quadrilateral(rotated, f"LINE {i}", 0.95)
        row.det_label = "qipao"
        rows.append(row)
    wrapper = _box((100, 100, 550, 450), label="other")
    _assert_layout(_merge(rows[::-1], [wrapper], True), [("h", rows)])


@pytest.mark.parametrize("gap,gamma,merged", [
    (19, 0.8, True), (20, 0.8, True), (19, 0.6, True), (20, 0.6, False),
    (4, 0.0, False), (26, 0.8, False), (26, 1.0, True),
])
def test_wrapped_row_gap_respects_configured_gamma(gap, gamma, merged):
    rows = [_box((100, top, 300, top + 32), str(i), "qipao") for i, top in enumerate((100, 132 + gap))]
    helper = _box((90, 90, 310, 210), label="other")
    expected = [("h", rows)] if merged else [("h", [row]) for row in rows]
    _assert_layout(_merge(rows, [helper], True, merge_gamma=gamma), expected)


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("labels", [("qipao", "qipao"), ("changfangtiao", None)])
def test_mixed_height_rows_in_one_wrapper(assisted, labels):
    rows = [_box((100, 100, 300, 132), "BODY", labels[0]), _box((100, 136, 300, 188), "TITLE", labels[1])]
    helper = _box((90, 90, 310, 198), label="other")
    _assert_layout(_merge(rows[::-1], [helper], assisted), [("h", rows)])


def test_mixed_height_rows_with_distinct_wrappers_stay_separate():
    rows = [_box((100, 100, 300, 132), "BODY", "qipao"), _box((100, 136, 300, 188), "TITLE", "qipao")]
    helpers = [_box((90, 95, 310, 133), label="other"), _box((90, 135, 310, 195), label="other")]
    _assert_layout(_merge(rows, helpers, True), [("h", [row]) for row in rows])


def test_wrapper_does_not_join_rows_beyond_font_size_tolerance():
    rows = [_box((100, 100, 300, 132), "NOTE", "qipao"), _box((100, 136, 300, 204), "TITLE", "qipao")]
    helper = _box((90, 90, 310, 214), label="other")
    _assert_layout(_merge(rows, [helper], True), [("h", [row]) for row in rows])


@pytest.mark.parametrize("inline", [True, False])
def test_distinct_helpers_keep_close_stacks_separate(inline):
    lines = [_box((100, top, 300, top + 32), f"ROW {index}", "qipao")
             for index, top in enumerate((100, 136, 180, 216))]
    helpers = [_box((90, 95, 310, 172), label="other"), _box((90, 176, 310, 255), label="other")]
    regions = _merge(lines + helpers if inline else lines, [] if inline else helpers, True)
    _assert_layout(regions, [("h", lines[:2]), ("h", lines[2:])])


@pytest.mark.parametrize("assisted", [True, False])
def test_nested_wrapper_cannot_take_an_interior_row(assisted):
    lines = [_box((100, top, 300, top + 32), f"ROW {index}", "qipao" if index == 2 else "changfangtiao")
             for index, top in enumerate(range(100, 292, 32))]
    helpers = [_box((94, 75, 306, 310), label="other"), _box((90, 160, 310, 200), label="other")]
    _assert_layout(_merge(lines[::-1], helpers, assisted), [("h", lines)])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("width,indent", [(200, 65), (400, 105), (400, 155)])
def test_indented_interior_row_and_clipped_outer_row(assisted, width, indent):
    lines = []
    for index, left in enumerate((135, 100, 100, 100 + indent, 100, 100, 100)):
        top = 100 + 36 * index
        lines.append(_box((left, top, left + width, top + 32), f"ROW {index}", "qipao"))
    helper = _box((70, 116, 680, 460), label="other")
    _assert_layout(_merge(lines, [helper], assisted), [("h", lines)])


@pytest.mark.parametrize("assisted", [True, False])
def test_short_side_by_side_stacks_inside_one_wrapper(assisted):
    groups = [[_box((left, top, left + 60, top + 32), "HI", "qipao")
               for top in (100, 136, 172)] for left in (100, 165)]
    helper = _box((90, 90, 235, 215), label="other")
    _assert_layout(_merge(groups[0] + groups[1], [helper], assisted), [("h", group) for group in groups])


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("middle", ["changfangtiao", "qipao"])
def test_vertical_stage_cannot_skip_a_matching_interior_column(assisted, middle):
    rest = "qipao" if middle == "changfangtiao" else "changfangtiao"
    columns = [_box((left, 100, left + 32, 300), "台詞", middle if index == 3 else rest)
               for index, left in enumerate(range(400, 160, -36))]
    helper = _box((80, 80, 440, 320), label="other")
    _assert_layout(_merge(columns[::-1], [helper], assisted), [("v", columns)])


def test_adjacent_vertical_caption_and_dialogue_keep_their_own_groups():
    columns = [_box((left, 100, left + 32, 300), "台詞", "qipao" if index < 2 else "changfangtiao")
               for index, left in enumerate((400, 364, 328, 292))]
    helper = _box((280, 80, 440, 320), label="other")
    _assert_layout(_merge(columns, [helper], True), [("v", columns[:2]), ("v", columns[2:])])


def test_unknown_between_dialogue_columns_does_not_create_caption_transitions():
    labels = ["qipao", None, "qipao", "changfangtiao"]
    columns = [_box((x, 100, x + 32, 300), str(i), labels[i]) for i, x in enumerate((400, 364, 328, 292))]
    helper = _box((280, 80, 440, 320), label="other")
    _assert_layout(_merge(columns, [helper], True), [("v", columns[:3]), ("v", columns[3:])])
    assert columns[1].det_label is None


@pytest.mark.parametrize("text", ["12", "一", "——", "！？"])
@pytest.mark.parametrize("width", [20, 29, 30, 40, 45])
@pytest.mark.parametrize("assisted", [True, False])
def test_compact_vertical_fragment_keeps_dialogue_reading_order(text, width, assisted):
    fragment = _box((156 - width, 100, 156, 120), text, "qipao")
    column = _box((160, 100, 180, 230), "台詞", "qipao")
    helper = _box((60, 90, 190, 240), label="other")
    regions = _merge([fragment, column], [helper], assisted)
    _assert_layout(regions, [("v", [column, fragment])])
    assert regions[0].detected_direction == "v"


def test_wide_digits_do_not_inflate_font_or_eject_a_narrower_column():
    fragment = _box((116, 100, 156, 120), "12", "qipao")
    column = _box((160, 100, 179, 230), "台詞", "qipao")
    helper = _box((60, 90, 190, 240), label="other")
    regions = _merge([fragment, column], [helper], True)
    _assert_layout(regions, [("v", [column, fragment])])
    assert regions[0].font_size == 19


@pytest.mark.parametrize("assisted", [True, False])
def test_square_fragment_can_align_with_middle_of_column(assisted):
    fragment = _box((136, 140, 156, 160), "一", "qipao")
    column = _box((160, 100, 180, 230), "台詞", "qipao")
    helper = _box((120, 90, 190, 240), label="other")
    _assert_layout(_merge([fragment, column], [helper], assisted), [("v", [column, fragment])])


def test_small_ruby_does_not_connect_a_caption_to_dialogue_or_sound_effects():
    dialogue = [_box((left, 100, left + 32, 300), "台詞", "qipao") for left in (400, 352)]
    caption = [_box((left, 100, left + 32, 300), "说明", "changfangtiao") for left in (316, 280)]
    ruby = _box((386, 100, 398, 160), "え")
    sound = _box((250, 100, 267, 180), "ド", "onomatopoeia")
    helper = _box((240, 70, 450, 350), label="other")
    regions = _merge(dialogue + caption + [ruby, sound], [helper], True)
    assert sorted((tuple(region.texts), region.det_label) for region in regions) == sorted([
        (("台詞", "台詞"), "qipao"), (("说明", "说明"), "changfangtiao"),
        (("え",), None), (("ド",), "onomatopoeia"),
    ])


@pytest.mark.parametrize("text,height", [("え", 32), ("初めまして", 170)])
def test_qipao_can_still_label_a_vertical_or_single_character_line(text, height):
    strip = _box((190, 10, 230, 210), label="qipao")
    column = _box((195, 20, 225, 20 + height), text)
    _apply_yolo_label_infection([column], [strip])
    assert column.det_label == column.yolo_label == "qipao"
    assert column.yolo_infected


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("bounds,text,label", [
    ((190, 30, 208, 62), "I", None),
    ((293, 104, 311, 136), "A", None),
    ((195, 126, 203, 136), "あ", None),
    ((185, 104, 205, 136), "ド", "onomatopoeia"),
    ((180, 12, 212, 136), "本当だよ", "qipao"),
], ids=["large-gap", "partial-projection", "ruby", "sfx", "full-column"])
def test_unrelated_boxes_are_not_horizontal_letters(assisted, bounds, text, label):
    other = _box(bounds, text, label)
    row = _box((100, 140, 300, 172), "THOUGHT", "qipao")
    for lines in ([other, row], [row, other]):
        _assert_layout(_merge(lines, [], assisted), [("v", [other]), ("h", [row])])


def _english(rng, center, top, size):
    count = rng.randint(3, 5)
    short = rng.randrange(count)
    lines = []
    for index in range(count):
        height = size + rng.randint(-2, 2)
        if index == short:
            text = rng.choice(("I", "A", "..."))
            # Ellipses here are horizontal OCR lines, never a narrow-letter exemption.
            width = round(height * rng.uniform(0.5, 0.75)) if text != "..." else height + 1
        else:
            text = rng.choice(("THOUGHT", "THEY LEFT", "WAITING"))
            width = rng.randint(4 * size, 7 * size)
        left = center - width // 2 + rng.randint(-2, 2)
        label = rng.choice(("qipao", "changfangtiao", None, "balloon"))
        lines.append(_box((left, top, left + width, top + height), text, label))
        top += height + rng.randint(-1, size // 5)
    return lines


def _columns(rng, right, origin_top, size, label, chinese=False):
    count = rng.randint(3, 5)
    short = rng.randrange(count)
    lines = []
    for index in range(count):
        if index == short:
            text, height = ("！" if chinese else "え"), size + rng.randint(-2, 1)
        else:
            text = "马上就来" if chinese else "もう少し"
            height = rng.randint(3 * size, 5 * size)
        top = origin_top + rng.randint(-2, 2)
        lines.append(_box((right - size, top, right, top + height), text, label))
        right -= size + rng.randint(1, size // 4)
    return lines


def _layout(kind, rng):
    size = rng.randint(20, 48)
    origin_x, origin_y = rng.randint(350, 500), rng.randint(80, 200)
    groups = []
    if kind in ("jp", "cn", "caption"):
        groups.append(("v", _columns(rng, origin_x, origin_y, size, "qipao", chinese=kind == "cn")))
        if kind == "caption":
            groups.append(("v", _columns(rng, origin_x + 9 * size, origin_y, size, "changfangtiao")))
    else:
        groups.append(("h", _english(rng, origin_x, origin_y, size)))
        if kind in ("double", "triple"):
            for _ in range(2 if kind == "triple" else 1):
                bottom = groups[-1][1][-1].xyxy[3]
                origin_y = bottom + rng.randint(2 * size, 4 * size)
                groups.append(("h", _english(rng, origin_x, origin_y, size)))
        elif kind == "side":
            groups.append(("h", _english(rng, origin_x + 10 * size, origin_y, size)))
        elif kind == "mixed":
            groups.append(("v", _columns(rng, origin_x + 13 * size, origin_y, size, "qipao")))

    lines = [line for _, group in groups for line in group]
    if rng.choice((True, False)):
        for direction, group in groups:
            for line in group:
                line.assigned_direction = direction
    rng.shuffle(lines)

    top = min(line.xyxy[1] for line in lines) - 2
    bottom = max(line.xyxy[3] for line in lines) + 2
    if kind in ("double", "triple"):
        if rng.choice((True, False)):
            top += size // 2
        else:
            bottom -= size // 2
    wrapper = _box((min(line.xyxy[0] for line in lines) - 2, top,
                    max(line.xyxy[2] for line in lines) + 2, bottom), label="other")
    return lines, [wrapper], groups


@pytest.mark.parametrize("assisted", [True, False])
@pytest.mark.parametrize("kind", ["single", "double", "triple", "side", "jp", "cn", "caption", "mixed"])
def test_random_bubble_layouts(assisted, kind):
    """Replay 2,048 seeded layouts, rebuilt independently for each mode."""
    config = Config(ocr=OcrConfig(merge_special_require_full_wrap=assisted))
    with asyncio.Runner() as runner:
        for index in range(256):
            seed = f"362-{kind}-{index}"
            lines, helpers, expected = _layout(kind, random.Random(seed))
            regions = runner.run(dispatch(lines, 3000, 5000, config, model_assisted_other_textlines=helpers))
            try:
                _assert_layout(regions, expected)
            except AssertionError as error:
                error.add_note(f"Reproduction seed: {seed}, assisted={assisted}")
                raise
