import _bootstrap  # noqa: F401, I001

from types import SimpleNamespace

from PyQt6.QtWidgets import QApplication

from core.config_models import AppSection
from services import ServiceManager
from ui.widgets import rich_text_floating_editor as floating_module
from ui.widgets.rich_text_editor_components import STYLE_KEYS, clear_style_patch
from ui.widgets.rich_text_floating_editor import RichTextFloatingEditor

_APP = None


def _ensure_app():
    global _APP
    ServiceManager.initialize(str(_bootstrap.ROOT))
    _APP = QApplication.instance() or QApplication([])
    return _APP


class _FakeConfigService:
    def __init__(self, presets_collapsed=True):
        self._config = SimpleNamespace(
            app=AppSection(
                editor_rich_text_presets_collapsed=presets_collapsed,
                editor_auto_rich_text_rules=False,
            )
        )
        self.save_count = 0

    def get_config(self):
        return self._config

    def get_config_reference(self):
        return self._config

    def save_config_file(self):
        self.save_count += 1
        return True


def test_toolbar_24_key_layout_unified_kerning_and_split_mirrors(monkeypatch):
    app = _ensure_app()
    fake_cfg = _FakeConfigService()
    monkeypatch.setattr(floating_module, "get_config_service", lambda: fake_cfg)

    assert len(STYLE_KEYS) == 24
    assert STYLE_KEYS[15] == "Rot"
    assert STYLE_KEYS[-1] == "BL"
    assert "PK" not in STYLE_KEYS
    assert "M" in STYLE_KEYS and "MV" in STYLE_KEYS
    assert clear_style_patch("K") == {"preKerning": None, "kerning": None}

    editor = RichTextFloatingEditor()
    try:
        assert editor.preset_sidebar.is_collapsed() is True
        assert editor.width() < 465

        legacy_doc = {
            "format": "richtext.v1",
            "blocks": [
                {
                    "type": "paragraph",
                    "inlines": [
                        {
                            "type": "text",
                            "text": "字距测试",
                            "style": {"preKerning": 0.25},
                        }
                    ],
                }
            ],
        }
        editor.set_region(
            0, {"translation": "字距测试", "translation_rich": legacy_doc}
        )
        app.processEvents()

        editor.preset_sidebar.toggle_button.click()
        app.processEvents()
        assert editor.preset_sidebar.is_collapsed() is False
        assert fake_cfg.get_config_reference().app.editor_rich_text_presets_collapsed is False
        assert fake_cfg.save_count == 1

        assert editor.toolbar.buttons["K"].isChecked() is True
        assert len(editor.run_list.run_cards) == 1
        k_card = editor.run_list.run_cards[0]
        from qfluentwidgets import DoubleSpinBox

        k_spinboxes = k_card.controls["K"].findChildren(DoubleSpinBox)
        assert len(k_spinboxes) == 2
        pre_spin, post_spin = k_spinboxes
        assert pre_spin.upButton.isHidden() is False
        assert post_spin.downButton.isHidden() is False
        post_spin.upButton.click()
        app.processEvents()
        assert post_spin.value() == 0.05
        assert (
            editor._state.document["blocks"][0]["inlines"][0]["style"].get("kerning")
            == 0.05
        )
        editor._on_toolbar_toggled("K", False)
        app.processEvents()
        assert editor._state.document["blocks"][0]["inlines"][0].get("style", {}) == {}

        # Normal manual K toggle renders a single signed spinbox (kerning only)
        editor._on_toolbar_toggled("K", True)
        app.processEvents()
        assert len(editor.run_list.run_cards) == 1
        single_k_ctrl = editor.run_list.run_cards[0].controls["K"]
        assert isinstance(single_k_ctrl, DoubleSpinBox)
        single_k_ctrl.downButton.click()
        app.processEvents()
        assert single_k_ctrl.value() == -0.05
        assert (
            editor._state.document["blocks"][0]["inlines"][0]["style"].get("kerning")
            == -0.05
        )
        assert (
            "preKerning"
            not in editor._state.document["blocks"][0]["inlines"][0]["style"]
        )
    finally:
        editor.close()


