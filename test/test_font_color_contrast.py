from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from manga_translator.config import Config, RenderConfig  # noqa: E402
from manga_translator.textline_merge import _build_text_block_from_txtlns  # noqa: E402
from manga_translator.utils.generic import (  # noqa: E402
    boost_font_contrast,
    ensure_stroke_contrast,
    purify_color,
    snap_gray,
)
from manga_translator.utils.textblock import TextBlock  # noqa: E402


LINES = [[[0, 0], [100, 0], [100, 50], [0, 50]]]


def _textblock(**kwargs):
    defaults = dict(
        lines=LINES,
        texts=["原文"],
        translation="译文",
        font_size=30,
        adjust_bg_color=False,
        default_stroke_width=0.1,
    )
    defaults.update(kwargs)
    return TextBlock(**defaults)


def _reload_region(saved: dict):
    """模拟 load_text 的 JSON 解析路径（font_color/fg_colors 映射到构造参数）。"""
    data = dict(saved)
    data["lines"] = np.asarray(data["lines"], dtype=np.float64).reshape(1, 4, 2)
    # load_text 模式加载时会禁用自动描边调整。
    data["adjust_bg_color"] = False
    if isinstance(data.get("font_color"), str):
        if "fg_colors_manual" not in data and "_fg_colors_manual" not in data:
            data["fg_colors_manual"] = data.get("fg_colors_raw") is None
        hex_color = data.pop("font_color")
        data["fg_color"] = tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    if "fg_colors" in data:
        data["fg_color"] = tuple(data.pop("fg_colors"))
    if "bg_colors" in data:
        data["bg_color"] = tuple(data.pop("bg_colors"))
    if "stroke_width" in data:
        data["default_stroke_width"] = data.pop("stroke_width")
    return TextBlock(**data)


def test_snap_gray_extremes() -> None:
    assert snap_gray((154, 154, 154)) == (255, 255, 255)
    assert snap_gray((90, 90, 90)) == (0, 0, 0)
    assert snap_gray("#9A9A9A") == "#ffffff"
    assert snap_gray((73, 152, 231)) == (73, 152, 231)


def test_purify_color_restores_saturated_hues() -> None:
    assert purify_color((131, 154, 165)) == (79, 160, 198)
    # 浅色无法在保持亮度下达到目标饱和度，选择可达的最高饱和度而不是压暗。
    assert purify_color((252, 156, 204)) == (255, 154, 205)
    assert purify_color((72, 53, 61)) == (96, 39, 63)
    assert purify_color((220, 178, 248)) == (223, 175, 255)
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


def test_manual_colors_skip_gray_snap_flip_and_purify() -> None:
    region = _textblock(
        font_color="#808080",
        bg_color=(128, 128, 128),
        fg_colors_manual=True,
        bg_colors_manual=True,
        adjust_bg_color=True,
    )
    assert region.get_font_colors(purify=False, use_raw=True) == (
        (128, 128, 128),
        (128, 128, 128),
    )
    assert region.get_font_colors() == ((128, 128, 128), (128, 128, 128))
    assert region.get_font_colors(bgr=True) == ((128, 128, 128), (128, 128, 128))


def test_manual_color_flags_and_font_color_survive_json_roundtrip() -> None:
    region = _textblock(
        font_color="#839AA5",
        bg_color=(131, 154, 165),
        fg_colors_manual=True,
        bg_colors_manual=True,
    )
    saved = region.to_dict()
    assert saved["fg_colors_manual"] is True
    assert saved["bg_colors_manual"] is True
    assert saved["font_color"] == "#839AA5"
    assert saved["fg_colors"] == (131, 154, 165)
    assert saved["bg_colors"] == (131, 154, 165)

    reloaded = _reload_region(saved)
    assert reloaded.get_font_colors() == ((131, 154, 165), (131, 154, 165))


def test_auto_color_flags_and_raw_values_survive_json_roundtrip() -> None:
    region = _textblock(
        fg_color=(131, 154, 165),
        bg_color=(0, 0, 0),
        fg_colors_raw=(131, 154, 165),
        bg_colors_raw=(154, 154, 154),
    )
    saved = region.to_dict()
    assert saved["fg_colors_manual"] is False
    assert saved["bg_colors_manual"] is False
    assert saved["fg_colors"] == (79, 160, 198)
    assert saved["bg_colors"] == (0, 0, 0)
    assert saved["fg_colors_raw"] == [131, 154, 165]
    assert saved["bg_colors_raw"] == [255, 255, 255]
    assert "font_color" not in saved

    reloaded = _reload_region(saved)
    assert reloaded.get_font_colors(purify=False, use_raw=True) == (
        (131, 154, 165),
        (255, 255, 255),
    )
    assert reloaded.get_font_colors(purify=False) == (
        (79, 160, 198),
        (0, 0, 0),
    )


def test_synthesized_font_color_with_raw_stays_auto_in_loader() -> None:
    saved = {
        "lines": LINES,
        "texts": ["原文"],
        "translation": "译文",
        "font_color": "#839aa5",
        "fg_colors": [131, 154, 165],
        "bg_colors": [0, 0, 0],
        "fg_colors_raw": [131, 154, 165],
        "stroke_width": 0.1,
    }
    reloaded = _reload_region(saved)
    assert reloaded._fg_colors_manual is False
    assert reloaded.get_font_colors(purify=False, use_raw=True)[0] == (131, 154, 165)


def test_global_font_color_marks_textline_merge_colors_manual() -> None:
    txtln = SimpleNamespace(
        pts=np.array([[0, 0], [20, 0], [20, 40], [0, 40]], dtype=np.float64),
        area=800.0,
        prob=0.9,
        font_size=24,
        angle=np.pi / 2,
        text="原文",
    )
    config = Config(render=RenderConfig(font_color="112233:445566"))
    block = _build_text_block_from_txtlns([txtln], (17, 34, 51), (68, 85, 102), config)
    assert block is not None
    assert block._fg_colors_manual is True
    assert block._bg_colors_manual is True
    assert block.get_font_colors() == ((17, 34, 51), (68, 85, 102))

    auto_block = _build_text_block_from_txtlns(
        [txtln], (131, 154, 165), (0, 0, 0), Config(render=RenderConfig())
    )
    assert auto_block is not None
    assert auto_block._fg_colors_manual is False
    assert auto_block._bg_colors_manual is False


def main() -> int:
    test_snap_gray_extremes()
    test_purify_color_restores_saturated_hues()
    test_ensure_stroke_contrast_flips_matching_extremes()
    test_boost_font_contrast_restores_white_fill_and_colored_stroke()
    test_contrast_boost_defaults_off()
    test_manual_colors_skip_gray_snap_flip_and_purify()
    test_manual_color_flags_and_font_color_survive_json_roundtrip()
    test_auto_color_flags_and_raw_values_survive_json_roundtrip()
    test_synthesized_font_color_with_raw_stays_auto_in_loader()
    test_global_font_color_marks_textline_merge_colors_manual()
    print("font color contrast: 10 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
