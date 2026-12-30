import _bootstrap  # noqa: F401
from PyQt6.QtWidgets import QApplication
from ui.main_page import dynamic_settings
from ui.main_page.env_management import (
    _build_api_rotation_reorder_updates,
    _reorder_api_rotation_slot,
    _resolve_api_slot_drop_target,
    flush_all_pending_env_vars,
    on_api_feature_combo_changed,
)
from ui.qfluentwidgets_patches import install_qfluentwidgets_safety_patches

SLOT_KEYS = ("OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_API_BASE")
_APP: QApplication | None = None


def _ensure_qapp() -> QApplication:
    global _APP
    app = QApplication.instance()
    if app is None:
        _APP = QApplication([])
        app = _APP
    install_qfluentwidgets_safety_patches()
    return app


def test_api_slot_reorder_moves_complete_credentials_as_one_unit() -> None:
    current = {
        "OPENAI_API_KEY": "key-1",
        "OPENAI_MODEL": "model-1",
        "OPENAI_API_BASE": "base-1",
        "OPENAI_API_KEY_2": "key-2",
        "OPENAI_MODEL_2": "model-2",
        "OPENAI_API_BASE_2": "base-2",
        "OPENAI_API_KEY_3": "key-3",
        "OPENAI_MODEL_3": "model-3",
        "OPENAI_API_BASE_3": "base-3",
        "OPENAI_API_ROTATION_STRATEGY": "failover",
        "GEMINI_API_KEY": "unrelated",
    }

    updates = _build_api_rotation_reorder_updates(current, SLOT_KEYS, 1, 3, 3)
    reordered = current | updates

    assert [reordered["OPENAI_API_KEY"], reordered["OPENAI_API_KEY_2"], reordered["OPENAI_API_KEY_3"]] == [
        "key-2",
        "key-3",
        "key-1",
    ]
    assert [reordered["OPENAI_MODEL"], reordered["OPENAI_MODEL_2"], reordered["OPENAI_MODEL_3"]] == [
        "model-2",
        "model-3",
        "model-1",
    ]
    assert [reordered["OPENAI_API_BASE"], reordered["OPENAI_API_BASE_2"], reordered["OPENAI_API_BASE_3"]] == [
        "base-2",
        "base-3",
        "base-1",
    ]
    assert reordered["OPENAI_API_ROTATION_STRATEGY"] == "failover"
    assert reordered["GEMINI_API_KEY"] == "unrelated"


def test_api_slot_reorder_preserves_empty_fields() -> None:
    current = {
        "OPENAI_API_KEY": "key-1",
        "OPENAI_MODEL": "model-1",
        "OPENAI_API_BASE": "base-1",
        "OPENAI_API_KEY_2": "key-2",
        "OPENAI_API_BASE_2": "base-2",
        "OPENAI_API_KEY_3": "key-3",
        "OPENAI_MODEL_3": "model-3",
        "OPENAI_API_BASE_3": "base-3",
    }

    updates = _build_api_rotation_reorder_updates(current, SLOT_KEYS, 2, 1, 3)

    assert updates["OPENAI_API_KEY"] == "key-2"
    assert updates["OPENAI_MODEL"] == ""
    assert updates["OPENAI_API_BASE"] == "base-2"
    assert updates["OPENAI_API_KEY_2"] == "key-1"
    assert updates["OPENAI_MODEL_2"] == "model-1"
    assert updates["OPENAI_API_BASE_2"] == "base-1"


def test_api_slot_drop_target_respects_before_and_after_positions() -> None:
    assert _resolve_api_slot_drop_target(1, 3, drop_after=False, slot_count=3) == 2
    assert _resolve_api_slot_drop_target(1, 3, drop_after=True, slot_count=3) == 3
    assert _resolve_api_slot_drop_target(3, 1, drop_after=False, slot_count=3) == 1
    assert _resolve_api_slot_drop_target(3, 1, drop_after=True, slot_count=3) == 2
    assert _resolve_api_slot_drop_target(2, 2, drop_after=True, slot_count=3) == 2


