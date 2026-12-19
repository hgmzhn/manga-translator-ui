import _bootstrap  # noqa: F401, I001
from _qt_widgets import managed_widget

import json
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from core.config_models import AppSettings
from services.i18n_service import I18nManager
from services.workflow_pipeline_service import (
    TAB_DETECTION,
    TAB_GENERAL,
    TAB_INPAINTING,
    TAB_MODE_SPECIFIC,
    TAB_OCR,
    TAB_TRANSLATION,
    TAB_TYPESETTING,
    build_workflow_pipeline,
)
from ui.main_page import dynamic_settings, runtime as main_view_runtime
from ui.main_page.pages.settings_page import create_settings_page
from ui.widgets.workflow_pipeline_bar import WorkflowPipelineBar

_QT_APP = QApplication.instance() or QApplication([])
LOCALE_DIR = _bootstrap.ROOT / "desktop_qt_ui" / "locales"


def _make_i18n(locale: str = "zh_CN") -> I18nManager:
    return I18nManager(
        locale_dir=str(LOCALE_DIR),
        fallback_locale="zh_CN",
        config_language=locale,
    )


def test_normal_translation_default_marks_optional_steps_inactive():
    config = AppSettings()
    i18n = _make_i18n("zh_CN")

    steps = build_workflow_pipeline(config, translate=i18n.translate)
    by_id = {step.step_id: step for step in steps}

    assert [step.step_id for step in steps] == [
        "colorize",
        "upscale",
        "detect",
        "ocr",
        "translate",
        "inpaint",
        "render",
        "export_psd",
        "batch_concurrent",
    ]
    assert [s.step_id for s in steps if s.kind == "core"] == [
        "detect",
        "ocr",
        "translate",
        "inpaint",
        "render",
    ]
    assert [s.step_id for s in steps if s.kind == "inactive"] == [
        "colorize",
        "upscale",
        "export_psd",
        "batch_concurrent",
    ]
    assert by_id["colorize"].group == "flow"
    assert by_id["upscale"].group == "flow"
    assert by_id["export_psd"].group == "flow"
    assert by_id["batch_concurrent"].group == "modifier"
    assert by_id["detect"].target_tab_id == TAB_DETECTION
    assert by_id["ocr"].target_tab_id == TAB_OCR
    assert by_id["translate"].target_tab_id == TAB_TRANSLATION
    assert by_id["inpaint"].target_tab_id == TAB_INPAINTING
    assert by_id["render"].target_tab_id == TAB_TYPESETTING
    assert by_id["colorize"].target_setting_key == "colorizer.colorizer"
    assert by_id["upscale"].target_setting_key == "upscale.upscale_ratio"
    assert by_id["export_psd"].target_setting_key == "cli.export_editable_psd"
    assert by_id["batch_concurrent"].target_setting_key == "cli.batch_concurrent"


def test_normal_translation_surfaces_colorize_denoise_upscale_revert_psd_and_concurrent():
    config = AppSettings()
    config.colorizer.colorizer = "mc2"
    config.colorizer.denoise_sigma = 30
    config.upscale.upscaler = "realcugan"
    config.upscale.upscale_ratio = 2
    config.upscale.realcugan_model = "2x-denoise3x"
    config.upscale.revert_upscaling = True
    config.cli.export_editable_psd = True
    config.cli.batch_concurrent = True

    i18n = _make_i18n("zh_CN")
    mappings = {
        "colorizer": {"mc2": "Manga Colorization v2"},
        "upscaler": {"realcugan": "Real-CUGAN"},
        "realcugan_model": {"2x-denoise3x": "2倍-降噪3x"},
    }
    steps = build_workflow_pipeline(
        config,
        translate=i18n.translate,
        display_mappings=mappings,
    )
    by_id = {step.step_id: step for step in steps}

    assert [step.step_id for step in steps] == [
        "denoise",
        "colorize",
        "upscale",
        "detect",
        "ocr",
        "translate",
        "inpaint",
        "render",
        "revert_upscale",
        "export_psd",
        "batch_concurrent",
    ]
    assert by_id["denoise"].kind == "extra"
    assert by_id["denoise"].target_setting_key == "colorizer.denoise_sigma"
    assert by_id["denoise"].detail == "σ=30"

    assert by_id["colorize"].kind == "extra"
    assert by_id["colorize"].target_setting_key == "colorizer.colorizer"

    assert by_id["upscale"].kind == "extra"
    assert by_id["upscale"].target_setting_key == "upscale.upscale_ratio"
    assert by_id["upscale"].label == i18n.translate("pipeline_step_upscale_denoise")
    assert by_id["upscale"].detail == "2倍-降噪3x"

    assert by_id["revert_upscale"].kind == "extra"
    assert by_id["revert_upscale"].target_setting_key == "upscale.revert_upscaling"
    assert by_id["export_psd"].kind == "extra"
    assert by_id["export_psd"].target_tab_id == TAB_GENERAL
    assert by_id["batch_concurrent"].kind == "badge"


