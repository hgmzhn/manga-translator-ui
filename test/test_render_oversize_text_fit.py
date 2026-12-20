from pathlib import Path
import sys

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

    ys, xs = np.where(np.any(img != 255, axis=2))
    assert len(xs) > 0
    assert xs.min() >= 0
    assert ys.min() >= 0
    assert xs.max() < img.shape[1]
    assert ys.max() < img.shape[0]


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
    dst = np.array(
        [[[-20, 100], [180, 100], [180, 160], [-20, 160]]], dtype=np.float32
    )

    render(img, region, dst, False, 0, False, config)

    assert region.font_size == 30
    _assert_inside_image(img, region)


def main() -> int:
    test_render_scales_oversize_text_into_image()
    test_render_shifts_oversize_edge_text_inside()
    test_render_shifts_fitting_text_without_resizing()
    print("oversize text fit: 3 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
