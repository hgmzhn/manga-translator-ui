import _bootstrap  # noqa: F401, I001

from core.config_models import AppSettings, AppSection


def test_editor_engine_defaults_are_independent_from_homepage_defaults():
    settings = AppSettings(
        translator={"translator": "gemini"},
        ocr={"ocr": "48px"},
    )

    assert settings.app.editor_ocr == "mocr"
    assert settings.app.editor_translator == "openai"
    assert settings.translator.translator == "gemini"
    assert settings.ocr.ocr == "48px"


def test_editor_engine_settings_round_trip_without_overwriting_homepage():
    section = AppSection(editor_ocr="paddleocr", editor_translator="sakura")
    restored = AppSection.model_validate(section.model_dump())

    assert restored.editor_ocr == "paddleocr"
    assert restored.editor_translator == "sakura"
    assert restored.model_dump()["editor_ocr"] == "paddleocr"
    assert restored.model_dump()["editor_translator"] == "sakura"


def test_editor_menu_settings_are_all_declared_in_app_section_and_persist():
    from services import ServiceManager, get_config_service
    from ui.editor.view import EditorView

    defaults = EditorView.EDITOR_SETTING_DEFAULTS
    app_fields = AppSection.model_fields
    default_section = AppSection()
    for key, expected_default in defaults.items():
        assert key in app_fields, f"{key} missing from AppSection"
        assert getattr(default_section, key) is expected_default

    ServiceManager.initialize(str(_bootstrap.ROOT))
    config_service = get_config_service()
    original_config = config_service.get_config()
    emitted = []
    config_service.config_changed.connect(emitted.append)
    try:
        config_service.update_config(
            {
                "app": {
                    "editor_center_scale_enabled": True,
                    "saved_stroke_colors": ["#112233", "#FFFFFF"],
                }
            }
        )
        assert config_service.get_config().app.editor_center_scale_enabled is True
        assert config_service.get_config().app.saved_stroke_colors == [
            "#112233",
            "#FFFFFF",
        ]
        assert emitted and emitted[-1]["app"]["editor_center_scale_enabled"] is True
        assert emitted[-1]["app"]["saved_stroke_colors"] == ["#112233", "#FFFFFF"]
    finally:
        try:
            config_service.config_changed.disconnect(emitted.append)
        except Exception:
            pass
        config_service.set_config(original_config)

