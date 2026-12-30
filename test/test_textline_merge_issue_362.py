import asyncio
import sys
from pathlib import Path

import numpy as np

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from manga_translator.config import Config, OcrConfig
from manga_translator.detection import _apply_yolo_label_infection, merge_detection_boxes
from manga_translator.ocr.common import CommonOCR
from manga_translator.textline_merge import dispatch as merge_dispatch
from manga_translator.utils import Quadrilateral


class _DummyOCR(CommonOCR):
    async def _recognize(self, *args, **kwargs):
        return []


def _quad(x1: float, y1: float, x2: float, y2: float, text: str = "", label: str = None, prob: float = 0.95) -> Quadrilateral:
    pts = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
    q = Quadrilateral(pts, text, prob)
    if label is not None:
        q.det_label = label
        q.yolo_label = label
    return q


def _cfg(full_wrap: bool) -> Config:
    return Config(
        ocr=OcrConfig(
            merge_gamma=0.8,
            merge_sigma=2.5,
            merge_edge_ratio_threshold=0.0,
            merge_special_require_full_wrap=full_wrap,
        )
    )


def test_cross_orientation_yolo_infection_blocked_but_containment_allowed():
    # Issue #362 Sample A: vertical qipao slashes across horizontal English lines.
    main_lines = [
        _quad(1867, 4399, 2010, 4447, "WE'RE"),
        _quad(1814, 4442, 2061, 4491, "RETURNING"),
        _quad(1811, 4491, 2085, 4532, "TO THE KEEP"),
        _quad(1797, 4532, 2100, 4580, "WITH A GROUP"),
        _quad(1802, 4575, 2092, 4624, "OF CIVILIANS."),
    ]
    yolo_boxes = [
        _quad(1737, 4159, 2153, 4856, "other", label="other", prob=0.96),
        _quad(1877, 4399, 2014, 4447, "changfangtiao", label="changfangtiao", prob=0.64),
        _quad(1868, 4442, 2070, 4492, "changfangtiao", label="changfangtiao", prob=0.58),
        _quad(1871, 4485, 2085, 4534, "changfangtiao", label="changfangtiao", prob=0.47),
        _quad(1798, 4466, 1877, 4628, "qipao", label="qipao", prob=0.41),
    ]
    _apply_yolo_label_infection(main_lines, yolo_boxes, min_overlap_ratio=0.05)
    assert getattr(main_lines[3], "det_label", None) != "qipao"
    assert getattr(main_lines[0], "det_label", None) == "changfangtiao"

    # Whole-bubble wide qipao that fully CONTAINS a short vertical Japanese column is still allowed.
    jp_vertical = _quad(120, 100, 145, 145, "あ")
    wide_qipao = _quad(100, 95, 220, 150, "qipao", label="qipao", prob=0.9)
    _apply_yolo_label_infection([jp_vertical], [wide_qipao], min_overlap_ratio=0.05)
    assert getattr(jp_vertical, "det_label", None) == "qipao"

    # Degenerate zero-area boxes must not crash infection.
    degen = _quad(10, 10, 10, 50, "")
    _apply_yolo_label_infection([degen], [wide_qipao], min_overlap_ratio=0.05)


