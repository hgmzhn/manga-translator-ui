import _bootstrap  # noqa: I001
import json

import cv2
import numpy as np

from manga_translator import rendering
from manga_translator.config import Config
from manga_translator.manga_translator import MangaTranslator
from manga_translator.rendering import rich_text, text_render
from manga_translator.rendering.page_font_layout import BubbleMaskCrop, extract_bubble_mask_crop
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
    cv2.ellipse(mask, (680, 820), (140, 200), 0, 0, 360, 255, -1)

    r_norm1 = _make_block(180, 160, 340, 440, "正常对白[BR]第一段文字", fs=42)
    r_norm2 = _make_block(540, 160, 700, 440, "正常对白[BR]第二段文字", fs=42)
    r_title = _make_block(900, 140, 1060, 460, "大标题！", fs=86)
    r_tiny_sfx = _make_block(220, 760, 300, 880, "扑通♡", fs=24)
    r_tiny_sfx.det_label = "onomatopoeia"
    # Regular dialogue bubble whose detector ink-breadth estimate is noisy/low (e.g. kana/ellipsis)
    r_noisy_dlg = _make_block(630, 740, 730, 900, "哦吼", fs=22)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_norm1, r_norm2, r_title, r_tiny_sfx, r_noisy_dlg],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_title.font_size > r_norm1.font_size + 15
    assert r_tiny_sfx.font_size <= 26
    assert r_noisy_dlg.font_size >= r_norm1.font_size - 4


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

    # Styled RichTextDocument should flow through translation_rich and lay out cleanly
    r_rich = _make_block(340, 240, 460, 560, "第一行富文本[BR]第二行测试", fs=44)
    doc = rich_text.legacy_line_breaks_to_document("第一行富文本[BR]第二行测试")
    doc.paragraphs[0].inlines[0].style.bold = True
    r_rich.set_translation_rich(doc)
    render_val = rendering._region_render_value(r_rich)
    assert rich_text.is_rich_text_document(render_val)
    parsed_doc = rich_text.ensure_rich_text_document(render_val)
    assert parsed_doc.paragraphs[0].inlines[0].style.bold is True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_rich],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert len(points) == 1 and points[0] is not None and r_rich.font_size > 0

    # Vertical column line_boxes must include right-side annotation extent (emphasis/ruby)
    plain_doc = rich_text.legacy_line_breaks_to_document("着重号测试")
    emph_doc = rich_text.legacy_line_breaks_to_document("着重号测试")
    emph_doc.paragraphs[0].inlines[0].style.emphasis = True
    plain_metrics = text_render.measure_rich_text_line_boxes(40, plain_doc, False, 1.0)
    emph_metrics = text_render.measure_rich_text_line_boxes(40, emph_doc, False, 1.0)
    plain_box = plain_metrics["line_boxes"][0]
    emph_box = emph_metrics["line_boxes"][0]
    assert (emph_box[2] - emph_box[0]) > (plain_box[2] - plain_box[0])
    assert emph_box[2] >= plain_box[2]


