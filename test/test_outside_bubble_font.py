import _bootstrap  # noqa: F401

import gc
import json
from types import SimpleNamespace

import numpy as np
import pytest

from manga_translator.config import Config, RenderConfig
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils import Context, TextBlock
from manga_translator.utils.bubble import calc_region_bubble_overlap_ratio

from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

from core.config_models import RenderSettings
from ui.main_page import dynamic_settings
from ui.qfluentwidgets_patches import install_qfluentwidgets_safety_patches
from ui.widgets.widget_cleanup import delete_widget
from utils.font_list import FontComboBox

ROOT = _bootstrap.ROOT
LOCALE_DIR = ROOT / "desktop_qt_ui" / "locales"
EXPECTED_LOCALES = ("en_US", "es_ES", "fr_FR", "ja_JP", "ko_KR", "zh_CN", "zh_TW")

_APP: QApplication | None = None


def _ensure_qapp() -> QApplication:
    global _APP
    app = QApplication.instance()
    if app is None:
        _APP = QApplication([])
        app = _APP
    install_qfluentwidgets_safety_patches()
    return app


def _flush_deferred_deletes(app: QApplication) -> None:
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    gc.collect()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _make_rect_lines(x1: int, y1: int, x2: int, y2: int) -> list[list[list[int]]]:
    return [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]]


def _make_region(x1: int, y1: int, x2: int, y2: int, font_family: str = "") -> TextBlock:
    return TextBlock(
        lines=_make_rect_lines(x1, y1, x2, y2),
        texts=["テスト"],
        translation="测试",
        font_family=font_family,
    )


def test_calc_region_bubble_overlap_ratio_cases():
    mask = np.zeros((200, 200), dtype=np.uint8)
    mask[20:100, 20:100] = 255

    inside = _make_region(30, 30, 90, 90)
    outside = _make_region(120, 120, 180, 180)
    # 20% overlap: x in [90, 140) -> width 50; overlap in [90, 100) -> 10/50 = 0.20
    grazing = _make_region(90, 40, 139, 80)
    # 50% overlap: x in [75, 125) -> overlap [75, 100)
    half_in = _make_region(75, 40, 124, 80)
    # Completely out of bounds
    out_of_bounds = SimpleNamespace(lines=np.array([[[-50, -50], [-10, -50], [-10, -10], [-50, -10]]]))
    # Fallback to xyxy when lines/min_rect absent
    xyxy_only = SimpleNamespace(lines=[], min_rect=None, xyxy=[30, 30, 90, 90])

    assert calc_region_bubble_overlap_ratio(inside, mask) == pytest.approx(1.0)
    assert calc_region_bubble_overlap_ratio(outside, mask) == pytest.approx(0.0)
    assert calc_region_bubble_overlap_ratio(grazing, mask) < 0.30
    assert calc_region_bubble_overlap_ratio(half_in, mask) >= 0.45
    assert calc_region_bubble_overlap_ratio(out_of_bounds, mask) == pytest.approx(0.0)
    assert calc_region_bubble_overlap_ratio(xyxy_only, mask) == pytest.approx(1.0)
    assert calc_region_bubble_overlap_ratio(inside, None) == pytest.approx(0.0)


def test_should_prime_bubble_cache_for_outside_bubble_font():
    translator = MangaTranslator(params={})

    cfg = Config()
    cfg.render.layout_mode = "smart_scaling"
    cfg.render.page_font_consistency = False
    cfg.render.center_text_in_bubble = False
    cfg.render.outside_bubble_font_family = ""
    cfg.ocr.use_model_bubble_filter = False
    cfg.ocr.use_model_bubble_repair_intersection = False
    cfg.ocr.limit_mask_dilation_to_bubble_mask = False
    cfg.inpainter.solid_fill_pure_bubbles = False
    cfg.detector.use_yolo_obb = False
    cfg.detector.use_sfx_filter = False

    assert translator._should_prime_bubble_cache(cfg) is False

    cfg.render.outside_bubble_font_family = "HandwrittenFont"
    assert translator._should_prime_bubble_cache(cfg) is True

    cfg.render.outside_bubble_font_family = "   "
    assert translator._should_prime_bubble_cache(cfg) is False