def test_issue_362_sample_a_does_not_tear_preinfected_or_full_pipeline():
    # Direct dispatch with pre-infected labels (matches Sample A fixture in Issue #362).
    for full_wrap in (True, False):
        lines = [
            _quad(1867, 4399, 2010, 4447, "WE'RE", label="changfangtiao"),
            _quad(1814, 4442, 2061, 4491, "RETURNING", label="changfangtiao"),
            _quad(1811, 4491, 2085, 4532, "TO THE KEEP", label="changfangtiao"),
            _quad(1797, 4532, 2100, 4580, "WITH A GROUP", label="qipao"),
            _quad(1802, 4575, 2092, 4624, "OF CIVILIANS."),
        ]
        other = _quad(1737, 4159, 2153, 4856, "other", label="other", prob=0.96)
        regions = asyncio.run(
            merge_dispatch(
                lines,
                3508,
                4961,
                _cfg(full_wrap),
                model_assisted_other_textlines=([other] if full_wrap else None),
            )
        )
        assert len(regions) == 1
        assert regions[0].texts == [
            "WE'RE",
            "RETURNING",
            "TO THE KEEP",
            "WITH A GROUP",
            "OF CIVILIANS.",
        ]

    # Full merge_detection_boxes -> dispatch pipeline.
    mains = [
        _quad(1867, 4399, 2010, 4447, "WE'RE"),
        _quad(1814, 4442, 2061, 4491, "RETURNING"),
        _quad(1811, 4491, 2085, 4532, "TO THE KEEP"),
        _quad(1797, 4532, 2100, 4580, "WITH A GROUP"),
        _quad(1802, 4575, 2092, 4624, "OF CIVILIANS."),
    ]
    yolos = [
        _quad(1737, 4159, 2153, 4856, "other", label="other", prob=0.96),
        _quad(1877, 4399, 2014, 4447, "changfangtiao", label="changfangtiao", prob=0.64),
        _quad(1868, 4442, 2070, 4492, "changfangtiao", label="changfangtiao", prob=0.58),
        _quad(1871, 4485, 2085, 4534, "changfangtiao", label="changfangtiao", prob=0.47),
        _quad(1798, 4466, 1877, 4628, "qipao", label="qipao", prob=0.41),
    ]
    merged = merge_detection_boxes(yolos, mains, overlap_threshold=0.1)
    fwd = [q for q in merged if getattr(q, "det_label", None) != "other"]
    aux = [q for q in merged if getattr(q, "det_label", None) == "other"]
    regions = asyncio.run(merge_dispatch(fwd, 3508, 4961, _cfg(True), model_assisted_other_textlines=aux))
    assert len(regions) == 1
    assert len(regions[0].lines) == 5


def test_issue_362_sample_b_13_line_bubble_stays_single_block():
    coords = [
        (1378, 906, 1495, 957, "qipao"),
        (1283, 954, 1597, 1012, None),
        (1283, 1002, 1611, 1050, None),
        (1283, 1046, 1621, 1105, None),
        (1310, 1098, 1577, 1146, None),
        (1327, 1149, 1573, 1197, None),
        (1310, 1197, 1594, 1245, None),
        (1272, 1245, 1625, 1293, None),
        (1317, 1289, 1553, 1348, None),
        (1327, 1337, 1553, 1395, "qipao"),
        (1341, 1389, 1549, 1436, None),
        (1348, 1433, 1553, 1491, "qipao"),
        (1276, 1481, 1611, 1539, "changfangtiao"),
    ]
    for full_wrap in (True, False):
        lines = [_quad(x1, y1, x2, y2, f"L{i}", label=lbl) for i, (x1, y1, x2, y2, lbl) in enumerate(coords)]
        other = _quad(1136, 770, 1734, 1656, "other", label="other", prob=0.95)
        regions = asyncio.run(
            merge_dispatch(
                lines,
                7007,
                4961,
                _cfg(full_wrap),
                model_assisted_other_textlines=([other] if full_wrap else None),
            )
        )
        assert len(regions) == 1
        assert regions[0].texts == [f"L{i}" for i in range(13)]