def test_page_font_consistency_stores_detached_mask_crops_only_when_enabled(monkeypatch):
    big_mask = np.zeros((1600, 1600), dtype=np.uint8)
    cv2.ellipse(big_mask, (400, 500), (80, 120), 0, 0, 360, 255, -1)
    crop = extract_bubble_mask_crop(big_mask)
    assert isinstance(crop, BubbleMaskCrop)
    assert crop.mask.base is None
    assert crop.mask.nbytes < big_mask.nbytes // 20

    calls = []
    real_extract = rendering.extract_bubble_mask_crop

    def tracking_extract(mask_arr):
        calls.append(True)
        return real_extract(mask_arr)

    monkeypatch.setattr(rendering, "extract_bubble_mask_crop", tracking_extract)

    image = np.full((800, 800, 3), 255, dtype=np.uint8)
    mask = np.zeros((800, 800), dtype=np.uint8)
    cv2.ellipse(mask, (400, 400), (140, 200), 0, 0, 360, 255, -1)

    cfg_off = Config()
    cfg_off.render.layout_mode = "balloon_fill"
    cfg_off.render.page_font_consistency = False
    r_off = _make_block(340, 280, 460, 520, "关闭时不裁剪缓存", fs=40)
    rendering.resize_regions_to_font_size(
        image,
        [r_off],
        cfg_off,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert len(calls) == 0

    cfg_on = Config()
    cfg_on.render.layout_mode = "balloon_fill"
    cfg_on.render.page_font_consistency = True
    r_on = _make_block(340, 280, 460, 520, "开启时只存局部裁剪", fs=40)
    rendering.resize_regions_to_font_size(
        image,
        [r_on],
        cfg_on,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    assert len(calls) == 1


def test_page_font_consistency_shrinks_tiny_bubble_below_8px_to_fit():
    image = np.full((400, 400, 3), 255, dtype=np.uint8)
    mask = np.zeros((400, 400), dtype=np.uint8)
    mask[170:230, 175:225] = 255  # 50x60 tiny bubble

    # 10 vertical chars require ~80px at 8px (> 60px bubble height); must descend below 8px
    r_tiny = _make_block(180, 175, 220, 225, "一二三四五六七八九十", fs=20, direction="v")
    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_tiny],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    poly = np.asarray(points[0]).reshape(-1, 2)
    assert 1 <= r_tiny.font_size < 8
    assert poly[:, 1].min() >= 169.0 and poly[:, 1].max() <= 231.0


def test_page_font_consistency_clear_shrinks_below_half_to_stay_in_page():
    image = np.full((600, 600, 3), 255, dtype=np.uint8)
    mask = np.zeros((600, 600), dtype=np.uint8)
    cv2.ellipse(mask, (260, 260), (140, 180), 0, 0, 360, 255, -1)

    r_dlg = _make_block(200, 160, 320, 360, "主气泡[BR]正常对白", fs=40, direction="v")
    # Top anchor at y=520 leaves 80px to bottom edge y=600; fs=40 and fs=20 both overflow,
    # so clear() must keep searching below 50% (<20px) instead of retaining 40px.
    r_free_edge = _make_block(480, 520, 560, 780, "边缘自由文字", fs=40, direction="v")

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_dlg, r_free_edge],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    poly = np.asarray(points[1]).reshape(-1, 2)
    assert 1 <= r_free_edge.font_size < 20
    assert poly[:, 1].min() >= 0.0 and poly[:, 1].max() <= 600.0


def test_page_font_consistency_heals_conjoined_seam_without_over_shrinking():
    image = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)

    # Large conjoined bubble with a thin 4px synthetic seam grazing r_left's right edge
    cv2.ellipse(mask, (420, 600), (220, 320), 0, 0, 360, 255, -1)
    cv2.ellipse(mask, (760, 600), (220, 320), 0, 0, 360, 255, -1)
    seam_crop = np.where(mask[280:920, 560:564] > 0, np.uint8(255), np.uint8(0))
    mask[280:920, 560:564] = 0

    r_left = _make_block(455, 430, 575, 770, "左边对白[BR]顺滑排版", fs=44, direction="v")
    r_right = _make_block(700, 430, 820, 770, "右边对白[BR]正常对齐", fs=44, direction="v")

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_left, r_right],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
        bubble_seams=[(560, 280, seam_crop)],
    )

    assert r_left.font_size >= 40
    assert r_left.font_size == r_right.font_size


def test_page_font_consistency_does_not_fill_real_narrow_bubble_notch():
    image = np.full((1000, 1000, 3), 255, dtype=np.uint8)
    mask = np.zeros((1000, 1000), dtype=np.uint8)

    # Single bubble with a real 4px narrow dark intrusion (e.g. hair/border) near y=610
    cv2.ellipse(mask, (500, 500), (180, 260), 0, 0, 360, 255, -1)
    mask[608:612, 320:680] = 0

    r_top = _make_block(440, 350, 560, 580, "上段对白[BR]不能压线", fs=44, direction="v")
    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    # No bubble_seams passed: the 4px gap is a real boundary and must NOT be bridged by morphology
    points = rendering.resize_regions_to_font_size(
        image,
        [r_top],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )
    poly = np.asarray(points[0]).reshape(-1, 2)
    assert poly[:, 1].max() <= 609.0


