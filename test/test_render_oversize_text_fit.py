from pathlib import Path
import math
import sys

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from manga_translator.config import Config  # noqa: E402
from manga_translator.rendering import render  # noqa: E402
from manga_translator.utils.textblock import TextBlock  # noqa: E402

LONG_TEXT = (
    "This is a very long horizontal dialogue line that must be scaled "
    "to fit inside the image"
)
REF_W, REF_H = 4096, 1024


def _make_region(text: str, font_size: int = 80) -> TextBlock:
    region = TextBlock(
        lines=[[[100, 100], [200, 100], [200, 150], [100, 150]]],
        texts=["source"],
        language="ja",
        font_size=font_size,
        angle=0,
        direction="auto",
        alignment="center",
        target_lang="CHS",
        source_lang="ja",
    )
    region.translation = text
    region.font_family = ""
    region.default_stroke_width = 0.07
    region.adjust_bg_color = True
    region.perspective_quad = None
    return region


def _assert_inside_image(img: np.ndarray, region: TextBlock) -> None:
    pts = np.asarray(region.dst_points).reshape(-1, 2)
    assert pts[:, 0].min() >= -1
    assert pts[:, 1].min() >= -1
    assert pts[:, 0].max() <= img.shape[1] + 1
    assert pts[:, 1].max() <= img.shape[0] + 1
    # 至少渲染出可见文字（纯白背景上存在非白像素）
    assert np.any(img != 255)


def _render_reference_layer(text: str, font_size: int, dst_w: float, dst_h: float):
    """在大画布渲染未缩放文字层，返回裁切自四角的像素参考图与层尺寸。"""
    ref_img = np.full((REF_H, REF_W, 3), 255, dtype=np.uint8)
    ref_region = _make_region(text, font_size)
    cx, cy = REF_W / 2.0, REF_H / 2.0
    hw, hh = dst_w / 2.0, dst_h / 2.0
    dst = np.array(
        [[[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]],
        dtype=np.float32,
    )
    render(ref_img, ref_region, dst, False, 0, False, Config())
    assert ref_region.font_size == font_size, "reference layer must not be scaled"
    pts = np.asarray(ref_region.dst_points).reshape(4, 2)
    w = int(round(float(np.linalg.norm(pts[1] - pts[0]))))
    h = int(round(float(np.linalg.norm(pts[3] - pts[0]))))
    anchor = pts.mean(axis=0)
    x1 = int(round(float(anchor[0]) - w / 2.0))
    y1 = int(round(float(anchor[1]) - h / 2.0))
    return ref_img[y1 : y1 + h, x1 : x1 + w], w, h


def test_render_scales_oversize_text_into_image() -> None:
    config = Config()
    img = np.full((400, 600, 3), 255, dtype=np.uint8)
    region = _make_region(LONG_TEXT, 80)
    dst = np.array(
        [[[150, 150], [450, 150], [450, 250], [150, 250]]], dtype=np.float32
    )

    render(img, region, dst, False, 0, False, config)

    assert region.font_size < 80
    _assert_inside_image(img, region)

    ref_layer, layer_w, layer_h = _render_reference_layer(LONG_TEXT, 80, 300, 100)
    assert layer_w > img.shape[1] or layer_h > img.shape[0]
    scale = min(img.shape[1] / float(layer_w), img.shape[0] / float(layer_h))
    scaled_w = max(1, int(math.floor(layer_w * scale)))
    scaled_h = max(1, int(math.floor(layer_h * scale)))
    expected = cv2.resize(
        ref_layer, (scaled_w, scaled_h), interpolation=cv2.INTER_AREA
    )

    anchor_x, anchor_y = 300.0, 200.0
    x1 = min(max(int(round(anchor_x - scaled_w / 2.0)), 0), img.shape[1] - scaled_w)
    y1 = min(max(int(round(anchor_y - scaled_h / 2.0)), 0), img.shape[0] - scaled_h)
    actual = img[y1 : y1 + scaled_h, x1 : x1 + scaled_w]
    assert actual.shape == expected.shape
    max_diff = int(np.abs(actual.astype(np.int16) - expected.astype(np.int16)).max())
    assert max_diff <= 2, f"scaled text differs from reference layer: max diff {max_diff}"


def test_render_shifts_oversize_edge_text_inside() -> None:
    config = Config()
    img = np.full((400, 600, 3), 255, dtype=np.uint8)
    region = _make_region(LONG_TEXT, 80)
    dst = np.array(
        [[[-100, -40], [300, -40], [300, 60], [-100, 60]]], dtype=np.float32
    )

    render(img, region, dst, False, 0, False, config)

    _assert_inside_image(img, region)


def test_render_shifts_fitting_text_without_resizing() -> None:
    config = Config()
    img = np.full((400, 600, 3), 255, dtype=np.uint8)
    region = _make_region("OK", 30)
    original_center_x = -40.0
    dst = np.array(
        [
            [
                [original_center_x - 60, 100],
                [original_center_x + 60, 100],
                [original_center_x + 60, 160],
                [original_center_x - 60, 160],
            ]
        ],
        dtype=np.float32,
    )

    render(img, region, dst, False, 0, False, config)

    assert region.font_size == 30
    _assert_inside_image(img, region)
    pts = np.asarray(region.dst_points).reshape(4, 2)
    layer_w = float(np.linalg.norm(pts[1] - pts[0]))
    layer_h = float(np.linalg.norm(pts[3] - pts[0]))
    assert layer_w <= img.shape[1] and layer_h <= img.shape[0]
    # 原本中心在 -40，文字层放得下但左边越界，必须只平移不缩放
    assert original_center_x - layer_w / 2.0 < 0
    assert abs(float(pts[:, 0].min())) <= 1.0


def test_render_scales_rich_text_absolute_metrics() -> None:
    config = Config()
    img = np.full((400, 600, 3), 255, dtype=np.uint8)
    region = _make_region(LONG_TEXT, 80)
    rich = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {
                        "type": "text",
                        "text": LONG_TEXT,
                        "style": {
                            "fontSize": 80,
                            "blurMotion": True,
                            "blurMotionDistance": 24,
                            "stroke": {"color": "#000000", "width": 0.1},
                        },
                    }
                ],
            }
        ],
    }
    region.translation_rich = rich
    dst = np.array(
        [[[150, 150], [450, 150], [450, 250], [150, 250]]], dtype=np.float32
    )

    render(img, region, dst, False, 0, False, config)

    assert region.font_size < 80
    inlines = region.translation_rich["blocks"][0]["inlines"]
    style = inlines[0]["style"]
    assert 1.0 <= style["fontSize"] < 80
    assert 0 < style["blurMotionDistance"] < 24
    ratio_fs = style["fontSize"] / 80.0
    ratio_dist = style["blurMotionDistance"] / 24.0
    assert abs(ratio_fs - ratio_dist) < 0.01
    # 相对宽度不缩放
    assert style["stroke"]["width"] == 0.1


def main() -> int:
    test_render_scales_oversize_text_into_image()
    test_render_shifts_oversize_edge_text_inside()
    test_render_shifts_fitting_text_without_resizing()
    test_render_scales_rich_text_absolute_metrics()
    print("oversize text fit: 4 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