def test_multiline_uniform_style_merges_into_single_card_without_overflow(
    monkeypatch,
):
    app = _ensure_app()
    fake_cfg = _FakeConfigService()
    monkeypatch.setattr(floating_module, "get_config_service", lambda: fake_cfg)

    long_text = (
        "最后，非常感谢大家在X上的回复、感想\n"
        "以及在DLsite上的评价！虽然经常因为赶稿而没法一一回应\n"
        "但我都有在看。明年我也会继续努力的\n"
        "请多多关照。"
    )
    editor = RichTextFloatingEditor()
    try:
        editor.set_region(0, {"translation": long_text})
        editor.show()
        for _ in range(3):
            app.processEvents()

        # Applying M across 4 lines produces ONE merged card, not 4 separate cards
        editor._on_toolbar_toggled("M", True)
        for _ in range(3):
            app.processEvents()
        assert len(editor.run_list.run_cards) == 1
        card = editor.run_list.run_cards[0]
        assert (card.segment.start, card.segment.end) == (0, len(long_text))
        assert "\n" not in card.header.text()
        assert card.width() <= editor.run_list.viewport().width()
        assert card.clear_styles_button.geometry().right() <= card.rect().right()

        # Clicking remove once clears all 4 lines synchronously
        editor._remove_style_from_explicit_range(
            card.segment.start, card.segment.end, "M"
        )
        app.processEvents()
        assert len(editor.run_list.run_cards) == 0
    finally:
        editor.close()


def test_blur_motion_clear_leaves_no_zombie_card_and_preset_applies_to_full_text(
    monkeypatch,
):
    app = _ensure_app()
    fake_cfg = _FakeConfigService()
    monkeypatch.setattr(floating_module, "get_config_service", lambda: fake_cfg)

    from ui.widgets.wheel_filter import TopLevelComboBox

    editor = RichTextFloatingEditor()
    try:
        editor.set_region(0, {"translation": "测试一二", "font_size": 40})
        editor._on_toolbar_toggled("BL", True)
        app.processEvents()
        bl_ctrl = editor.run_list.run_cards[0].controls["BL"]
        combo = bl_ctrl.findChildren(TopLevelComboBox)[0]
        uniform_height = bl_ctrl.sizeHint().height()

        # BL stays single-row in Vertical Shake and reuses the unified intensity spinbox
        from qfluentwidgets import DoubleSpinBox
        from manga_translator.rendering.rich_text import (
            TextStyle,
            ensure_rich_text_document,
        )
        from manga_translator.rendering.text_render._compose import (
            _style_paint_effect_pad,
        )
        from manga_translator.rendering.text_render._render import (
            _document_max_blur_pad,
        )

        emitted: list[dict] = []
        editor.rich_text_changed.connect(
            lambda _idx, doc, _txt: emitted.append(doc)
        )

        amount_spin = bl_ctrl.findChildren(DoubleSpinBox)[0]
        assert amount_spin.isEnabled() is True
        combo.setCurrentIndex(combo.findData("motion"))
        app.processEvents()
        assert bl_ctrl.sizeHint().height() == uniform_height
        assert amount_spin.isEnabled() is True
        assert len(emitted) == 1  # discrete mode change emits immediately

        # Continuous spinbox edits debounce into a single emit on flush
        emitted.clear()
        amount_spin.setValue(0.15)
        amount_spin.setValue(0.20)
        app.processEvents()
        assert len(emitted) == 0
        editor.flush_pending_changes()
        assert len(emitted) == 1
        assert emitted[0]["blocks"][0]["inlines"][0]["style"] == {
            "blur": 0.2,
            "blurMotion": True,
        }

        # Plain blurred text must not double-pad via _document_max_blur_pad
        plain_blur_doc = ensure_rich_text_document(emitted[0])
        assert _document_max_blur_pad(plain_blur_doc, 70) == 0
        # Motion blur pad scales with unified blur intensity, and still honors legacy px
        assert _style_paint_effect_pad(
            TextStyle.from_dict({"blur": 0.20, "blurMotion": True}), 70
        ) > _style_paint_effect_pad(
            TextStyle.from_dict({"blur": 0.08, "blurMotion": True}), 70
        )
        assert _style_paint_effect_pad(
            TextStyle.from_dict(
                {"blur": 0.08, "blurMotion": True, "blurMotionDistance": 8.0}
            ),
            70,
        ) == _style_paint_effect_pad(
            TextStyle.from_dict(
                {"blur": 0.50, "blurMotion": True, "blurMotionDistance": 8.0}
            ),
            70,
        )

        # Turning off BL clears blurMotionDistance too (no empty zombie card)
        editor._on_toolbar_toggled("BL", False)
        app.processEvents()
        assert len(editor.run_list.run_cards) == 0
        assert editor._state.document["blocks"][0]["inlines"][0].get("style", {}) == {}

        # Applying a preset with empty selection applies to the full region text
        monkeypatch.setattr(
            editor._preset_store,
            "load",
            lambda: {
                "RedBold": {
                    "style": {"bold": True, "color": "#E53935"},
                    "ruby": "",
                    "tcy": False,
                }
            },
        )
        editor._select_python_range(0, 0)
        app.processEvents()
        editor._apply_rich_text_preset("RedBold")
        app.processEvents()
        inline_style = editor._state.document["blocks"][0]["inlines"][0]["style"]
        assert inline_style.get("bold") is True
        assert inline_style.get("color") == "#E53935"
    finally:
        editor.close()


