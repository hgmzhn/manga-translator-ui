"""右键“抹字 / 整框涂抹蒙版”两个动作的测试。"""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop_qt_ui"))

from editor.controller_inpaint_service import (  # noqa: E402
    EditorControllerInpaintService,
)
from editor.mask_region import (  # noqa: E402
    build_regions_mask,
    region_bounds,
)

SHAPE = (100, 120)


def _region(x1=20, y1=30, x2=60, y2=70):
    return {
        "lines": [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]],
        "center": [(x1 + x2) / 2, (y1 + y2) / 2],
    }


def test_whole_box_fills_bounding_rectangle():
    mask = build_regions_mask([_region()], SHAPE, whole_box=True)

    assert mask.shape == SHAPE
    assert mask[30, 20] == 255
    assert mask[70, 60] == 255
    assert mask[50, 40] == 255
    # 框外保持空白
    assert mask[10, 10] == 0
    assert mask[90, 110] == 0


def test_erase_text_keeps_only_the_text_polygon():
    region = {
        "lines": [
            [[20, 30], [60, 30], [60, 40], [20, 40]],
            [[20, 60], [60, 60], [60, 70], [20, 70]],
        ]
    }
    mask = build_regions_mask([region], SHAPE, whole_box=False)

    assert mask[35, 40] == 255
    assert mask[65, 40] == 255
    # 两行文字之间的空隙不会被抹掉
    assert mask[50, 40] == 0


def test_erase_text_falls_back_to_box_without_polygons():
    region = {"white_frame_rect_local": [-10, -10, 10, 10], "center": [50, 50]}
    mask = build_regions_mask([region], SHAPE, whole_box=False)

    assert mask[50, 50] == 255
    assert mask[41, 41] == 255
    assert mask[10, 10] == 0


def test_multiple_regions_are_unioned():
    mask = build_regions_mask(
        [_region(10, 10, 30, 30), _region(70, 10, 90, 30)],
        SHAPE,
        whole_box=True,
    )

    assert mask[20, 20] == 255
    assert mask[20, 80] == 255
    assert mask[20, 50] == 0


def test_region_bounds_returns_none_without_geometry():
    assert region_bounds({}) is None
    assert region_bounds({"center": [10, 10]}) is None


class _FakeModel:
    def __init__(self, regions, mask=None, rgb_shape=None):
        self._regions = regions
        self._mask = mask
        self._rgb = (
            None
            if rgb_shape is None
            else np.zeros((rgb_shape[0], rgb_shape[1], 3), dtype=np.uint8)
        )
        self.repairs = []

    def get_regions(self):
        return self._regions

    def get_refined_mask(self):
        return self._mask

    def set_refined_mask(self, mask, *, repair=None):
        self._mask = mask
        self.repairs.append(repair)
        return mask

    def get_source_rgb(self):
        return self._rgb


def _service(model):
    controller = SimpleNamespace(
        logger=logging.getLogger("test-region-mask"),
        execute_command=lambda command: command.redo(),
        model=model,
    )
    return EditorControllerInpaintService(controller)


def test_mask_regions_marks_text_area_and_triggers_repair():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=False) is True
    assert model._mask is not None
    assert model._mask.shape == SHAPE
    assert model._mask[35, 40] == 255
    assert model.repairs and np.any(model.repairs[-1])


def test_mask_regions_whole_box_uses_rectangle():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask[50, 40] == 255


def test_mask_regions_keeps_existing_mask_pixels():
    existing = np.zeros(SHAPE, dtype=np.uint8)
    existing[5:15, 5:15] = 255
    model = _FakeModel([_region()], mask=existing, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask[10, 10] == 255
    assert model._mask[50, 40] == 255


def test_mask_regions_is_idempotent():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    first = model._mask.copy()
    assert service.mask_regions([0], whole_box=True) is False
    assert np.array_equal(model._mask, first)


def test_mask_regions_ignores_invalid_indices():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([], whole_box=True) is False
    assert service.mask_regions([5, "x"], whole_box=True) is False
    assert model._mask is None


def test_mask_regions_prefers_refined_mask_shape():
    existing = np.zeros((40, 50), dtype=np.uint8)
    model = _FakeModel([_region(10, 10, 30, 30)], mask=existing, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask.shape == (40, 50)


def test_mask_points_are_scaled_when_mask_differs_from_image():
    """蒙版分辨率与源图不同（如半尺寸 mask）时，区域坐标要等比缩放。"""
    image_shape = (200, 200)
    half_mask = np.zeros((100, 100), dtype=np.uint8)
    model = _FakeModel([_region(40, 40, 120, 120)], mask=half_mask, rgb_shape=image_shape)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask.shape == (100, 100)
    # 图像坐标 40..120 → 蒙版坐标 20..60
    assert model._mask[40, 40] == 255
    assert model._mask[15, 15] == 0