def test_issue_362_sample_c_double_bubble_splits_and_recovers_clipped_first_line():
    # Top bubble: 5 lines (line 0 only 53.1% covered by `other` top y=2339).
    # 136px blank gap between y=2560 and y=2696. Bottom bubble: 7 lines.
    coords = [
        (1138, 2315, 1368, 2364),
        (1128, 2364, 1404, 2412),
        (1114, 2412, 1417, 2461),
        (1107, 2461, 1407, 2509),
        (1179, 2509, 1310, 2560),
        (1242, 2696, 1446, 2744),
        (1254, 2744, 1438, 2792),
        (1189, 2795, 1497, 2836),
        (1174, 2846, 1533, 2887),
        (1179, 2894, 1509, 2935),
        (1177, 2940, 1528, 2989),
        (1242, 2989, 1463, 3037),
    ]
    for full_wrap in (True, False):
        lines = [_quad(x1, y1, x2, y2, f"L{i}", label="changfangtiao") for i, (x1, y1, x2, y2) in enumerate(coords)]
        other = _quad(1044, 2339, 1594, 3182, "other", label="other", prob=0.95)
        regions = asyncio.run(
            merge_dispatch(
                lines,
                3508,
                4961,
                _cfg(full_wrap),
                model_assisted_other_textlines=([other] if full_wrap else None),
            )
        )
        regions_sorted = sorted(regions, key=lambda r: float(np.min(r.lines[0][:, 1])))
        assert [len(r.lines) for r in regions_sorted] == [5, 7]
        assert regions_sorted[0].texts == [f"L{i}" for i in range(5)]
        assert regions_sorted[1].texts == [f"L{i}" for i in range(5, 12)]

    # Higher unclip_ratio (e.g. 2.5) expands line heights (56..63) and shrinks the blank gap (123px, 1.95x max);
    # the double bubble must still split cleanly into [5, 7] while recovering the clipped top line.
    coords_unclip25 = [
        (1133, 2310, 1373, 2366),
        (1126, 2359, 1407, 2415),
        (1109, 2410, 1421, 2465),
        (1097, 2451, 1414, 2519),
        (1177, 2507, 1315, 2565),
        (1235, 2688, 1453, 2751),
        (1247, 2737, 1446, 2800),
        (1182, 2790, 1504, 2846),
        (1167, 2839, 1540, 2894),
        (1172, 2887, 1516, 2943),
        (1172, 2938, 1533, 2994),
        (1235, 2981, 1467, 3044),
    ]
    lines_u25 = [_quad(x1, y1, x2, y2, f"L{i}", label="changfangtiao") for i, (x1, y1, x2, y2) in enumerate(coords_unclip25)]
    other_u25 = _quad(1044, 2339, 1594, 3182, "other", label="other", prob=0.95)
    regs_u25 = asyncio.run(
        merge_dispatch(lines_u25, 3508, 4961, _cfg(True), model_assisted_other_textlines=[other_u25])
    )
    regs_u25_sorted = sorted(regs_u25, key=lambda r: float(np.min(r.lines[0][:, 1])))
    assert [len(r.lines) for r in regs_u25_sorted] == [5, 7]
    assert regs_u25_sorted[0].texts == [f"L{i}" for i in range(5)]
    assert regs_u25_sorted[1].texts == [f"L{i}" for i in range(5, 12)]


def test_moderate_gap_and_varied_line_heights_inside_other_stay_merged():
    # Genuine loose single caption (gap = 80px = 1.43x line_h <= 1.8x) must NOT split.
    loose_lines = [
        _quad(100, 100, 380, 156, "SAINT PRISILIA", label="changfangtiao"),
        _quad(140, 236, 340, 292, "FORTRESS", label="changfangtiao"),
    ]
    other1 = _quad(80, 80, 400, 320, "other", label="other")
    regs1 = asyncio.run(merge_dispatch(loose_lines, 800, 800, _cfg(True), model_assisted_other_textlines=[other1]))
    assert len(regs1) == 1
    assert len(regs1[0].lines) == 2

    # Different line heights (32 vs 52, gap 90px -> 90/52 = 1.73 <= 1.8) inside one `other` must stay merged.
    varied = [
        _quad(100, 100, 300, 132, "SMALL", label="qipao"),
        _quad(100, 222, 300, 274, "LARGE", label="qipao"),
    ]
    other2 = _quad(80, 80, 320, 296, "other", label="other")
    regs2 = asyncio.run(merge_dispatch(varied, 800, 800, _cfg(True), model_assisted_other_textlines=[other2]))
    assert len(regs2) == 1
    assert len(regs2[0].lines) == 2