def test_ai_renderer_marks_inpainting_step_inactive():
    config = AppSettings()
    config.render.renderer = "gemini_renderer"
    steps = build_workflow_pipeline(config, translate=_make_i18n("en_US").translate)

    by_id = {step.step_id: step for step in steps}
    assert by_id["inpaint"].kind == "inactive"
    assert by_id["render"].kind == "core"


def test_original_text_preview_requires_save_text_and_supports_imported_boxes():
    config = AppSettings()
    config.cli.template = True
    config.cli.export_from_local_json = True
    config.cli.save_text = False
    config.cli.batch_concurrent = True
    config.detector.detector = "none"
    config.detector.import_yolo_labels = True
    steps = {step.step_id: step for step in build_workflow_pipeline(config)}
    assert "read_local_json" not in steps
    assert steps["batch_concurrent"].kind == "badge"
    assert steps["detect"].target_setting_key == "detector.import_yolo_labels"
    assert steps["detect"].kind == steps["ocr"].kind == "core"
    config.cli.save_text = True
    enabled = {step.step_id for step in build_workflow_pipeline(config)}
    assert "read_local_json" in enabled and "batch_concurrent" not in enabled


def test_special_workflow_modes_match_backend_stages():
    i18n = _make_i18n("zh_CN")

    # Colorize Only without colorizer selected warns user (plus optional inactive PSD)
    cfg_color = AppSettings()
    cfg_color.cli.colorize_only = True
    cfg_color.colorizer.colorizer = "none"
    steps_color = build_workflow_pipeline(cfg_color, translate=i18n.translate)
    assert [s.step_id for s in steps_color] == ["colorize", "export_psd"]
    assert steps_color[0].kind == "warning"
    assert steps_color[1].kind == "inactive"

    # Upscale Only with colorizer still enabled shows extra colorize/denoise + warning upscale + inactive PSD
    cfg_up = AppSettings()
    cfg_up.cli.upscale_only = True
    cfg_up.colorizer.colorizer = "mc2"
    cfg_up.colorizer.denoise_sigma = 25
    cfg_up.upscale.upscale_ratio = None
    steps_up = build_workflow_pipeline(cfg_up, translate=i18n.translate)
    assert [s.step_id for s in steps_up] == ["denoise", "colorize", "upscale", "export_psd"]
    assert steps_up[0].kind == "extra"
    assert steps_up[1].kind == "extra"
    assert steps_up[2].kind == "warning"
    assert steps_up[3].kind == "inactive"

    # Inpaint Only skips OCR, translation, rendering; shows inactive colorize/upscale/PSD
    cfg_inpaint = AppSettings()
    cfg_inpaint.cli.inpaint_only = True
    steps_inpaint = build_workflow_pipeline(cfg_inpaint, translate=i18n.translate)
    assert [s.step_id for s in steps_inpaint] == ["colorize", "upscale", "detect", "inpaint", "export_psd"]
    assert [s.step_id for s in steps_inpaint if s.kind == "core"] == ["detect", "inpaint"]
    assert [s.step_id for s in steps_inpaint if s.kind == "inactive"] == ["colorize", "upscale", "export_psd"]

    # Export Translation from local JSON skips detection/OCR/API translation
    cfg_export_local = AppSettings()
    cfg_export_local.cli.generate_and_export = True
    cfg_export_local.cli.export_from_local_json = True
    steps_export_local = build_workflow_pipeline(cfg_export_local, translate=i18n.translate)
    assert [s.step_id for s in steps_export_local] == ["read_local_json", "export_translated_txt"]

    # Translate JSON Only
    cfg_json = AppSettings()
    cfg_json.cli.translate_json_only = True
    steps_json = build_workflow_pipeline(cfg_json, translate=i18n.translate)
    assert [s.step_id for s in steps_json] == ["read_json", "translate", "write_json"]

    # Import Translation and Render skips colorize & upscale; shows optional YOLO detect & PSD
    cfg_load = AppSettings()
    cfg_load.cli.load_text = True
    cfg_load.upscale.upscale_ratio = 2
    cfg_load.colorizer.colorizer = "mc2"
    steps_load = build_workflow_pipeline(cfg_load, translate=i18n.translate)
    assert [s.step_id for s in steps_load] == ["import_text", "detect", "inpaint", "render", "export_psd"]
    assert [s.step_id for s in steps_load if s.kind == "core"] == ["import_text", "inpaint", "render"]
    assert [s.step_id for s in steps_load if s.kind == "inactive"] == ["detect", "export_psd"]

    # Replace Translation with template alignment + white fill
    cfg_replace = AppSettings()
    cfg_replace.cli.replace_translation = True
    cfg_replace.inpainter.inpainter = "none"
    cfg_replace.render.enable_template_alignment = True
    steps_replace = build_workflow_pipeline(cfg_replace, translate=i18n.translate)
    assert [s.step_id for s in steps_replace] == [
        "colorize",
        "upscale",
        "detect",
        "ocr",
        "inpaint",
        "paste_translation",
    ]
    assert steps_replace[-1].target_setting_key == "render.enable_template_alignment"