def test_page_font_consistency_caches_distance_field_for_shared_unseamed_bubble(monkeypatch):
    from manga_translator.rendering import page_font_layout

    image = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)
    # Bubble 1: one large bubble containing three text blocks (no bubble_seams)
    cv2.ellipse(mask, (420, 600), (260, 420), 0, 0, 360, 255, -1)
    # Bubble 2: separate single-block bubble
    cv2.ellipse(mask, (940, 600), (160, 240), 0, 0, 360, 255, -1)

    r1 = _make_block(250, 420, 340, 760, "第一段[BR]共享气泡", fs=42, direction="v")
    r2 = _make_block(380, 420, 470, 760, "第二段[BR]同一气泡", fs=42, direction="v")
    r3 = _make_block(510, 420, 600, 760, "第三段[BR]复用距离场", fs=42, direction="v")
    r4 = _make_block(880, 460, 1000, 740, "独立气泡[BR]单独计算", fs=42, direction="v")

    orig_build = page_font_layout._build_bubble_distance_field
    build_calls = []

    def _spy_build(crop):
        res = orig_build(crop)
        build_calls.append((crop.x0, crop.y0, crop.mask.shape, res))
        return res

    monkeypatch.setattr(page_font_layout, "_build_bubble_distance_field", _spy_build)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r1, r2, r3, r4],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    # 3 blocks in bubble 1 + 1 block in bubble 2 => only 2 distance transforms total
    assert len(build_calls) == 2


def test_crop_distance_field_cache_distinguishes_different_masks_with_same_bbox():
    from manga_translator.rendering import page_font_layout

    cache = {}
    m1 = np.full((60, 60), 255, dtype=np.uint8)
    m2 = np.full((60, 60), 1, dtype=np.uint8)  # same binary mask, different non-zero value
    m3 = np.full((60, 60), 255, dtype=np.uint8)
    m3[25:35, :] = 0  # same bbox (x0, y0, 60, 60), different interior boundary

    c1 = page_font_layout.BubbleMaskCrop(x0=10, y0=20, mask=m1)
    c2 = page_font_layout.BubbleMaskCrop(x0=10, y0=20, mask=m2)
    c3 = page_font_layout.BubbleMaskCrop(x0=10, y0=20, mask=m3)

    f1 = page_font_layout._get_or_build_crop_distance_field(c1, cache)
    f2 = page_font_layout._get_or_build_crop_distance_field(c2, cache)
    f3 = page_font_layout._get_or_build_crop_distance_field(c3, cache)

    assert f1 is not None
    assert f2 is f1
    assert f3 is not None and f3 is not f1
    assert float(f3.dist[30, 30]) == 0.0
    assert float(f1.dist[30, 30]) > 0.0