def test_api_slot_reorder_persists_one_batch_and_refreshes_page() -> None:
    class ConfigService:
        def __init__(self):
            self.values = {
                "OPENAI_API_KEY": "key-1",
                "OPENAI_MODEL": "model-1",
                "OPENAI_API_BASE": "base-1",
                "OPENAI_API_KEY_2": "key-2",
                "OPENAI_MODEL_2": "model-2",
                "OPENAI_API_BASE_2": "base-2",
            }
            self.saved_batches = []
            self.flush_count = 0

        def load_env_vars(self):
            return dict(self.values)

        def save_env_vars(self, updates):
            self.saved_batches.append(dict(updates))
            self.values.update(updates)
            return True

        def flush_pending_writes(self):
            self.flush_count += 1
            return True

    class Controller:
        def __init__(self, config_service):
            self.config_service = config_service

    class View:
        def __init__(self):
            self.config_service = ConfigService()
            self.controller = Controller(self.config_service)
            self._env_api_groups_signature = "old"
            self.refresh_calls = []
            self.selector_refresh_count = 0

        def _refresh_env_api_groups(self, *, force=False):
            self.refresh_calls.append(force)

        def _refresh_api_feature_selectors(self):
            self.selector_refresh_count += 1

    view = View()

    _reorder_api_rotation_slot(view, SLOT_KEYS, 1, 2)

    assert view.config_service.flush_count == 1
    assert len(view.config_service.saved_batches) == 1
    assert view.config_service.values["OPENAI_API_KEY"] == "key-2"
    assert view.config_service.values["OPENAI_MODEL"] == "model-2"
    assert view.config_service.values["OPENAI_API_BASE"] == "base-2"
    assert view.config_service.values["OPENAI_API_KEY_2"] == "key-1"
    assert view.refresh_calls == [True]
    assert view.selector_refresh_count == 1
    assert view._env_api_groups_signature is None


def test_flush_all_pending_env_vars_saves_visible_values_before_refresh() -> None:
    class Widget:
        def __init__(self, value):
            self.value = value

        def text(self):
            return self.value

    class ConfigService:
        def __init__(self):
            self.saved_batches = []
            self.flush_count = 0

        def save_env_vars(self, updates):
            self.saved_batches.append(dict(updates))
            return True

        def flush_pending_writes(self):
            self.flush_count += 1
            return True

    class Controller:
        def __init__(self, config_service):
            self.config_service = config_service

    class View:
        def __init__(self):
            self.config_service = ConfigService()
            self.controller = Controller(self.config_service)
            self.env_widgets = {
                "OPENAI_API_KEY": (None, Widget("test-key")),
                "OPENAI_MODEL": (None, Widget("gpt-test")),
            }

    view = View()
    flush_all_pending_env_vars(view)

    assert view.config_service.saved_batches == [
        {"OPENAI_API_KEY": "test-key", "OPENAI_MODEL": "gpt-test"}
    ]
    assert view.config_service.flush_count == 1


