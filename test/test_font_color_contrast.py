from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from manga_translator.config import Config  # noqa: E402
from manga_translator.utils.generic import (  # noqa: E402
    boost_font_contrast,
    ensure_stroke_contrast,
    purify_color,
    snap_gray,
)


def test_snap_gray_extremes() -> None:
    assert snap_gray((154, 154, 154)) == (255, 255, 255)
    assert snap_gray((90, 90, 90)) == (0, 0, 0)
    assert snap_gray("#9A9A9A") == "#ffffff"
    assert snap_gray((73, 152, 231)) == (73, 152, 231)


def test_purify_color_restores_saturated_hues() -> None:
    assert purify_color((131, 154, 165)) == (79, 160, 198)
    assert purify_color((252, 156, 204)) == (255, 102, 178)
    assert purify_color((72, 53, 61)) == (96, 39, 63)
    assert purify_color((220, 178, 248)) == (194, 102, 255)
    assert purify_color((73, 152, 231)) == (73, 152, 231)
    assert purify_color((128, 128, 128)) == (128, 128, 128)


def test_ensure_stroke_contrast_flips_matching_extremes() -> None:
    assert ensure_stroke_contrast((255, 255, 255), (255, 255, 255)) == (0, 0, 0)
    assert ensure_stroke_contrast((0, 0, 0), (0, 0, 0)) == (255, 255, 255)
    assert ensure_stroke_contrast((192, 120, 255), (192, 120, 255)) == (192, 120, 255)


def test_boost_font_contrast_restores_white_fill_and_colored_stroke() -> None:
    assert boost_font_contrast((255, 255, 255), (192, 120, 255)) == (
        (255, 255, 255),
        (154, 85, 216),
    )


def test_contrast_boost_defaults_off() -> None:
    assert Config().render.contrast_boost is False


def main() -> int:
    test_snap_gray_extremes()
    test_purify_color_restores_saturated_hues()
    test_ensure_stroke_contrast_flips_matching_extremes()
    test_boost_font_contrast_restores_white_fill_and_colored_stroke()
    test_contrast_boost_defaults_off()
    print("font color contrast: 5 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