def test_workflow_pipeline_bar_click_and_navigate_to_settings_row(request):
    i18n = _make_i18n("zh_CN")
    config = AppSettings()
    config.upscale.upscaler = "esrgan"
    config.upscale.upscale_ratio = 2

    switched_pages: list[str] = []

    class _FakeView:
        def __init__(self):
            self.config_service = SimpleNamespace(get_config=lambda: config)
            self.controller = SimpleNamespace(
                export_config=lambda: None,
                import_config=lambda: None,
                get_display_mapping=lambda _k: None,
                get_options_for_key=lambda _k: None,
                config_service=self.config_service,
            )
            self.setting_changed = SimpleNamespace(emit=lambda *_a: None)
            self._t = i18n.translate
            self._settings_ui_ready = True
            self._settings_rows_by_key = {}
            self._settings_tab_by_key = {}
            self._highlighted_rows = []
            self.settings_page = create_settings_page(self)

        def _switch_content_page(self, page_key: str):
            switched_pages.append(page_key)

        def _show_setting_description(self, key: str, name: str, description: str):
            self.settings_desc_name.setText(name)
            self.settings_desc_key.setText(key)
            self.settings_desc_text.setText(description)

    view = _FakeView()
    managed_widget(request, view.settings_page)
    # Register a real _ClickableRow inside the Mode Specific tab
    from PyQt6.QtWidgets import QComboBox

    combo = QComboBox()
    panel_layout = view.tab_frames[TAB_MODE_SPECIFIC].layout()
    row = dynamic_settings._ClickableRow(view, "upscale.upscale_ratio", "超分倍数", combo)
    dynamic_settings._register_setting_row(view, "upscale.upscale_ratio", row, panel_layout)
    dynamic_settings._append_settings_row(panel_layout, row)

    bar = managed_widget(request, WorkflowPipelineBar())
    steps = build_workflow_pipeline(config, translate=i18n.translate)
    bar.set_steps(steps)
    bar.step_clicked.connect(
        lambda key, tab: main_view_runtime.navigate_to_setting(view, key, tab)
    )

    upscale_btn = next(
        btn for btn, step in bar._buttons if step.step_id == "upscale"
    )
    assert "border-radius: 5px;" in upscale_btn.styleSheet()
    upscale_btn.click()
    _QT_APP.processEvents()

    assert switched_pages == ["settings"]
    expected_route = view.settings_tab_id_to_route[TAB_MODE_SPECIFIC]
    assert view.settings_tab_route_widgets[expected_route].isVisible() or view.settings_tabs.currentRouteKey() == expected_route
    assert row._selected is True
    assert view.settings_desc_key.text() == "upscale.upscale_ratio"

    # Clicking an inactive optional step (colorize off) also navigates straight to its setting
    color_row = dynamic_settings._ClickableRow(view, "colorizer.colorizer", "上色模型", QComboBox())
    dynamic_settings._register_setting_row(view, "colorizer.colorizer", color_row, panel_layout)
    dynamic_settings._append_settings_row(panel_layout, color_row)
    color_btn = next(
        btn for btn, step in bar._buttons if step.step_id == "colorize"
    )
    assert "dashed" in color_btn.styleSheet()
    color_btn.click()
    _QT_APP.processEvents()
    assert color_row._selected is True
    assert view.settings_desc_key.text() == "colorizer.colorizer"

    bar.apply_theme()