def test_split_singleton_remains_available_for_geometric_merge():
    # Bubble A (2 lines inside `other`) separated by huge gap from Bubble B (1 line inside `other` + 1 line outside `other`).
    lines = [
        _quad(100, 100, 300, 148, "A1", label="changfangtiao"),
        _quad(100, 152, 300, 200, "A2", label="changfangtiao"),
        _quad(100, 360, 300, 408, "B1", label="changfangtiao"),
        _quad(100, 412, 300, 460, "B2", label="changfangtiao"),
    ]
    # `other` wraps A1, A2, B1 (gap 160px > 2*48) but excludes B2 completely.
    other = _quad(80, 80, 320, 410, "other", label="other")
    regs = asyncio.run(merge_dispatch(lines, 800, 800, _cfg(True), model_assisted_other_textlines=[other]))
    regs_sorted = sorted(regs, key=lambda r: float(np.min(r.lines[0][:, 1])))
    assert [r.texts for r in regs_sorted] == [["A1", "A2"], ["B1", "B2"]]


def test_issue_362_sample_d_single_letter_line_merges_with_and_without_ocr_direction():
    def _make_sample_d():
        return [
            _quad(828, 1366, 859, 1414, "I"),
            _quad(704, 1424, 990, 1480, "THOUGHT"),
            _quad(760, 1484, 937, 1555, "THEY"),
            _quad(741, 1552, 976, 1615, "WOULD"),
            _quad(741, 1610, 966, 1685, "NEVER"),
            _quad(753, 1683, 976, 1746, "LEAVE."),
        ]

    # 1) Direct dispatch without OCR assigned_direction, both full_wrap modes.
    for full_wrap in (True, False):
        lines = _make_sample_d()
        other = _quad(637, 1196, 1070, 1905, "other", label="other")
        regs = asyncio.run(
            merge_dispatch(
                lines,
                3508,
                4961,
                _cfg(full_wrap),
                model_assisted_other_textlines=([other] if full_wrap else None),
            )
        )
        assert len(regs) == 1
        assert regs[0].direction == "h"
        assert regs[0].texts == ["I", "THOUGHT", "THEY", "WOULD", "NEVER", "LEAVE."]

    # 2) Through CommonOCR._generate_text_direction (pre-OCR empty text): "I" gets assigned_direction='h'.
    lines_pre_ocr = [_quad(q.aabb.x, q.aabb.y, q.aabb.x + q.aabb.w, q.aabb.y + q.aabb.h, "") for q in _make_sample_d()]
    ocr = _DummyOCR()
    dir_map = {id(q): d for q, d in ocr._generate_text_direction(lines_pre_ocr)}
    assert dir_map[id(lines_pre_ocr[0])] == "h"
    for q in lines_pre_ocr:
        q.assigned_direction = dir_map[id(q)]
    for q, txt in zip(lines_pre_ocr, ["I", "THOUGHT", "THEY", "WOULD", "NEVER", "LEAVE."]):
        q.text = txt
    regs_ocr = asyncio.run(merge_dispatch(lines_pre_ocr, 3508, 4961, _cfg(False)))
    assert len(regs_ocr) == 1
    assert regs_ocr[0].direction == "h"

    # 3) Even if an upstream OCR explicitly assigned 'v' to "I", merge still succeeds.
    lines_forced_v = _make_sample_d()
    lines_forced_v[0].assigned_direction = "v"
    for q in lines_forced_v[1:]:
        q.assigned_direction = "h"
    regs_forced_v = asyncio.run(merge_dispatch(lines_forced_v, 3508, 4961, _cfg(False)))
    assert len(regs_forced_v) == 1
    assert regs_forced_v[0].direction == "h"

    # 4) 2-line bubbles where single-char "I" has larger area ("I" 44x48 + "GO" 64x32),
    # or stronger inverse aspect ratio ("I" 25x48 inv=1.92 + "THE" 80x48 ar=1.67):
    # all merge and resolve direction to 'h' in top-to-bottom order.
    for short_pair, expected_texts in (
        ([_quad(110, 100, 154, 148, "I"), _quad(100, 156, 164, 188, "GO")], ["I", "GO"]),
        ([_quad(135, 100, 166, 148, "I"), _quad(100, 156, 200, 204, "GO")], ["I", "GO"]),
        ([_quad(128, 100, 153, 148, "I"), _quad(100, 156, 180, 204, "THE")], ["I", "THE"]),
    ):
        regs_pair = asyncio.run(merge_dispatch(short_pair, 500, 500, _cfg(False)))
        assert len(regs_pair) == 1
        assert regs_pair[0].direction == "h"
        assert regs_pair[0].texts == expected_texts

    # Pre-OCR direction voting on 2-line ["I", "THE"] must assign 'h' to both boxes.
    two_line_pre_ocr = [_quad(128, 100, 153, 148, ""), _quad(100, 156, 180, 204, "")]
    assert [d for _, d in ocr._generate_text_direction(two_line_pre_ocr)] == ["h", "h"]


