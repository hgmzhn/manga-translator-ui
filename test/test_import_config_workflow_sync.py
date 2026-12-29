import _bootstrap  # noqa: I001

import json
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton

from core.config_models import AppSettings
from desktop_qt_ui.app_logic import MainAppLogic
import desktop_qt_ui.ui.main_page.view as main_view_module
from desktop_qt_ui.ui.main_page import runtime as main_view_runtime
from desktop_qt_ui.ui.main_page.view import MainView

_QT_APP = QApplication.instance() or QApplication([])


class _Signal:
    def __init__(self):
        self.values = []

    def emit(self, *args):
        self.values.append(args)


class _DummyConfigService:
    def __init__(self, config: AppSettings):
        self._config = config
        self.saved = 0

    def get_config(self) -> AppSettings:
        return self._config

    def set_config(self, config: AppSettings) -> None:
        self._config = config

    def save_config_file(self) -> bool:
        self.saved += 1
        return True


class _DummyStateManager:
    def __init__(self):
        self.current_configs = []
        self._translating = False

    def set_current_config(self, config) -> None:
        self.current_configs.append(config)

    def is_translating(self) -> bool:
        return self._translating


def test_import_config_updates_state_manager_and_emits_config_loaded(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFileDialog, QMessageBox

    initial = AppSettings()
    initial.cli.template = True
    initial.app.last_output_path = "D:/preserved_output"

    imported_path = tmp_path / "shared_config.json"
    imported_path.write_text(
        json.dumps(
            {
                "cli": {"template": False, "load_text": False},
                "app": {"last_output_path": "C:/should_not_overwrite"},
            }
        ),
        encoding="utf-8",
    )

    config_service = _DummyConfigService(initial)
    state_manager = _DummyStateManager()
    config_loaded = _Signal()
    info_dialogs = []
    critical_dialogs = []

    logic = SimpleNamespace(
        config_service=config_service,
        state_manager=state_manager,
        config_loaded=config_loaded,
        logger=SimpleNamespace(info=lambda *a, **kw: None, error=lambda *a, **kw: None),
        _t=lambda key, **kw: key,
    )

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: (str(imported_path), ""))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: info_dialogs.append((a, kw)))
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **kw: critical_dialogs.append((a, kw)))

    MainAppLogic.import_config(logic)

    assert not critical_dialogs
    assert len(info_dialogs) == 1
    assert config_service.saved == 1
    assert config_service.get_config().cli.template is False
    assert config_service.get_config().app.last_output_path == "D:/preserved_output"
    assert len(state_manager.current_configs) == 1
    assert state_manager.current_configs[0].cli.template is False
    assert len(config_loaded.values) == 1
    assert config_loaded.values[0][0]["cli"]["template"] is False


def test_main_view_set_parameters_syncs_workflow_mode_and_start_button(monkeypatch):
    config = AppSettings()
    config.cli.template = True
    config_service = _DummyConfigService(config)
    state_manager = _DummyStateManager()

    combo = QComboBox()
    combo.addItems([
        "Normal Translation",
        "Export Translation",
        "Export Original Text",
        "Translate JSON Only",
        "Import Translation and Render",
        "Colorize Only",
        "Upscale Only",
        "Inpaint Only",
        "Replace Translation",
    ])
    title_label = QLabel()
    subtitle_label = QLabel()
    start_button = QPushButton()

    # Simulate stale UI still showing Export Original Text (index 2) after config changed.
    combo.setCurrentIndex(2)
    title_label.setText("Export Original Text")
    start_button.setText("Generate Original Text Template")

    view_stub = SimpleNamespace(
        config_service=config_service,
        controller=SimpleNamespace(state_manager=state_manager),
        workflow_mode_combo=combo,
        translation_page_title=title_label,
        translation_page_subtitle=subtitle_label,
        start_button=start_button,
        _t=lambda key, **kw: key,
    )
    view_stub._sync_workflow_mode_from_config = (
        lambda: main_view_runtime.sync_workflow_mode_from_config(view_stub)
    )
    view_stub.update_start_button_text = (
        lambda: main_view_runtime.update_start_button_text(view_stub)
    )

    dynamic_calls = []
    monkeypatch.setattr(
        main_view_module.main_view_dynamic,
        "set_parameters",
        lambda self_obj, cfg: dynamic_calls.append(cfg),
    )

    # Simulate importing a config that switches cli.template from True -> False.
    updated = AppSettings()
    updated.cli.template = False
    config_service.set_config(updated)

    MainView.set_parameters(view_stub, updated.model_dump())

    assert len(dynamic_calls) == 1
    assert combo.currentIndex() == 0
    assert title_label.text() == "Normal Translation"
    assert start_button.text() == "Start Translation"

    # Also verify syncing back to another workflow mode (Import Translation and Render -> index 4).
    updated2 = AppSettings()
    updated2.cli.load_text = True
    config_service.set_config(updated2)

    MainView.set_parameters(view_stub, updated2.model_dump())

    assert combo.currentIndex() == 4
    assert title_label.text() == "Import Translation and Render"
    assert start_button.text() == "Import Translation and Render"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