def test_textline_merge_preserves_det_label_for_page_font_consistency_sfx():
    import asyncio
    from manga_translator import textline_merge
    from manga_translator.utils import Quadrilateral

    def _make_quad(x1, y1, x2, y2, text, label, is_block_box=False):
        pts = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
        q = Quadrilateral(pts, text, 0.95)
        q.det_label = label
        if is_block_box:
            q.is_block_box = True
            q.detected_direction = "v"
        return q

    image = np.full((1200, 1200, 3), 255, dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)
    # Bubble 1: normal dialogue
    cv2.ellipse(mask, (260, 420), (160, 260), 0, 0, 360, 255, -1)
    # Bubble 2: normal dialogue
    cv2.ellipse(mask, (640, 420), (160, 260), 0, 0, 360, 255, -1)
    # Bubble 3: roomy bubble containing a tiny SFX block (block-box path)
    cv2.ellipse(mask, (980, 420), (150, 240), 0, 0, 360, 255, -1)
    # Bubble 4: roomy bubble containing a tiny SFX line (regular merge path)
    cv2.ellipse(mask, (600, 920), (160, 220), 0, 0, 360, 255, -1)

    q_dlg1 = _make_quad(238, 300, 282, 540, "正常对白甲", "text", is_block_box=True)
    q_dlg2 = _make_quad(618, 300, 662, 540, "正常对白乙", "text", is_block_box=True)
    q_sfx_block = _make_quad(972, 390, 988, 450, "ドキ", "onomatopoeia", is_block_box=True)
    q_sfx_merge = _make_quad(592, 890, 608, 950, "パチ", "onomatopoeia", is_block_box=False)

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    regions = asyncio.run(
        textline_merge.dispatch(
            [q_dlg1, q_dlg2, q_sfx_block, q_sfx_merge],
            width=1200,
            height=1200,
            config=config,
        )
    )
    assert len(regions) == 4
    by_text = {r.text: r for r in regions}
    assert by_text["正常对白甲"].det_label == "text"
    assert by_text["ドキ"].det_label == "onomatopoeia"
    assert by_text["パチ"].det_label == "onomatopoeia"

    # JSON / TextBlock(**to_dict()) round-trip preserves det_label
    sfx_roundtrip = TextBlock(**by_text["ドキ"].to_dict())
    assert sfx_roundtrip.det_label == "onomatopoeia"

    # Mixed onomatopoeia + text merge must NOT misclassify as onomatopoeia
    mixed_block = textline_merge._build_text_block_from_txtlns(
        [
            _make_quad(100, 100, 140, 220, "正文", "text"),
            _make_quad(150, 100, 170, 160, "效果音", "onomatopoeia"),
        ],
        (0, 0, 0),
        (255, 255, 255),
        config,
    )
    assert mixed_block is not None and mixed_block.det_label == "text"

    # Production conversion chain into resize_regions_to_font_size:
    # do NOT manually assign region.det_label here; verify is_sfx protection activates naturally.
    by_text["正常对白甲"].translation = "普通对白一"
    by_text["正常对白乙"].translation = "普通对白二"
    by_text["ドキ"].translation = "扑通♡"
    by_text["パチ"].translation = "啪嗒"
    for r in regions:
        r.target_lang = "CHS"
        r._direction = "v"

    rendering.resize_regions_to_font_size(
        image,
        regions,
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert by_text["正常对白甲"].font_size >= 38
    assert by_text["正常对白乙"].font_size >= 38
    assert by_text["ドキ"].font_size <= 20
    assert by_text["パチ"].font_size <= 20


def test_page_font_consistency_ignores_tiny_noise_fragment_and_edge_free_text_collapse():
    image = np.full((1133, 800, 3), 255, dtype=np.uint8)
    mask = np.zeros((1133, 800), dtype=np.uint8)
    cv2.ellipse(mask, (580, 496), (42, 45), 0, 0, 360, 255, -1)

    # Tiny 8x10 residual fragment inside the sole detected bubble must not hijack page_size,
    # and the top-edge tilted free text block must not be crushed down to ~5px by clear().
    r_noise = _make_block(575, 482, 583, 492, "咦︙", fs=8, direction="v")
    r_edge = _make_block(1, 0, 71, 120, "哈啊", fs=60, direction="v")
    r_edge.angle = -5.0

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_noise, r_edge],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_edge.font_size >= 24
    poly = np.asarray(points[1]).reshape(-1, 2)
    assert poly[:, 0].min() >= -1.0 and poly[:, 1].min() >= -1.0


def test_page_font_consistency_clear_switches_anchor_instead_of_crushing_grazing_sfx():
    image = np.full((1133, 800, 3), 255, dtype=np.uint8)
    mask = np.zeros((1133, 800), dtype=np.uint8)
    cv2.ellipse(mask, (580, 502), (42, 45), 0, 0, 360, 255, -1)

    r_top_sfx = _make_block(694, 428, 800, 604, "哈啊！", fs=70, direction="v")
    r_top_sfx.det_label = "onomatopoeia"
    r_dlg = _make_block(562, 470, 598, 534, "咦……", fs=23, direction="v")
    r_lower_sfx = _make_block(580, 601, 800, 1133, "呜啊啊啊", fs=109, direction="v")
    r_lower_sfx.det_label = "onomatopoeia"

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_top_sfx, r_dlg, r_lower_sfx],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_lower_sfx.font_size >= 85
    assert r_top_sfx.font_size >= 40