def test_negative_guards_preserve_japanese_vertical_and_reject_stray_symbols():
    # 1) Disjoint vertical changfangtiao narration + qipao bubble inside one `other` stay separate.
    jp_lines = [
        _quad(100, 100, 130, 300, "ナレ1", label="changfangtiao"),
        _quad(138, 100, 168, 300, "ナレ2", label="changfangtiao"),
        _quad(230, 100, 260, 300, "セリフ1", label="qipao"),
        _quad(268, 100, 298, 300, "セリフ2", label="qipao"),
    ]
    shared_other = _quad(80, 80, 320, 320, "other", label="other")
    regs_jp = asyncio.run(
        merge_dispatch(jp_lines, 600, 600, _cfg(True), model_assisted_other_textlines=[shared_other])
    )
    assert len(regs_jp) == 2

    # 2) Non-alpha stray boxes ("7", "!"), multi-char vertical column, and onomatopoeia must NOT merge into horizontal line,
    # even after CommonOCR._generate_text_direction assigns directions pre-OCR.
    ocr = _DummyOCR()
    for text_val, lbl, coords in [
        ("7", None, (210, 145, 240, 192)),
        ("!", None, (210, 145, 240, 192)),
        ("I", "onomatopoeia", (210, 145, 240, 192)),
        ("ああ", None, (210, 90, 240, 192)),
    ]:
        h_base = _quad(100, 200, 360, 250, "")
        neg_box = _quad(*coords, "", label=lbl)
        for q, d in ocr._generate_text_direction([neg_box, h_base]):
            q.assigned_direction = d
        neg_box.text = text_val
        h_base.text = "HELLO WORLD"
        regs_neg = asyncio.run(merge_dispatch([neg_box, h_base], 600, 600, _cfg(False)))
        assert len(regs_neg) == 2, f"Expected separate blocks for {text_val!r} ({lbl})"

    # 3) Sample D inside `other` with a labeled line (`qipao`) and large sibling font_size (71 vs "I" width 31):
    # small-font filter must use line height (48) so "I" is NOT dropped from the bubble.
    sample_d_labeled = [
        _quad(828, 1366, 859, 1414, "I"),
        _quad(704, 1424, 990, 1480, "THOUGHT", label="qipao"),
        _quad(760, 1484, 937, 1555, "THEY"),
        _quad(741, 1552, 976, 1615, "WOULD"),
        _quad(741, 1610, 966, 1685, "NEVER"),
        _quad(753, 1683, 976, 1746, "LEAVE."),
    ]
    sample_d_other = _quad(637, 1196, 1070, 1905, "other", label="other")
    regs_d_lbl = asyncio.run(
        merge_dispatch(sample_d_labeled, 3508, 4961, _cfg(True), model_assisted_other_textlines=[sample_d_other])
    )
    assert len(regs_d_lbl) == 1
    assert regs_d_lbl[0].texts == ["I", "THOUGHT", "THEY", "WOULD", "NEVER", "LEAVE."]

    # 4) Japanese vertical bubble with 1 tall column (30x200) + 2 slightly-wide single-char boxes (35x30)
    # must preserve vertical direction ('v') via largest-box area instead of flipping to 'h'.
    jp_mixed_v = [
        _quad(200, 100, 230, 300, "縦長い台詞"),
        _quad(160, 100, 195, 130, "あ"),
        _quad(120, 100, 155, 130, "っ"),
    ]
    jp_mixed_other = _quad(100, 80, 250, 320, "other", label="other")
    jp_mixed_v[0].det_label = "qipao"
    regs_jp_v = asyncio.run(
        merge_dispatch(jp_mixed_v, 500, 500, _cfg(True), model_assisted_other_textlines=[jp_mixed_other])
    )
    assert len(regs_jp_v) == 1
    assert regs_jp_v[0].direction == "v"


