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