def test_page_font_consistency_edge_touching_bubble_ignores_extra_page_margin():
    image = np.full((600, 600, 3), 255, dtype=np.uint8)
    mask = np.zeros((600, 600), dtype=np.uint8)
    # Bleed bubble touching the top-left corner (0, 0)
    mask[0:180, 0:140] = 255

    r_bleed = _make_block(2, 2, 136, 176, "你好[BR]世界", fs=42, direction="v")
    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    rendering.resize_regions_to_font_size(
        image,
        [r_bleed],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_bleed.font_size >= 36


def test_page_font_consistency_shifts_to_bubble_center_for_clipped_bubble_mask():
    image = np.full((900, 700, 3), 255, dtype=np.uint8)
    mask = np.zeros((900, 700), dtype=np.uint8)
    # Normal peer bubble so page_size stays near 25
    cv2.ellipse(mask, (480, 300), (75, 140), 0, 0, 360, 255, -1)
    # Speech bubble whose right side is clipped flat at x=212 across a panel gutter
    cv2.ellipse(mask, (176, 322), (71, 140), 0, 0, 360, 255, -1)
    mask[330:, 212:] = 0

    r_peer = _make_block(445, 200, 515, 400, "我会接纳[BR]诗织小姐的灵魂", fs=25, direction="v")
    r_clipped = _make_block(152, 212, 229, 432, "真的非常感谢你[BR]沙月", fs=25, direction="v")
    r_clipped.default_stroke_width = 0.07
    r_peer.default_stroke_width = 0.07

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True
    config.render.stroke_width = 0.07

    points = rendering.resize_regions_to_font_size(
        image,
        [r_peer, r_clipped],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    assert r_clipped.font_size >= 20
    assert not hasattr(r_clipped, "_page_font_center_override")
    poly = np.asarray(points[1]).reshape(-1, 2)
    assert float(poly[:, 0].mean()) < 185.0
    x0, y0 = int(np.floor(poly[:, 0].min())), int(np.floor(poly[:, 1].min()))
    x1, y1 = int(np.ceil(poly[:, 0].max())), int(np.ceil(poly[:, 1].max()))
    assert np.all(mask[y0:y1, x0:x1] > 0)


def test_page_font_consistency_does_not_snap_adjacent_box_into_neighbor_bubble():
    """Adjacent oval bubble + narrow rectangular white box fused in bubble_mask
    must NOT snap the narrow box onto the oval bubble's shared centroid."""
    image = np.full((900, 700, 3), 255, dtype=np.uint8)
    mask = np.zeros((900, 700), dtype=np.uint8)
    # Peer bubble so page_size stays ~30
    cv2.ellipse(mask, (560, 220), (75, 140), 0, 0, 360, 255, -1)
    # Left oval speech bubble fused at x=378..386 with an adjacent narrow white box on the right
    cv2.ellipse(mask, (305, 500), (76, 130), 0, 0, 360, 255, -1)
    cv2.rectangle(mask, (378, 410), (434, 590), 255, -1)

    r_peer = _make_block(525, 120, 595, 320, "其实还有[BR]一个人哦", fs=30, direction="v")
    r_left = _make_block(260, 415, 348, 585, "竟然没有[BR]发现吗？", fs=30, direction="v")
    r_right = _make_block(392, 430, 424, 570, "喂！快醒醒", fs=30, direction="v")

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_peer, r_left, r_right],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    poly_left = np.asarray(points[1]).reshape(-1, 2)
    poly_right = np.asarray(points[2]).reshape(-1, 2)
    # Right box must stay in its own right-hand rectangular box, never pulled onto r_left
    assert float(poly_right[:, 0].mean()) >= 382.0
    assert float(poly_left[:, 0].max()) < float(poly_right[:, 0].min()) + 2.0


def test_page_font_consistency_bubble_center_avoids_colliding_with_adjacent_free_text():
    """Even when a bubble has a single in-bubble region, shifting to bubble_local_center
    must be rejected if the shifted lines would collide with an adjacent free-text block."""
    image = np.full((900, 700, 3), 255, dtype=np.uint8)
    mask = np.zeros((900, 700), dtype=np.uint8)
    cv2.ellipse(mask, (480, 300), (75, 140), 0, 0, 360, 255, -1)
    # Clipped bubble whose centroid shifts left toward x~165
    cv2.ellipse(mask, (176, 322), (71, 140), 0, 0, 360, 255, -1)
    mask[330:, 212:] = 0

    r_peer = _make_block(445, 200, 515, 400, "我会接纳[BR]诗织小姐的灵魂", fs=25, direction="v")
    # Adjacent free-text block sitting across the left edge of the bubble (coverage < 0.65)
    r_free = _make_block(100, 260, 168, 380, "糟糕！", fs=25, direction="v")
    r_clipped = _make_block(170, 212, 224, 432, "真的非常感谢你[BR]沙月", fs=25, direction="v")

    config = Config()
    config.render.layout_mode = "balloon_fill"
    config.render.disable_auto_wrap = True
    config.render.page_font_consistency = True

    points = rendering.resize_regions_to_font_size(
        image,
        [r_peer, r_free, r_clipped],
        config,
        original_img=image.copy(),
        skip_text_replacements=True,
        bubble_mask=mask,
    )

    poly_free = np.asarray(points[1]).reshape(-1, 2)
    poly_clipped = np.asarray(points[2]).reshape(-1, 2)
    area, _ = cv2.intersectConvexConvex(poly_free.astype(np.float32), poly_clipped.astype(np.float32))
    assert float(area) <= 1.0