def test_partial_wrap_recovery_rejects_diagonal_subbubble_and_keeps_aligned_edge_lines():
    # Real 020_dldp20.png peanut-lobe bubble: "YOU!" sits diagonally below-right of "MOE..."
    # with only ~4% X-overlap and ~42% coverage by `other` — must NOT be pulled into main bubble.
    lines_020 = [
        _quad(184, 181, 455, 263, "EENY...", label="changfangtiao"),
        _quad(193, 258, 501, 333, "MEENY...", label="changfangtiao"),
        _quad(227, 331, 460, 409, "MOE...", label="changfangtiao"),
        _quad(452, 450, 641, 537, "YOU!"),
    ]
    other_020 = _quad(126, 35, 531, 559, "other", label="other")
    regs_020 = asyncio.run(
        merge_dispatch(lines_020, 3508, 4961, _cfg(True), model_assisted_other_textlines=[other_020])
    )
    regs_020_sorted = sorted(regs_020, key=lambda r: float(np.min(r.lines[0][:, 1])))
    assert [r.texts for r in regs_020_sorted] == [["EENY...", "MEENY...", "MOE..."], ["YOU!"]]

    # Clipped vertical column with 100% Y-overlap inside a vertical bubble's `other` is still recovered,
    # while a diagonally-offset vertical sub-bubble (0% Y-overlap) stays separate.
    jp_cols = [
        _quad(260, 100, 300, 300, "右列", label="qipao"),
        _quad(210, 100, 250, 300, "中列", label="qipao"),
        _quad(160, 100, 200, 300, "左端裁切列"),
        _quad(165, 315, 205, 440, "対角小吹き出し"),
    ]
    jp_other = _quad(180, 80, 320, 450, "other", label="other")
    regs_jp = asyncio.run(
        merge_dispatch(jp_cols, 600, 600, _cfg(True), model_assisted_other_textlines=[jp_other])
    )
    assert len(regs_jp) == 2
    sizes = sorted(len(r.lines) for r in regs_jp)
    assert sizes == [1, 3]


def test_horizontal_override_ignores_tall_unrelated_vertical_boxes():
    from manga_translator.textline_merge import _resolve_horizontal_override_direction

    # Giant vertical block (550x725) far below a wide horizontal box (566x315) must NOT trigger
    # the single-char horizontal override.
    wide = _quad(501, 2356, 1067, 2671, "")
    tall = _quad(493, 3052, 1043, 3777, "")
    assert _resolve_horizontal_override_direction([wide, tall]) is None

    # Legitimate short stacked pair "I"(44x48) + "GO"(64x32) still resolves to 'h'.
    short_i = _quad(110, 100, 154, 148, "I")
    word_go = _quad(100, 156, 164, 188, "GO")
    assert _resolve_horizontal_override_direction([short_i, word_go]) == "h"

    # Tie-break pair where single-char "I"(32x52, inv=1.625) has larger inverse aspect ratio and area
    # than "GO"(50x32, ar=1.5625) still resolves to 'h' without deadlock.
    tall_i = _quad(109, 100, 141, 152, "I")
    narrow_go = _quad(100, 160, 150, 192, "GO")
    assert _resolve_horizontal_override_direction([tall_i, narrow_go]) == "h"


