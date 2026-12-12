import _bootstrap  # noqa: I001
import json

import cv2
import numpy as np

from manga_translator import rendering
from manga_translator.config import Config
from manga_translator.manga_translator import MangaTranslator
from manga_translator.rendering import rich_text
from manga_translator.utils import TextBlock

from core.config_models import RenderSettings
from services.i18n_service import I18nManager
from services.render_parameter_service import RenderParameters

ROOT = _bootstrap.ROOT
LOCALE_DIR = ROOT / "desktop_qt_ui" / "locales"
LOCALES = ("zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR", "es_ES")
SETTING_KEY = "page_font_consistency"
LABEL_KEY = f"label_{SETTING_KEY}"
DESCRIPTION_KEY = f"desc_render_{SETTING_KEY}"


def _make_block(x0: int, y0: int, x1: int, y1: int, text: str, fs: int = 44, direction: str = "v") -> TextBlock:
    block = TextBlock(
        lines=[[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]],
        texts=["原文"],
        font_size=fs,
        translation=text,
        direction=direction,
        target_lang="CHS",
    )
    block._direction = direction
    return block


def test_page_font_consistency_defaults_off_and_is_visible_once():
    assert Config().render.page_font_consistency is False
    assert RenderSettings().page_font_consistency is False
    assert RenderParameters().page_font_consistency is False

    release_config = json.loads(
        (ROOT / "config" / "config-example.json").read_text(encoding="utf-8")
    )
    assert release_config["render"][SETTING_KEY] is False

    layout = json.loads(
        (
            ROOT / "desktop_qt_ui" / "ui" / "main_page" / "settings_tab_layout.json"
        ).read_text(encoding="utf-8")
    )
    dotted_key = f"render.{SETTING_KEY}"
    assert sum(tab["items"].count(dotted_key) for tab in layout["tabs"]) == 1


def test_page_font_consistency_translations_do_not_fall_back_to_chinese():
    catalogs = {
        locale: json.loads((LOCALE_DIR / f"{locale}.json").read_text(encoding="utf-8"))
        for locale in LOCALES
    }

    for locale, catalog in catalogs.items():
        manager = I18nManager(
            locale_dir=str(LOCALE_DIR),
            fallback_locale="zh_CN",
            config_language=locale,
        )
        for key in (LABEL_KEY, DESCRIPTION_KEY):
            assert catalog[key].strip(), (locale, key)
            assert manager.translate(key) == catalog[key], (locale, key)

    chinese_label = catalogs["zh_CN"][LABEL_KEY]
    chinese_description = catalogs["zh_CN"][DESCRIPTION_KEY]
    for locale in ("en_US", "ja_JP", "ko_KR", "es_ES"):
        assert catalogs[locale][LABEL_KEY] != chinese_label, locale
        assert catalogs[locale][DESCRIPTION_KEY] != chinese_description, locale


def test_page_font_consistency_primes_bubble_cache_outside_balloon_fill():
    translator = MangaTranslator(params={})
    config = Config()
    config.render.layout_mode = "strict"
    config.render.center_text_in_bubble = False
    config.render.page_font_consistency = False
    assert translator._should_prime_bubble_cache(config) is False

    config.render.page_font_consistency = True
    assert translator._should_prime_bubble_cache(config) is True


def test_page_font_consistency_prevents_short_text_bloat_and_aligns_conjoined_bubbles():
    image = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)

    # Top-left standalone oval bubble with a short translation
    cv2.ellipse(mask, (260, 320), (160, 240), 0, 0, 360, 255, -1)
    # Right-side conjoined pair separated by a thin carved seam (mimicking koharu_layout_highres)
    cv2.ellipse(mask, (860, 300), (150, 210), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (860, 690), (145, 190), 0, 0, 360, 255, -1)
    mask[495:499, 700:1020] = 0

    r_short = _make_block(210, 200, 310, 440, "没事吧？", fs=44)
    r_top = _make_block(780, 170, 940, 430, "看吧…[BR]这头雌性[BR]什么都愿意做", fs=44)
    r_bot = _make_block(780, 560, 940, 820, "就心怀感激地[BR]告别过去吧…", fs=44)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_short, r_top, r_bot],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_short.font_size <= 54
    assert r_top.font_size == r_bot.font_size
    assert abs(r_short.font_size - r_top.font_size) <= 10