def test_assign_default_region_fonts_inside_outside_and_guards():
    translator = MangaTranslator(params={})
    bubble_mask = np.zeros((200, 200), dtype=np.uint8)
    bubble_mask[10:90, 10:90] = 255
    img_rgb = np.zeros((200, 200, 3), dtype=np.uint8)

    cfg = Config()
    cfg.render.font_family = "MainDialogueFont"
    cfg.render.outside_bubble_font_family = "OutsideCaptionFont"

    # Normal case: inside -> main, outside -> outside font, explicit -> preserved
    r_in = _make_region(20, 20, 80, 80)
    r_out = _make_region(120, 120, 180, 180)
    r_explicit = _make_region(120, 20, 180, 80, font_family="CustomUserFont")
    ctx = Context(img_rgb=img_rgb, bubble_mask=bubble_mask, bubble_mask_failed=False, text_regions=[r_in, r_out, r_explicit])
    translator._assign_default_region_fonts(cfg, ctx)

    assert r_in.font_family == "MainDialogueFont"
    assert r_out.font_family == "OutsideCaptionFont"
    assert r_explicit.font_family == "CustomUserFont"

    # Empty outside_bubble_font_family -> everything falls back to main font
    cfg_disabled = Config()
    cfg_disabled.render.font_family = "MainDialogueFont"
    cfg_disabled.render.outside_bubble_font_family = ""
    r_out2 = _make_region(120, 120, 180, 180)
    ctx_disabled = Context(img_rgb=img_rgb, bubble_mask=bubble_mask, bubble_mask_failed=False, text_regions=[r_out2])
    translator._assign_default_region_fonts(cfg_disabled, ctx_disabled)
    assert r_out2.font_family == "MainDialogueFont"

    # Editor export -> must NOT switch unset regions to outside-bubble font
    r_editor = _make_region(120, 120, 180, 180)
    ctx_editor = Context(
        img_rgb=img_rgb,
        bubble_mask=bubble_mask,
        bubble_mask_failed=False,
        editor_export=True,
        text_regions=[r_editor],
    )
    translator._assign_default_region_fonts(cfg, ctx_editor)
    assert r_editor.font_family == "MainDialogueFont"

    # Failed bubble detection -> safe fallback to main font
    r_failed = _make_region(120, 120, 180, 180)
    ctx_failed = Context(
        img_rgb=img_rgb,
        bubble_mask=np.zeros((200, 200), dtype=np.uint8),
        bubble_mask_failed=True,
        text_regions=[r_failed],
    )
    translator._assign_default_region_fonts(cfg, ctx_failed)
    assert r_failed.font_family == "MainDialogueFont"

    # Genuine zero-bubble page (bubble_mask_failed=False) -> outside font applies
    r_zero_bubbles = _make_region(120, 120, 180, 180)
    ctx_zero = Context(
        img_rgb=img_rgb,
        bubble_mask=np.zeros((200, 200), dtype=np.uint8),
        bubble_mask_failed=False,
        text_regions=[r_zero_bubbles],
    )
    translator._assign_default_region_fonts(cfg, ctx_zero)
    assert r_zero_bubbles.font_family == "OutsideCaptionFont"

    # Shape mismatch between bubble_mask and img_rgb -> safe fallback to main font
    r_mismatch = _make_region(120, 120, 180, 180)
    ctx_mismatch = Context(
        img_rgb=img_rgb,
        bubble_mask=np.zeros((100, 100), dtype=np.uint8),
        bubble_mask_failed=False,
        text_regions=[r_mismatch],
    )
    translator._assign_default_region_fonts(cfg, ctx_mismatch)
    assert r_mismatch.font_family == "MainDialogueFont"


