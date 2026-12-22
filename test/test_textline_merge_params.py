import asyncio
import json
import sys
from pathlib import Path

import numpy as np

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from desktop_qt_ui.core.config_models import OcrSettings
from manga_translator.config import Config, OcrConfig
from manga_translator.textline_merge import dispatch, merge_bboxes_text_region
from manga_translator.utils import Quadrilateral


def _vertical_box(x1: float, y1: float, x2: float, y2: float, text: str = "あ") -> Quadrilateral:
    pts = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
    return Quadrilateral(pts, text, 0.95)


def test_merge_tolerance_defaults_stay_consistent():
    ocr_cfg = OcrConfig()
    ui_ocr_cfg = OcrSettings()
    example_cfg = json.loads((WORKSPACE_ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    group_cfg = json.loads(
        (WORKSPACE_ROOT / "manga_translator" / "server" / "data" / "group_config.json").read_text(encoding="utf-8")
    )

    assert ocr_cfg.merge_gamma == 0.8
    assert ocr_cfg.merge_sigma == 2.5
    assert ui_ocr_cfg.merge_gamma == 0.8
    assert ui_ocr_cfg.merge_sigma == 2.5
    assert example_cfg["ocr"]["merge_gamma"] == 0.8
    assert example_cfg["ocr"]["merge_sigma"] == 2.5
    assert group_cfg["groups"]["admin"]["parameter_config"]["ocr"]["merge_gamma"] == 0.8
    assert group_cfg["groups"]["admin"]["parameter_config"]["ocr"]["merge_sigma"] == 2.5


def test_dispatch_honors_merge_gamma_in_two_line_split():
    # Two vertical lines of width/font_size=20 with top-corner distance 33:
    # (1 + 0.5) * 20 = 30 < 33 < 36 = (1 + 0.8) * 20
    boxes = [
        _vertical_box(0, 0, 20, 120, "あと倒すと"),
        _vertical_box(33, 0, 53, 120, "報奨金も出ます"),
    ]

    cfg_strict = Config(ocr=OcrConfig(merge_gamma=0.5, merge_sigma=2.5, merge_special_require_full_wrap=False))
    regions_strict = asyncio.run(dispatch(boxes, 200, 200, cfg_strict))
    assert len(regions_strict) == 2

    cfg_default = Config(ocr=OcrConfig(merge_special_require_full_wrap=False))
    regions_default = asyncio.run(dispatch(boxes, 200, 200, cfg_default))
    assert len(regions_default) == 1


def test_dispatch_honors_zero_merge_gamma():
    # Distance 25 satisfies (1 + 0.5) * 20 = 30, but fails (1 + 0.0) * 20 = 20.
    boxes = [
        _vertical_box(0, 0, 20, 120, "一"),
        _vertical_box(25, 0, 45, 120, "二"),
    ]

    cfg_zero = Config(ocr=OcrConfig(merge_gamma=0.0, merge_sigma=2.5, merge_special_require_full_wrap=False))
    regions_zero = asyncio.run(dispatch(boxes, 200, 200, cfg_zero))
    assert len(regions_zero) == 2

    cfg_half = Config(ocr=OcrConfig(merge_gamma=0.5, merge_sigma=2.5, merge_special_require_full_wrap=False))
    regions_half = asyncio.run(dispatch(boxes, 200, 200, cfg_half))
    assert len(regions_half) == 1


def test_dispatch_honors_merge_sigma_in_multi_line_split():
    # 7 vertical lines (fs=20) with MST edge distances [36, 22, 22, 22, 22, 22]:
    # mean=24.333, std=5.217 (< std_threshold=11.0), z-score=sqrt(5)=2.236.
    # Since 36 > (1 + 0.5) * 20 = 30, sigma alone decides whether the 7th line splits:
    # sigma=2.0 -> 34.77 < 36 (split), sigma=2.5 -> 37.38 >= 36 (merge).
    xs = [0, 22, 44, 66, 88, 110, 146]
    boxes = [_vertical_box(x, 0, x + 20, 120, f"行{i}") for i, x in enumerate(xs)]

    cfg_strict_sigma = Config(ocr=OcrConfig(merge_gamma=0.5, merge_sigma=2.0, merge_special_require_full_wrap=False))
    regions_split = asyncio.run(dispatch(boxes, 300, 200, cfg_strict_sigma))
    assert len(regions_split) == 2

    cfg_relaxed_sigma = Config(ocr=OcrConfig(merge_gamma=0.5, merge_sigma=2.5, merge_special_require_full_wrap=False))
    regions_merged = asyncio.run(dispatch(boxes, 300, 200, cfg_relaxed_sigma))
    assert len(regions_merged) == 1


def test_merge_bboxes_text_region_reads_config_and_allows_explicit_override():
    boxes = [
        _vertical_box(0, 0, 20, 120, "左"),
        _vertical_box(33, 0, 53, 120, "右"),
    ]
    cfg_default = Config(ocr=OcrConfig())

    via_config = list(merge_bboxes_text_region(boxes, 200, 200, config=cfg_default))
    assert len(via_config) == 1

    via_override = list(merge_bboxes_text_region(boxes, 200, 200, config=cfg_default, gamma=0.5))
    assert len(via_override) == 2