def test_audit_hardening_detect_only_placeholder_font_size_and_stage2_singleton():
    # 1) detect_only/inpaint_only placeholder "TEXT" and YOLO label text must not disable
    # single-char merging, font_size preservation, or pre-OCR direction voting.
    for placeholder_text, is_yolo, lbl in [
        ("TEXT", False, None),
        ("qipao", True, "qipao"),
    ]:
        lines = [
            _quad(828, 1366, 859, 1414, placeholder_text, label=lbl),
            _quad(704, 1424, 990, 1480, placeholder_text, label=lbl),
            _quad(760, 1484, 937, 1555, placeholder_text),
            _quad(741, 1552, 976, 1615, placeholder_text),
            _quad(741, 1610, 966, 1685, placeholder_text),
            _quad(753, 1683, 976, 1746, placeholder_text),
        ]
        if is_yolo:
            lines[0].is_yolo_box = True
            lines[0].yolo_label = lbl
        ocr = _DummyOCR()
        dirs = {id(q): d for q, d in ocr._generate_text_direction(lines)}
        assert dirs[id(lines[0])] == "h"
        for full_wrap in (True, False):
            other = _quad(637, 1196, 1070, 1905, "other", label="other")
            regs = asyncio.run(
                merge_dispatch(
                    lines,
                    3508,
                    4961,
                    _cfg(full_wrap),
                    model_assisted_other_textlines=([other] if full_wrap else None),
                )
            )
            assert len(regs) == 1
            assert regs[0].direction == "h"
            assert len(regs[0].lines) == 6
            # Effective font_size must use line height (48), not narrow width (31).
            assert regs[0].font_size == 48

    # 2) Stage 1 split singleton (unlabeled B1) must NOT be prematurely emitted alone by Stage 2
    # when an unrelated qipao exists on the page and `other` is passed via model_assisted_other_textlines.
    lines_s2 = [
        _quad(100, 100, 300, 148, "A1", label="changfangtiao"),
        _quad(100, 152, 300, 200, "A2", label="changfangtiao"),
        _quad(100, 360, 300, 408, "B1"),
        _quad(100, 412, 300, 460, "B2"),
        _quad(600, 100, 760, 148, "OTHER_BUBBLE", label="qipao"),
    ]
    other_s2 = _quad(80, 80, 320, 410, "other", label="other")
    regs_s2 = asyncio.run(
        merge_dispatch(lines_s2, 900, 800, _cfg(True), model_assisted_other_textlines=[other_s2])
    )
    texts_sorted = sorted([r.texts for r in regs_s2])
    assert texts_sorted == [["A1", "A2"], ["B1", "B2"], ["OTHER_BUBBLE"]]

    # 3) Per-subgroup small-font filtering: shouted upper bubble (fs=90) + large gap + quieter lower bubble
    # (fs=48, 42, 48, 42) inside one `other` must NOT drop the 42px lines and tear the lower bubble.
    shout_and_quiet = [
        _quad(100, 100, 420, 190, "SHOUT1", label="changfangtiao"),
        _quad(100, 196, 420, 286, "SHOUT2", label="changfangtiao"),
        _quad(120, 500, 400, 548, "Q1", label="changfangtiao"),
        _quad(120, 552, 400, 594, "Q2", label="changfangtiao"),
        _quad(120, 598, 400, 646, "Q3", label="changfangtiao"),
        _quad(120, 650, 400, 692, "Q4", label="changfangtiao"),
    ]
    shared_other = _quad(80, 80, 440, 720, "other", label="other")
    regs_sq = asyncio.run(
        merge_dispatch(shout_and_quiet, 800, 900, _cfg(True), model_assisted_other_textlines=[shared_other])
    )
    regs_sq_sorted = sorted(regs_sq, key=lambda r: float(np.min(r.lines[0][:, 1])))
    assert [r.texts for r in regs_sq_sorted] == [["SHOUT1", "SHOUT2"], ["Q1", "Q2", "Q3", "Q4"]]

    # 4) Pre-OCR direction promotion must not let wider non-alpha ("7" 38x47) or short 2-char vertical
    # ("ああ" 30x60) bypass post-OCR rejection via fallthrough or FORCE MERGE.
    ocr = _DummyOCR()
    for neg_text, coords in [("7", (211, 145, 249, 192)), ("!", (211, 145, 249, 192)), ("ああ", (215, 134, 245, 194))]:
        h_base = _quad(100, 200, 360, 250, "")
        neg_box = _quad(*coords, "")
        for q, d in ocr._generate_text_direction([neg_box, h_base]):
            q.assigned_direction = d
        neg_box.text = neg_text
        h_base.text = "HELLO WORLD"
        regs_neg = asyncio.run(merge_dispatch([neg_box, h_base], 600, 600, _cfg(False)))
        assert len(regs_neg) == 2, f"Expected separate blocks for {neg_text!r} {coords}"