def test_page_font_consistency_preserves_oversized_title_and_tiny_remark():
    image = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)

    cv2.ellipse(mask, (260, 300), (150, 220), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (620, 300), (150, 220), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (980, 300), (170, 250), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (260, 820), (140, 200), 0, 0, 360, 255, -1)

    r_norm1 = _make_block(180, 160, 340, 440, "正常对白[BR]第一段文字", fs=42)
    r_norm2 = _make_block(540, 160, 700, 440, "正常对白[BR]第二段文字", fs=42)
    r_title = _make_block(900, 140, 1060, 460, "大标题！", fs=86)
    r_tiny = _make_block(220, 760, 300, 880, "扑通♡", fs=24)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_norm1, r_norm2, r_title, r_tiny],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_title.font_size > r_norm1.font_size + 15
    assert r_tiny.font_size <= 26


def test_page_font_consistency_respects_strict_notched_bubble_and_debug_img():
    image = np.full((1200, 1000, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1000), dtype=np.uint8)

    cv2.ellipse(mask, (260, 300), (140, 220), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (720, 300), (140, 220), 0, 0, 360, 255, -1)
    # Notched bottom bubble: cut off below y=880
    cv2.ellipse(mask, (260, 820), (140, 200), 0, 0, 360, 255, -1)
    mask[880:, 100:420] = 0

    r1 = _make_block(210, 180, 310, 420, "没事吧？", fs=44)
    r2 = _make_block(640, 160, 800, 440, "不行！[BR]不能想那种事…！", fs=44)
    r3 = _make_block(180, 680, 340, 860, "是雌性…[BR]面前有个雌性…", fs=44)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points_list, debug_img = rendering.resize_regions_to_font_size(
        image,
        [r1, r2, r3],
        config,
        original_img=image.copy(),
        return_debug_img=True,
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert debug_img is not None and debug_img.shape == image.shape
    r3_ymax = float(np.asarray(points_list[2]).reshape(-1, 2)[:, 1].max())
    assert r3_ymax <= 882.0


def test_page_font_consistency_respects_skip_scaling_fixed_size_and_rich_text():
    image = np.full((1000, 800, 3), 255, dtype=np.uint8)
    mask = np.zeros((1000, 800), dtype=np.uint8)
    cv2.ellipse(mask, (400, 400), (160, 240), 0, 0, 360, 255, -1)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.page_font_consistency = True

    # Editor export (skip_font_scaling=True) must keep authored font size
    r_edit = _make_block(340, 240, 460, 560, "手动字号", fs=66)
    rendering.resize_regions_to_font_size(
        image,
        [r_edit],
        config,
        original_img=image.copy(),
        skip_font_scaling=True,
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert r_edit.font_size == 66

    # Explicit fixed render.font_size overrides page consistency
    cfg_fixed = Config()
    cfg_fixed.render.page_font_consistency = True
    cfg_fixed.render.font_size = 33
    r_fixed = _make_block(340, 240, 460, 560, "固定字号测试", fs=44)
    rendering.resize_regions_to_font_size(
        image,
        [r_fixed],
        cfg_fixed,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert r_fixed.font_size == 33

    # Styled RichTextDocument should lay out cleanly without error
    r_rich = _make_block(340, 240, 460, 560, "第一行富文本[BR]第二行测试", fs=44)
    doc = rich_text.legacy_line_breaks_to_document("第一行富文本[BR]第二行测试")
    doc.paragraphs[0].spans[0].style.bold = True
    r_rich.rich_text = doc.to_dict()
    points = rendering.resize_regions_to_font_size(
        image,
        [r_rich],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert len(points) == 1 and points[0] is not None and r_rich.font_size > 0