def test_api_feature_combo_change_syncs_settings_widget_without_loop(monkeypatch) -> None:
    _ensure_qapp()

    emitted: list[tuple[str, str]] = []
    settings_signals: list[str] = []
    refresh_scheduled: list[bool] = []

    class SignalStub:
        def emit(self, key: str, value: str) -> None:
            emitted.append((key, value))

    ocr_settings_combo = dynamic_settings.QComboBox()
    ocr_settings_combo.addItems(["hayai_ocr", "openai_ocr"])
    ocr_settings_combo.setCurrentText("hayai_ocr")
    ocr_settings_combo.currentTextChanged.connect(settings_signals.append)

    translator_settings_combo = dynamic_settings.QComboBox()
    translator_display_map = {"openai": "OpenAI 翻译", "gemini": "Gemini 翻译"}
    translator_settings_combo.addItems(list(translator_display_map.values()))
    translator_settings_combo.setCurrentText("OpenAI 翻译")
    translator_settings_combo.currentTextChanged.connect(settings_signals.append)

    api_ocr_combo = dynamic_settings.QComboBox()
    api_ocr_combo._api_feature_setting_key = "ocr.ocr"
    api_ocr_combo.addItem("hayai_ocr", userData="hayai_ocr")
    api_ocr_combo.addItem("openai_ocr", userData="openai_ocr")
    api_ocr_combo.setCurrentIndex(1)

    api_translator_combo = dynamic_settings.QComboBox()
    api_translator_combo._api_feature_setting_key = "translator.translator"
    api_translator_combo.addItem("OpenAI 翻译", userData="openai")
    api_translator_combo.addItem("Gemini 翻译", userData="gemini")
    api_translator_combo.setCurrentIndex(1)

    class View:
        def __init__(self):
            self.setting_changed = SignalStub()
            self._settings_rendered_signature = "cached-signature"
            self._settings_value_bindings = {
                "ocr.ocr": (ocr_settings_combo, {}),
                "translator.translator": (translator_settings_combo, translator_display_map),
            }

    from ui.main_page import env_management

    monkeypatch.setattr(
        env_management,
        "_schedule_api_feature_refresh",
        lambda _view: refresh_scheduled.append(True),
    )

    view = View()
    on_api_feature_combo_changed(view, api_ocr_combo)
    on_api_feature_combo_changed(view, api_translator_combo)

    assert ocr_settings_combo.currentText() == "openai_ocr"
    assert translator_settings_combo.currentText() == "Gemini 翻译"
    assert settings_signals == []
    assert emitted == [
        ("ocr.ocr", "openai_ocr"),
        ("translator.translator", "gemini"),
    ]
    assert view._settings_rendered_signature is None
    assert refresh_scheduled == [True, True]


def test_setting_change_invalidates_rendered_signature_so_reload_syncs_widget(monkeypatch) -> None:
    _ensure_qapp()

    emitted: list[tuple[str, object]] = []

    class SignalStub:
        def emit(self, key: str, value: object) -> None:
            emitted.append((key, value))

    class ControllerStub:
        def get_options_for_key(self, key: str):
            if key == "ocr":
                return ["hayai_ocr", "openai_ocr"]
            return []

        def get_display_mapping(self, _key: str):
            return None

    ocr_combo = dynamic_settings.QComboBox()
    ocr_combo.addItems(["hayai_ocr", "openai_ocr"])
    ocr_combo.setCurrentText("hayai_ocr")

    initial_config = {"ocr": {"ocr": "hayai_ocr"}, "render": {}}

    class View:
        def __init__(self):
            self.controller = ControllerStub()
            self.setting_changed = SignalStub()
            self._settings_ui_ready = True
            self._settings_value_bindings = {"ocr.ocr": (ocr_combo, {})}
            self._settings_rendered_structure_signature = (
                dynamic_settings._settings_structure_signature(self, initial_config)
            )
            self._settings_rendered_signature = None

        def _refresh_api_feature_selectors(self):
            pass

        def _refresh_prompt_manager(self):
            pass

    monkeypatch.setattr(dynamic_settings, "_refresh_env_api_groups", lambda _view: None)
    monkeypatch.setattr(dynamic_settings.QTimer, "singleShot", lambda _ms, fn: None)

    view = View()
    assert view._settings_rendered_structure_signature is not None
    dynamic_settings.set_parameters(view, initial_config)
    assert view._settings_rendered_signature is not None

    # User changes OCR in settings widget; cached signature must be invalidated.
    ocr_combo.setCurrentText("openai_ocr")
    dynamic_settings._on_setting_changed(view, "openai_ocr", "ocr.ocr", None)
    assert view._settings_rendered_signature is None
    assert emitted == [("ocr.ocr", "openai_ocr")]

    # Reloading initial_config must not early-return on stale signature; it syncs widget back.
    dynamic_settings.set_parameters(view, initial_config)
    assert ocr_combo.currentText() == "hayai_ocr"