def test_config_schema_layout_and_locales_include_outside_bubble_font():
    assert RenderConfig().outside_bubble_font_family is None
    assert RenderSettings().outside_bubble_font_family == ""

    example_cfg = json.loads((ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    assert example_cfg["render"]["outside_bubble_font_family"] == ""

    tab_layout = json.loads(
        (ROOT / "desktop_qt_ui" / "ui" / "main_page" / "settings_tab_layout.json").read_text(encoding="utf-8")
    )
    all_items = [item for tab in tab_layout.get("tabs", []) for item in tab.get("items", [])]
    assert "render.outside_bubble_font_family" in all_items
    assert all_items.index("render.outside_bubble_font_family") == all_items.index("render.font_family") + 1

    required_keys = (
        "label_outside_bubble_font_family",
        "outside_bubble_font_placeholder",
        "desc_render_outside_bubble_font_family",
    )
    for locale in EXPECTED_LOCALES:
        raw = (LOCALE_DIR / f"{locale}.json").read_bytes()
        assert b"\r\n" not in raw, f"{locale}.json must keep LF line endings"
        data = json.loads(raw.decode("utf-8"))
        for key in required_keys:
            assert data.get(key), f"Missing or empty {key} in {locale}.json"


def test_outside_bubble_font_combo_placeholder_and_reset_button():
    app = _ensure_qapp()

    changes: list[tuple[object, str]] = []

    class _DummyController:
        def get_display_mapping(self, key: str):
            if key == "labels":
                return {"outside_bubble_font_family": "框外文字字体"}
            return None

        def get_options_for_key(self, key: str):
            return []

    class _DummyHost(QWidget):
        def __init__(self):
            super().__init__()
            self.controller = _DummyController()
            self.i18n = SimpleNamespace(get_current_locale=lambda: "zh_CN")
            self._settings_value_bindings = {}

        def _t(self, key: str, **_kwargs) -> str:
            return {
                "outside_bubble_font_placeholder": "跟随主字体（不启用）",
                "Reset": "重置",
            }.get(key, key)

        def _on_setting_changed(self, value, full_key: str, display_map=None):
            changes.append((value, full_key))

    host = _DummyHost()
    layout = QVBoxLayout(host)
    try:
        added = dynamic_settings._create_param_widgets(
            host,
            {"outside_bubble_font_family": ""},
            layout,
            "render",
        )
        assert added == 1
        combo, _ = host._settings_value_bindings["render.outside_bubble_font_family"]
        assert isinstance(combo, FontComboBox)
        clear_btn = combo._clear_button
        assert isinstance(clear_btn, QPushButton)

        # Empty initial state: index == -1, currentFamily() == "" (does NOT leak placeholder!)
        assert combo.currentIndex() == -1
        assert combo.currentFamily() == ""
        assert not clear_btn.isEnabled()

        # Selecting a font updates config and enables Reset
        combo.setCurrentFamily("MyOutsideTestFont")
        app.processEvents()
        assert combo.currentFamily() == "MyOutsideTestFont"
        assert clear_btn.isEnabled()
        assert changes[-1] == ("MyOutsideTestFont", "render.outside_bubble_font_family")

        # Clicking Reset clears combo back to "" and disables Reset
        clear_btn.click()
        app.processEvents()
        assert combo.currentIndex() == -1
        assert combo.currentFamily() == ""
        assert not clear_btn.isEnabled()
        assert changes[-1] == ("", "render.outside_bubble_font_family")

        # Syncing config updates both combo and Reset button state
        assert dynamic_settings._sync_setting_widget_values(
            host, {"render": {"outside_bubble_font_family": "SyncedOutsideFont"}}
        )
        assert combo.currentFamily() == "SyncedOutsideFont"
        assert clear_btn.isEnabled()

        assert dynamic_settings._sync_setting_widget_values(
            host, {"render": {"outside_bubble_font_family": ""}}
        )
        assert combo.currentIndex() == -1
        assert combo.currentFamily() == ""
        assert not clear_btn.isEnabled()
    finally:
        delete_widget(host)
        _flush_deferred_deletes(app)
