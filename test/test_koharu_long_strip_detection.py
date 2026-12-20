import asyncio
import os

import numpy as np

from manga_translator.detection.koharu_layout_highres import (
    KoharuLayoutHighresDetector,
    _DetItem,
)


def _make_detector(input_size: int = 1920) -> KoharuLayoutHighresDetector:
    det = KoharuLayoutHighresDetector()
    det.input_size = input_size
    return det


def test_plan_long_strip_slices_skips_regular_pages():
    det = _make_detector(1920)
    assert det._plan_long_strip_slices(np.full((1440, 1024, 3), 255, dtype=np.uint8)) is None
    assert det._plan_long_strip_slices(np.full((6307, 4535, 3), 255, dtype=np.uint8)) is None
    assert det._plan_long_strip_slices(np.full((2400, 720, 3), 255, dtype=np.uint8)) is None
    assert det._plan_long_strip_slices(np.full((1400, 2000, 3), 255, dtype=np.uint8)) is None


def test_plan_long_strip_slices_vertical_gutters_and_tail_merge():
    det = _make_detector(1920)
    rng = np.random.default_rng(7)
    # 5600px strip with clean blank gutters around y=1600..1720 and y=3400..3520,
    # leaving ~2140px (<= 1.15 * 1920) at the end with no further gutter -> merged into one tail slice.
    img = rng.integers(0, 256, size=(5600, 720, 3), dtype=np.uint8)
    img[1600:1720, :, :] = 255
    img[3400:3520, :, :] = 255

    plan = det._plan_long_strip_slices(img)
    assert plan is not None
    is_vertical, slices = plan
    assert is_vertical is True
    assert len(slices) == 3
    assert all(not fs and not fe for _, _, fs, fe in slices)
    assert 1600 <= slices[0][1] <= 1720
    assert slices[1][0] == slices[0][1]
    assert 3400 <= slices[1][1] <= 3520
    assert slices[2][0] == slices[1][1]
    assert slices[2][1] == 5600


def test_plan_long_strip_slices_forced_overlap_and_small_input_size():
    rng = np.random.default_rng(42)
    noisy = rng.integers(0, 256, size=(5000, 720, 3), dtype=np.uint8)

    det = _make_detector(1920)
    plan = det._plan_long_strip_slices(noisy)
    assert plan is not None
    is_vertical, slices = plan
    assert is_vertical is True
    assert len(slices) >= 3
    assert slices[0][0] == 0 and slices[0][2] is False and slices[0][3] is True
    assert slices[-1][1] == 5000 and slices[-1][3] is False
    for idx in range(len(slices) - 1):
        assert slices[idx][1] > slices[idx + 1][0]
        assert slices[idx][3] is True
        assert slices[idx + 1][2] is True

    # Small input_size must still make bounded forward progress without stalling
    det_small = _make_detector(256)
    small_noisy = rng.integers(0, 256, size=(1200, 120, 3), dtype=np.uint8)
    plan_small = det_small._plan_long_strip_slices(small_noisy)
    assert plan_small is not None
    _, slices_small = plan_small
    assert len(slices_small) < 20
    assert slices_small[0][0] == 0 and slices_small[-1][1] == 1200


def test_plan_long_strip_slices_horizontal_gutters():
    det = _make_detector(1920)
    rng = np.random.default_rng(13)
    img = rng.integers(0, 256, size=(720, 5000, 3), dtype=np.uint8)
    img[:, 1550:1670, :] = 255
    img[:, 3300:3420, :] = 255

    plan = det._plan_long_strip_slices(img)
    assert plan is not None
    is_vertical, slices = plan
    assert is_vertical is False
    assert all(not fs and not fe for _, _, fs, fe in slices)
    assert 1550 <= slices[0][1] <= 1670
    assert 3300 <= slices[1][1] <= 3420
    assert slices[-1][1] == 5000


def test_suppress_duplicates_prefers_interior_over_higher_score_edge_clipped():
    clipped_stub = _DetItem(
        label="text",
        score=0.848,
        bbox=np.array([229.7, 9730.8, 512.8, 9787.9], dtype=np.float32),
        mask_x=230,
        mask_y=9731,
        mask=np.full((57, 283), 255, dtype=np.uint8),
        edge_clipped=True,
    )
    complete_box = _DetItem(
        label="text",
        score=0.712,
        bbox=np.array([236.1, 9702.8, 512.1, 9794.2], dtype=np.float32),
        mask_x=236,
        mask_y=9703,
        mask=np.full((91, 276), 255, dtype=np.uint8),
        edge_clipped=False,
    )

    kept = KoharuLayoutHighresDetector._suppress_duplicates([clipped_stub, complete_box], iou_thr=0.50)
    assert len(kept) == 1
    assert kept[0] is complete_box