def test_blur_keeps_editor_selection_box_locked_to_unblurred_text_size():
    import numpy as np
    from PyQt6.QtGui import QTransform
    from editor import text_renderer_backend
    from editor.text_render_pipeline import build_text_block_from_region

    _ensure_app()
    dst = np.array(
        [[[100, 100], [500, 100], [500, 220], [100, 220]]], dtype=np.float32
    )
    params = {
        "font_size": 40,
        "stroke_width": 0.07,
        "line_spacing": 1.0,
        "letter_spacing": 1.0,
    }

    def _run(style):
        region = {
            "lines": [[[100, 100], [500, 100], [500, 220], [100, 220]]],
            "texts": ["测试文字"],
            "translation": "测试文字",
            "translation_rich": {
                "format": "richtext.v1",
                "blocks": [
                    {
                        "type": "paragraph",
                        "inlines": [
                            {"type": "text", "text": "测试文字", "style": style}
                        ],
                    }
                ],
            },
            "font_size": 40,
            "font_color": "#000000",
            "bg_colors": [255, 255, 255],
            "direction": "h",
            "alignment": "center",
            "center": [300.0, 160.0],
            "angle": 0.0,
        }
        tb = build_text_block_from_region(region)
        pix, _pos, pts = text_renderer_backend.render_text_for_region(
            tb, dst, QTransform(), params
        )
        quad = pts.reshape(4, 2)
        box_w = float(quad[:, 0].max() - quad[:, 0].min())
        box_h = float(quad[:, 1].max() - quad[:, 1].min())
        return pix.width(), pix.height(), round(box_w, 1), round(box_h, 1)

    plain_pw, plain_ph, plain_bw, plain_bh = _run({})
    uni_pw, uni_ph, uni_bw, uni_bh = _run({"blur": 0.30})
    mot_pw, mot_ph, mot_bw, mot_bh = _run({"blur": 0.30, "blurMotion": True})

    # Blue selection box never expands for uniform blur or vertical shake
    assert (uni_bw, uni_bh) == (plain_bw, plain_bh)
    assert (mot_bw, mot_bh) == (plain_bw, plain_bh)
    # Uniform blur keeps feathered pixmap margin; vertical shake adds Y-only margin
    assert uni_pw > plain_pw and uni_ph > plain_ph
    assert mot_pw == plain_pw and mot_ph > plain_ph

    # Controller white_frame sync + layout dst_points also stay locked under blur
    from editor.editor_controller import _sync_white_frame_size_for_font_change
    from editor.render_layout_pipeline import calculate_region_dst_points
    from services.render_parameter_service import RenderParameters

    rp = RenderParameters(
        font_size=40,
        line_spacing=1.0,
        letter_spacing=1.0,
        stroke_width=0.07,
        disable_font_border=False,
    )
    plain_reg = {
        "lines": [[[100, 100], [500, 100], [500, 220], [100, 220]]],
        "texts": ["测试文字"],
        "translation": "测试文字",
        "translation_rich": {
            "format": "richtext.v1",
            "blocks": [
                {"type": "paragraph", "inlines": [{"type": "text", "text": "测试文字", "style": {}}]}
            ],
        },
        "font_size": 40,
        "direction": "h",
        "center": [300.0, 160.0],
        "angle": 0.0,
    }
    blur_reg = {
        **plain_reg,
        "translation_rich": {
            "format": "richtext.v1",
            "blocks": [
                {
                    "type": "paragraph",
                    "inlines": [
                        {"type": "text", "text": "测试文字", "style": {"blur": 0.30}}
                    ],
                }
            ],
        },
    }
    plain_synced = dict(plain_reg)
    blur_synced = dict(blur_reg)
    _sync_white_frame_size_for_font_change(plain_synced, plain_reg, rp, rp)
    _sync_white_frame_size_for_font_change(blur_synced, plain_reg, rp, rp)
    assert blur_synced["white_frame_rect_local"] == plain_synced["white_frame_rect_local"]

    plain_dst = calculate_region_dst_points(build_text_block_from_region(plain_reg), rp)
    blur_dst = calculate_region_dst_points(build_text_block_from_region(blur_reg), rp)
    assert np.allclose(blur_dst, plain_dst)