def test_skip_existing_toggle_syncs_with_overwrite_and_pipeline_badge(request):
    i18n = _make_i18n("zh_CN")
    config = AppSettings()
    config.cli.overwrite = True

    class _FakeSwitch:
        def __init__(self, checked: bool = False):
            self.checked = checked

        def setCheckedSilently(self, value: bool):
            self.checked = bool(value)

    bar = managed_widget(request, WorkflowPipelineBar())
    settings_overwrite_switch = _FakeSwitch(checked=True)
    translation_skip_switch = _FakeSwitch(checked=False)

    def _update_single(full_key: str, value):
        if full_key == "cli.overwrite":
            config.cli.overwrite = bool(value)

    view = SimpleNamespace(
        config_service=SimpleNamespace(get_config=lambda: config),
        controller=SimpleNamespace(
            update_single_config=_update_single,
            get_display_mapping=lambda _k: None,
        ),
        skip_existing_switch=translation_skip_switch,
        workflow_pipeline_bar=bar,
        _settings_value_bindings={"cli.overwrite": (settings_overwrite_switch, {})},
        _t=i18n.translate,
    )

    main_view_runtime.on_skip_existing_toggled(view, True)
    assert config.cli.overwrite is False
    assert settings_overwrite_switch.checked is False
    assert any(step.step_id == "skip_existing" for step in bar.steps)

    config.cli.overwrite = True
    main_view_runtime.sync_skip_existing_from_config(view)
    main_view_runtime.refresh_workflow_pipeline(view)
    assert translation_skip_switch.checked is False
    assert not any(step.step_id == "skip_existing" for step in bar.steps)


@pytest.mark.parametrize("locale", ["zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR", "es_ES"])
def test_all_six_locales_contain_pipeline_and_task_report_keys(locale):
    data = json.loads((LOCALE_DIR / f"{locale}.json").read_text(encoding="utf-8"))
    required_keys = (
        "Active Pipeline:",
        "Skip existing outputs (incremental)",
        "skip_existing_outputs_tooltip",
        "pipeline_step_skip_existing",
        "Failed",
        "Close",
        "folder_progress_failed",
        "pipeline_step_denoise",
        "pipeline_step_colorize",
        "pipeline_step_upscale",
        "pipeline_step_upscale_denoise",
        "pipeline_step_click_hint",
        "pipeline_step_off",
        "pipeline_step_skipped",
        "pipeline_note_optional_inactive",
        "pipeline_step_local_json_export",
        "task_report_title",
        "task_report_export_failed_files",
        "task_report_status_missing",
        "task_report_export_success",
    )
    missing = [key for key in required_keys if key not in data or not str(data[key]).strip()]
    assert missing == [], f"Locale {locale} missing keys: {missing}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_load_text_does_not_advertise_imported_boxes_as_an_active_detector():
    config = AppSettings()
    config.cli.load_text = True
    config.detector.detector = "none"
    config.detector.import_yolo_labels = True
    steps = {s.step_id: s for s in build_workflow_pipeline(config)}
    assert steps["detect"].kind == "inactive"
    assert "ocr" not in steps

    config.detector.detector = "default"
    config.detector.use_yolo_obb = True
    steps = {s.step_id: s for s in build_workflow_pipeline(config)}
    assert "YOLO" not in steps["detect"].detail
    config.cli.load_text = False
    steps = {s.step_id: s for s in build_workflow_pipeline(config)}
    assert "YOLO" in steps["detect"].detail