def test_audit_hardening_infection_45deg_continuity_and_unclip_overshoot():
    def _rot_rect(cx, cy, w, h, deg, label=None):
        rad = np.deg2rad(deg)
        c, s = np.cos(rad), np.sin(rad)
        hw, hh = w / 2.0, h / 2.0
        local = np.array([[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]], dtype=np.float64)
        rot = np.array([[c, -s], [s, c]], dtype=np.float64)
        pts = np.round(local @ rot.T + np.array([cx, cy])).astype(np.int32)
        q = Quadrilateral(pts, label or "", 0.95)
        if label is not None:
            q.det_label = label
            q.yolo_label = label
        return q

    # 1) Tilted textline at 44° and matching YOLO OBB at 46° (2° apart) must still infect cleanly.
    main_44 = _rot_rect(300, 300, 140, 32, 44.0)
    yolo_46 = _rot_rect(300, 300, 144, 34, 46.0, label="changfangtiao")
    _apply_yolo_label_infection([main_44], [yolo_46])
    assert main_44.det_label == "changfangtiao"

    # 2) Wide Japanese whole-bubble qipao wrapping a vertical column with 5px unclip overshoot
    # (~94% of main_box covered by yolo_box) must still allow infection.
    jp_col = _quad(200, 95, 232, 265, "縦書き")
    wide_qipao = _quad(100, 100, 420, 260, "qipao", label="qipao")
    _apply_yolo_label_infection([jp_col], [wide_qipao])
    assert jp_col.det_label == "qipao"


def test_partial_wrap_recovery_does_not_steal_line_closer_to_adjacent_box():
    # Real adjacent narration boxes where the lower box's `other` overshoots upward and overlaps
    # the upper box's bottom line by ~59%, while that line touches its own upper neighbor at 0px
    # (vs 20px away from the lower box). Partial-wrap recovery must NOT steal it.
    lines = [
        _quad(119, 512, 335, 553, "May is the last", label="changfangtiao"),
        _quad(96, 551, 360, 592, "descendant of the", label="changfangtiao"),
        _quad(65, 591, 388, 633, "famous demon-slayer", label="changfangtiao"),
        _quad(252, 653, 431, 691, "To avoid the", label="changfangtiao"),
        _quad(212, 693, 471, 729, "commotion of the", label="changfangtiao"),
        _quad(197, 730, 486, 769, "politics, she and her", label="changfangtiao"),
    ]
    lower_other = _quad(143, 600, 549, 910, "other", label="other")
    regs = asyncio.run(
        merge_dispatch(lines, 1000, 1000, _cfg(True), model_assisted_other_textlines=[lower_other])
    )
    regs_sorted = sorted(regs, key=lambda r: float(np.min(r.lines[0][:, 1])))
    assert [len(r.lines) for r in regs_sorted] == [3, 3]
    assert regs_sorted[0].texts == ["May is the last", "descendant of the", "famous demon-slayer"]
    assert regs_sorted[1].texts == ["To avoid the", "commotion of the", "politics, she and her"]
