import sys
import time
from pathlib import Path

import cv2
import numpy as np

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from manga_translator.rendering import chinese_linebreak as cl


def _reference_full_mask_overflow(polygon: np.ndarray, bubble_mask: np.ndarray) -> int:
    candidate_mask = np.zeros(bubble_mask.shape[:2], dtype=np.uint8)
    cv2.fillPoly(candidate_mask, [np.rint(polygon).astype(np.int32)], 255)
    candidate_pixels = candidate_mask > 0
    if int(np.count_nonzero(candidate_pixels)) <= 0:
        return 1 << 60
    return int(np.count_nonzero(candidate_pixels & (bubble_mask <= 0)))


def test_merge_lines_to_target_segments_exact_below_threshold():
    lines = ["身为商人，", "没有", "什么", "比掌握", "情报更", "有用的了"]
    candidates = cl._merge_lines_to_target_segments(lines, 3)
    assert len(candidates) == 10
    assert ["身为商人，没有", "什么比掌握", "情报更有用的了"] in candidates


def test_merge_lines_to_target_segments_bounded_on_combinatorial_explosion():
    # C(34, 11) = 285,885,600 and C(199, 24) > 10^30 — previously caused OOM.
    for count, target in ((35, 12), (60, 15), (200, 25)):
        lines = [f"段{i:02d}" for i in range(count)]
        joined = "".join(lines)

        t0 = time.perf_counter()
        candidates = cl._merge_lines_to_target_segments(lines, target)
        elapsed = time.perf_counter() - t0

        assert elapsed < 1.0, f"Unexpectedly slow for ({count}, {target}): {elapsed:.3f}s"
        assert 1 <= len(candidates) <= cl._MAX_PARTITION_CANDIDATES
        seen = set()
        for parts in candidates:
            assert len(parts) == target
            assert all(parts)
            assert "".join(parts) == joined
            key = tuple(parts)
            assert key not in seen
            seen.add(key)


def test_merge_lines_to_target_segments_finds_balanced_dp_optimum():
    # 30 uniform-length units split into 10 segments has a unique perfectly balanced partition (3 units per segment).
    lines = ["甲乙"] * 30
    candidates = cl._merge_lines_to_target_segments(lines, 10)
    assert 1 <= len(candidates) <= cl._MAX_PARTITION_CANDIDATES
    assert ["甲乙甲乙甲乙"] * 10 in candidates


def test_choose_chinese_bubble_linebreak_caps_candidates_on_long_text(monkeypatch):
    # Mock semantic units to 36 distinct chunks so no HanLP model download is needed.
    chunks = [f"词{i:02d}" for i in range(36)]
    source_text = "".join(chunks)
    units = tuple(cl.SemanticUnit(chunk) for chunk in chunks)
    monkeypatch.setattr(cl, "_semantic_units", lambda text: units if text == source_text else None)

    eval_calls = 0

    def fake_evaluate(candidate_text: str):
        nonlocal eval_calls
        eval_calls += 1
        segs = cl._split_br_text(candidate_text)
        return cl.BubbleLinebreakEvaluation(
            text_with_br=candidate_text,
            required_width=100.0,
            required_height=200.0,
            n_segments=len(segs),
            dst_points=np.array([[[0, 0], [100, 0], [100, 200], [0, 200]]], dtype=np.float32),
            overflow_pixels=0,
        )

    t0 = time.perf_counter()
    choice = cl.choose_chinese_bubble_linebreak_with_trace(
        source_text=source_text,
        current_text="[BR]".join(["".join(chunks[i : i + 3]) for i in range(0, 36, 3)]),
        font_size=24,
        target_segments=12,
        total_budget=2600.0,
        line_budget=180.0,
        horizontal=True,
        letter_spacing=1.0,
        evaluate=fake_evaluate,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0
    assert choice is not None and choice.selected is not None
    assert eval_calls <= cl._MAX_BUBBLE_LINEBREAK_CANDIDATES
    assert choice.selected.n_segments == 12
    assert "".join(cl._split_br_text(choice.selected.text_with_br)) == source_text


def test_bubble_mask_overflow_pixels_roi_matches_full_mask_exactly():
    mask = np.zeros((320, 260), dtype=np.uint8)
    cv2.ellipse(mask, (130, 160), (70, 90), 0, 0, 360, 255, -1)

    polygons = [
        # Fully inside
        np.array([[100, 110], [160, 110], [160, 210], [100, 210]], dtype=np.float32),
        # Partially overflowing the bubble ellipse
        np.array([[60, 80], [205, 80], [205, 240], [60, 240]], dtype=np.float32),
        # Rotated polygon
        np.array([[120, 60], [210, 120], [150, 250], [60, 190]], dtype=np.float32),
        # Partially outside image bounds (negative and > width/height)
        np.array([[-30, -20], [140, -10], [150, 180], [-20, 170]], dtype=np.float32),
        np.array([[140, 180], [310, 180], [310, 360], [140, 360]], dtype=np.float32),
        # Completely outside image bounds
        np.array([[-100, -100], [-10, -100], [-10, -10], [-100, -10]], dtype=np.float32),
    ]

    for poly in polygons:
        expected = _reference_full_mask_overflow(poly, mask)
        actual = cl.bubble_mask_overflow_pixels(poly[None, :, :], mask)
        assert actual == expected


def test_is_chinese_linebreak_debug_recording():
    class DummyCfg:
        pass

    cfg = DummyCfg()
    assert cl.is_chinese_linebreak_debug_recording(None) is False
    assert cl.is_chinese_linebreak_debug_recording(cfg) is False
    cfg._chinese_linebreak_debug_records = None
    assert cl.is_chinese_linebreak_debug_recording(cfg) is False
    cfg._chinese_linebreak_debug_records = []
    assert cl.is_chinese_linebreak_debug_recording(cfg) is True