def test_detect_long_strip_saves_verbose_slices_and_marks_forced_edges(tmp_path, monkeypatch):
    det = _make_detector(1920)
    img = np.full((3400, 720, 3), 255, dtype=np.uint8)
    slices = [(0, 1920, False, True), (1560, 3400, True, False)]

    call_idx = {"n": 0}

    def fake_predict(slice_img, **kwargs):
        idx = call_idx["n"]
        call_idx["n"] += 1
        if idx == 0:
            # Complete box inside slice 0
            return [
                _DetItem(
                    label="text",
                    score=0.71,
                    bbox=np.array([200.0, 1520.0, 500.0, 1620.0], dtype=np.float32),
                    mask_x=200,
                    mask_y=1520,
                    mask=np.full((100, 300), 255, dtype=np.uint8),
                )
            ]
        # Half-clipped higher-score stub touching forced top edge of slice 1
        return [
            _DetItem(
                label="text",
                score=0.88,
                bbox=np.array([200.0, 2.0, 500.0, 60.0], dtype=np.float32),
                mask_x=200,
                mask_y=2,
                mask=np.full((58, 300), 255, dtype=np.uint8),
            )
        ]

    monkeypatch.setattr(det, "_predict_patch_items", fake_predict)

    mapped = det._detect_long_strip(
        img,
        is_vertical=True,
        slices=slices,
        text_thr=0.25,
        sfx_thr=0.40,
        bubble_thr=0.40,
        need_bubbles=True,
        verbose=True,
        result_path_fn=lambda name: str(tmp_path / name),
    )

    assert os.path.exists(tmp_path / "rearrange_0.png")
    assert os.path.exists(tmp_path / "rearrange_1.png")
    assert len(mapped) == 2
    assert mapped[0].edge_clipped is False
    assert mapped[1].edge_clipped is True
    kept = det._suppress_duplicates(mapped, iou_thr=det._DEFAULT_NMS_IOU)
    assert len(kept) == 1
    assert kept[0].bbox[1] == 1520.0


def test_infer_uses_fixed_nms_iou_regardless_of_box_threshold(monkeypatch):
    det = _make_detector(1920)
    img = np.full((600, 600, 3), 255, dtype=np.uint8)
    # Paint dark text ink inside the region so _clean_lettering_mask keeps masks intact
    img[120:180, 120:280] = 0

    def fake_predict(patch, **kwargs):
        # Two overlapping boxes with IoU ~ 0.625 (>= 0.50 fixed NMS, < 0.70 CLI box_threshold)
        return [
            _DetItem(
                label="text",
                score=0.90,
                bbox=np.array([100.0, 100.0, 300.0, 200.0], dtype=np.float32),
                mask_x=100,
                mask_y=100,
                mask=np.full((100, 200), 255, dtype=np.uint8),
            ),
            _DetItem(
                label="text",
                score=0.75,
                bbox=np.array([100.0, 100.0, 260.0, 190.0], dtype=np.float32),
                mask_x=100,
                mask_y=100,
                mask=np.full((90, 160), 255, dtype=np.uint8),
            ),
        ]

    monkeypatch.setattr(det, "_predict_patch_items", fake_predict)

    textlines, _, _ = asyncio.run(
        det._infer(
            img,
            detect_size=1920,
            text_threshold=0.25,
            box_threshold=0.70,
            unclip_ratio=2.3,
        )
    )
    assert len(textlines) == 1


def test_detect_skips_common_black_border_for_small_images():
    det = _make_detector(1920)
    seen_shapes = []

    async def fake_detect(image, *args, **kwargs):
        seen_shapes.append(image.shape[:2])
        return [], np.zeros(image.shape[:2], dtype=np.uint8), None

    det._detect = fake_detect
    small = np.full((240, 300, 3), 255, dtype=np.uint8)
    asyncio.run(det.detect(small, 1920, 0.25, 0.5, 2.3))
    assert seen_shapes == [(240, 300)]
