import _bootstrap  # noqa: F401, I001

from types import SimpleNamespace

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication

from core.config_models import AppSection
from editor.editor_model import EditorModel
from services import ServiceManager
from ui.widgets import property_panel as property_panel_module
from ui.widgets.property_panel import PropertyPanel


def _ensure_app():
    ServiceManager.initialize(str(_bootstrap.ROOT))
    return QApplication.instance() or QApplication([])


class _FakeConfigService:
    def __init__(self, initial_collapsed=None):
        self._config = SimpleNamespace(
            app=AppSection(editor_collapsed_sections=initial_collapsed),
            render=SimpleNamespace(font_color="#000000"),
        )
        self.save_count = 0

    def get_config(self):
        return self._config

    def get_config_reference(self):
        return self._config

    def save_config_file(self):
        self.save_count += 1
        return True


def _click_widget_center(widget):
    pos = QPointF(widget.width() / 2.0, widget.height() / 2.0)
    press = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        pos,
        pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        pos,
        pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, press)
    QApplication.sendEvent(widget, release)


def test_editor_collapsed_sections_config_default_and_serialization():
    section = AppSection()
    assert section.editor_collapsed_sections is None
    assert section.model_dump()["editor_collapsed_sections"] is None

    restored = AppSection.model_validate(
        {"editor_collapsed_sections": {"text_content": True, "actions": True}}
    )
    assert restored.editor_collapsed_sections == {
        "text_content": True,
        "actions": True,
    }


def test_property_panel_sections_collapse_expand_and_persist(monkeypatch):
    app = _ensure_app()
    fake_cfg = _FakeConfigService()
    monkeypatch.setattr(
        property_panel_module, "get_config_service", lambda: fake_cfg
    )

    model = EditorModel()
    panel = PropertyPanel(model, None)
    panel.resize(340, 820)
    panel.show()
    app.processEvents()

    # Even with no region selected (card contents disabled), headers remain enabled and collapsible
    assert not panel.text_edit_frame.isContentEnabled()
    assert not panel.style_edit_frame.isContentEnabled()
    assert panel.text_edit_frame.headerWidget.isEnabled()

    expanded_text_height = panel.text_edit_frame.height()
    header_height = panel.text_edit_frame.headerWidget.sizeHint().height()
    assert expanded_text_height > header_height + 100

    # 1. Click header bar directly to collapse Text Content
    _click_widget_center(panel.text_edit_frame.headerWidget)
    app.processEvents()

    assert panel.text_edit_frame.is_collapsed() is True
    assert not panel.text_edit_frame._card.isVisible()
    assert panel.text_edit_frame.height() <= header_height + 4
    assert fake_cfg.get_config_reference().app.editor_collapsed_sections == {
        PropertyPanel.SECTION_TEXT: True
    }
    assert fake_cfg.save_count == 1

    # 2. Click chevron button on Actions section (must toggle once, not double-toggle)
    panel.action_frame.collapseButton.click()
    app.processEvents()

    assert panel.action_frame.is_collapsed() is True
    assert fake_cfg.get_config_reference().app.editor_collapsed_sections == {
        PropertyPanel.SECTION_TEXT: True,
        PropertyPanel.SECTION_ACTION: True,
    }
    assert fake_cfg.save_count == 2

    # 3. Recreate panel and verify collapsed state is restored without extra saves
    panel.close()
    panel2 = PropertyPanel(model, None)
    panel2.resize(340, 820)
    panel2.show()
    app.processEvents()

    assert panel2.mask_edit_frame.is_collapsed() is False
    assert panel2.text_edit_frame.is_collapsed() is True
    assert panel2.style_edit_frame.is_collapsed() is False
    assert panel2.action_frame.is_collapsed() is True
    assert fake_cfg.save_count == 2

    # 4. Expand both back -> config cleans back to None
    _click_widget_center(panel2.text_edit_frame.headerWidget)
    panel2.action_frame.collapseButton.click()
    app.processEvents()

    assert panel2.text_edit_frame.is_collapsed() is False
    assert panel2.text_edit_frame.height() >= expanded_text_height - 4
    assert fake_cfg.get_config_reference().app.editor_collapsed_sections is None
    assert fake_cfg.save_count == 4
    panel2.close()
