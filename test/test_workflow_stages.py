import _bootstrap  # noqa: I001

from types import SimpleNamespace

import pytest

from core.config_models import AppSettings
from manga_translator.workflow_stages import (
    WORKFLOW_CLI_FLAGS,
    WORKFLOW_SPECS,
    PipelineStage,
    WorkflowMode,
    apply_workflow_mode_to_cli,
    get_workflow_spec,
    resolve_workflow_mode,
    resolve_workflow_plan,
)


def test_workflow_specs_indices_flags_and_modes_are_consistent():
    indices = [spec.ui_index for spec in WORKFLOW_SPECS]
    assert indices == list(range(len(WORKFLOW_SPECS)))
    assert len(WORKFLOW_SPECS) == 11
    assert len({spec.mode for spec in WORKFLOW_SPECS}) == 11
    assert len(WORKFLOW_CLI_FLAGS) == 10
    assert WORKFLOW_SPECS[0].mode is WorkflowMode.NORMAL
    assert WORKFLOW_SPECS[0].cli_flag is None


@pytest.mark.parametrize("spec", WORKFLOW_SPECS, ids=lambda s: s.mode.value)
def test_apply_and_resolve_roundtrip_for_all_11_modes(spec):
    cfg = AppSettings()
    # Dirty all flags first to verify mutual exclusion reset.
    for flag in WORKFLOW_CLI_FLAGS:
        setattr(cfg.cli, flag, True)

    applied = apply_workflow_mode_to_cli(cfg, spec.mode)
    assert applied is spec
    assert resolve_workflow_mode(cfg) is spec.mode
    assert get_workflow_spec(spec.ui_index) is spec

    active_flags = [flag for flag in WORKFLOW_CLI_FLAGS if getattr(cfg.cli, flag)]
    expected_flags = [spec.cli_flag] if spec.cli_flag else []
    assert active_flags == expected_flags

    # Dict roundtrip behaves identically.
    cli_dict = {flag: True for flag in WORKFLOW_CLI_FLAGS}
    apply_workflow_mode_to_cli(cli_dict, spec.ui_index)
    assert resolve_workflow_mode({"cli": cli_dict}) is spec.mode
    active_dict_flags = [flag for flag in WORKFLOW_CLI_FLAGS if cli_dict[flag]]
    assert active_dict_flags == expected_flags


def test_workflow_plan_stages_and_policies_for_key_modes():
    normal = resolve_workflow_plan({"cli": {"save_text": True}})
    assert normal.mode is WorkflowMode.NORMAL
    assert normal.supports_concurrent is True
    assert normal.supports_hq_batch is True
    assert normal.force_single_batch is False
    assert normal.prompt_open_in_editor is True
    assert normal.context_eligible_on_skip is True
    assert normal.has_stage(PipelineStage.DETECT)
    assert normal.has_stage(PipelineStage.OCR)
    assert normal.has_stage(PipelineStage.TRANSLATE)
    assert normal.has_stage(PipelineStage.INPAINT)
    assert normal.has_stage(PipelineStage.RENDER)

    detect_only = resolve_workflow_plan({"cli": {"detect_only": True}})
    assert detect_only.mode is WorkflowMode.DETECT_ONLY
    assert detect_only.supports_concurrent is False
    assert detect_only.supports_hq_batch is False
    assert detect_only.force_single_batch is True
    assert detect_only.prompt_open_in_editor is True
    assert detect_only.skip_translation_and_render is True
    assert detect_only.context_eligible_on_skip is False
    assert detect_only.has_stage(PipelineStage.DETECT)
    assert not detect_only.has_stage(PipelineStage.OCR)
    assert not detect_only.has_stage(PipelineStage.TRANSLATE)
    assert not detect_only.has_stage(PipelineStage.INPAINT)
    assert not detect_only.has_stage(PipelineStage.RENDER)

    resume = resolve_workflow_plan({"cli": {"translate_from_boxes": True}})
    assert resume.mode is WorkflowMode.TRANSLATE_FROM_BOXES
    assert resume.supports_concurrent is False
    assert resume.supports_hq_batch is True
    assert resume.force_single_batch is False
    assert resume.prompt_open_in_editor is True
    assert resume.context_eligible_on_skip is True
    assert not resume.has_stage(PipelineStage.DETECT)
    assert resume.has_stage(PipelineStage.LOAD_BOXES)
    assert resume.has_stage(PipelineStage.OCR)
    assert resume.has_stage(PipelineStage.TRANSLATE)
    assert resume.has_stage(PipelineStage.INPAINT)
    assert resume.has_stage(PipelineStage.RENDER)

    inpaint_only = resolve_workflow_plan({"cli": {"inpaint_only": True}})
    assert inpaint_only.skip_translation_and_render is True
    assert inpaint_only.has_stage(PipelineStage.DETECT)
    assert inpaint_only.has_stage(PipelineStage.INPAINT)
    assert not inpaint_only.has_stage(PipelineStage.OCR)
    assert not inpaint_only.has_stage(PipelineStage.TRANSLATE)
    assert not inpaint_only.has_stage(PipelineStage.RENDER)
    assert inpaint_only.prompt_open_in_editor is False

    colorize_only = resolve_workflow_plan({"cli": {"colorize_only": True}})
    assert colorize_only.stages == frozenset({PipelineStage.COLORIZE})
    assert not colorize_only.has_stage(PipelineStage.UPSCALE)
    assert not colorize_only.has_stage(PipelineStage.DETECT)

    upscale_only = resolve_workflow_plan({"cli": {"upscale_only": True}})
    assert upscale_only.stages == frozenset({PipelineStage.COLORIZE, PipelineStage.UPSCALE})
    assert not upscale_only.has_stage(PipelineStage.DETECT)


def test_template_and_local_json_export_legacy_semantics():
    # template=True + save_text=True -> export original only (no translate/render)
    tpl_save = resolve_workflow_plan({"cli": {"template": True, "save_text": True}})
    assert tpl_save.mode is WorkflowMode.EXPORT_ORIGINAL
    assert tpl_save.template_export_only is True
    assert tpl_save.force_single_batch is True
    assert tpl_save.supports_concurrent is False
    assert tpl_save.supports_hq_batch is False
    assert not tpl_save.has_stage(PipelineStage.TRANSLATE)
    assert not tpl_save.has_stage(PipelineStage.RENDER)
    assert tpl_save.has_stage(PipelineStage.EXPORT_ORIGINAL_TEXT)

    # template=True + save_text=False -> legacy CLI keeps standard stages, disables HQ
    tpl_no_save = resolve_workflow_plan({"cli": {"template": True, "save_text": False}})
    assert tpl_no_save.mode is WorkflowMode.EXPORT_ORIGINAL
    assert tpl_no_save.template_export_only is False
    assert tpl_no_save.force_single_batch is False
    assert tpl_no_save.supports_hq_batch is False
    assert tpl_no_save.has_stage(PipelineStage.TRANSLATE)
    assert tpl_no_save.has_stage(PipelineStage.RENDER)

    # Local JSON export short-circuits detection/OCR/translation
    local_orig = resolve_workflow_plan(
        {"cli": {"template": True, "save_text": True, "export_from_local_json": True}}
    )
    assert local_orig.local_json_export is True
    assert local_orig.stages == frozenset({PipelineStage.EXPORT_ORIGINAL_TEXT})
    assert "local JSON" in local_orig.tip_key

    local_trans = resolve_workflow_plan(
        {"cli": {"generate_and_export": True, "export_from_local_json": True}}
    )
    assert local_trans.local_json_export is True
    assert local_trans.stages == frozenset({PipelineStage.EXPORT_TRANSLATED_TEXT})
    assert "local JSON" in local_trans.tip_key


def test_ui_runtime_and_main_window_prompt_match_workflow_specs():
    from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton
    from desktop_qt_ui.ui.main_page import runtime as main_view_runtime
    from desktop_qt_ui.ui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])

    cfg = AppSettings()

    class _CfgSvc:
        def __init__(self, c):
            self.c = c

        def get_config(self):
            return self.c

        def set_config(self, c):
            self.c = c

        def save_config_file(self):
            return True

    cfg_svc = _CfgSvc(cfg)
    combo = QComboBox()
    combo.addItems([spec.label_key for spec in WORKFLOW_SPECS])
    title = QLabel()
    subtitle = QLabel()
    btn = QPushButton()
    stub = SimpleNamespace(
        config_service=cfg_svc,
        controller=SimpleNamespace(state_manager=SimpleNamespace(is_translating=lambda: False)),
        workflow_mode_combo=combo,
        translation_page_title=title,
        translation_page_subtitle=subtitle,
        start_button=btn,
        _t=lambda key, **kw: key,
    )
    stub.update_start_button_text = lambda: main_view_runtime.update_start_button_text(stub)

    for spec in WORKFLOW_SPECS:
        main_view_runtime.on_workflow_mode_changed(stub, spec.ui_index)
        assert resolve_workflow_mode(cfg_svc.get_config()) is spec.mode
        assert btn.text() == spec.start_button_key
        assert title.text() == spec.label_key
        assert subtitle.text() == spec.tip_key

        # Sync back from config into a scrambled combo index
        combo.setCurrentIndex((spec.ui_index + 1) % len(WORKFLOW_SPECS))
        main_view_runtime.sync_workflow_mode_from_config(stub)
        assert combo.currentIndex() == spec.ui_index

        # MainWindow prompt policy matches spec
        mw_stub = SimpleNamespace(
            config_service=cfg_svc,
            logger=SimpleNamespace(warning=lambda *a, **kw: None),
        )
        assert MainWindow._should_prompt_open_results_in_editor(mw_stub) is spec.prompt_open_in_editor


def test_manga_translator_workflow_plan_tracks_runtime_mutations():
    from manga_translator.manga_translator import MangaTranslator

    mt = MangaTranslator(params={"use_gpu": False})
    assert mt.workflow_plan.mode is WorkflowMode.NORMAL

    mt.detect_only = True
    assert mt.workflow_plan.mode is WorkflowMode.DETECT_ONLY
    assert mt.workflow_plan.force_single_batch is True
    assert not mt.workflow_plan.has_stage(PipelineStage.OCR)

    mt.detect_only = False
    mt.translate_from_boxes = True
    assert mt.workflow_plan.mode is WorkflowMode.TRANSLATE_FROM_BOXES
    assert not mt.workflow_plan.has_stage(PipelineStage.DETECT)
    assert mt.workflow_plan.has_stage(PipelineStage.OCR)
    assert mt.workflow_plan.supports_hq_batch is True


def test_preload_stages_only_prepare_required_models(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from PIL import Image
    import manga_translator.manga_translator as mt_mod
    from manga_translator.config import Config

    def _run_case(params):
        called = []
        for fn_name in (
            "prepare_detection",
            "prepare_ocr",
            "prepare_text_color",
            "prepare_inpainting",
            "prepare_translation",
            "prepare_upscaling",
            "prepare_colorization",
        ):
            async def _rec(*args, _name=fn_name, **kwargs):
                called.append(_name)

            monkeypatch.setattr(mt_mod, fn_name, _rec)

        mt = mt_mod.MangaTranslator(params={**params, "use_gpu": False, "models_ttl": 0})
        monkeypatch.setattr(mt, "_run_detect_only_preprocess", AsyncMock(side_effect=lambda cfg, ctx: ctx))
        monkeypatch.setattr(mt, "_run_translate_from_boxes_preprocess", AsyncMock(side_effect=lambda cfg, ctx: ctx))
        cfg = Config()
        img = Image.new("RGB", (32, 32), color=(255, 255, 255))
        asyncio.run(mt._translate_until_translation(img, cfg))
        return called

    assert _run_case({"colorize_only": True}) == []
    assert _run_case({"upscale_only": True}) == []
    assert _run_case({"detect_only": True}) == ["prepare_detection"]
    resume_called = _run_case({"translate_from_boxes": True})
    assert "prepare_detection" not in resume_called
    assert "prepare_ocr" in resume_called
    assert "prepare_inpainting" in resume_called
    assert "prepare_translation" in resume_called


def test_required_api_sections_and_stage_aware_validation(monkeypatch):
    from desktop_qt_ui.app_logic import MainAppLogic
    from desktop_qt_ui.services.config_service import ConfigService
    from desktop_qt_ui.ui.main_page import env_management

    assert resolve_workflow_plan({"cli": {}}).required_api_sections == frozenset(
        {"translation", "ocr", "color", "render"}
    )
    assert resolve_workflow_plan({"cli": {"detect_only": True}}).required_api_sections == frozenset(
        {"color"}
    )
    assert resolve_workflow_plan(
        {"cli": {"translate_from_boxes": True}}
    ).required_api_sections == frozenset({"translation", "ocr", "color", "render"})
    assert resolve_workflow_plan(
        {"cli": {"translate_json_only": True}}
    ).required_api_sections == frozenset({"translation"})
    assert resolve_workflow_plan(
        {"cli": {"template": True, "save_text": True}}
    ).required_api_sections == frozenset({"ocr", "color"})
    assert resolve_workflow_plan(
        {"cli": {"template": True, "save_text": True, "export_from_local_json": True}}
    ).required_api_sections == frozenset()
    assert resolve_workflow_plan(
        {"cli": {"load_text": True}}
    ).required_api_sections == frozenset({"color", "render"})
    assert resolve_workflow_plan(
        {"cli": {"replace_translation": True}}
    ).required_api_sections == frozenset({"ocr", "color", "render"})

    # ConfigService fallback validator skips translator/ocr in detect_only, but keeps AI colorizer.
    svc = ConfigService.__new__(ConfigService)
    svc.load_env_vars = lambda: {}
    cfg = AppSettings()
    cfg.translator.translator = "openai_hq"
    cfg.ocr.ocr = "openai_ocr"
    cfg.colorizer.colorizer = "none"

    apply_workflow_mode_to_cli(cfg, WorkflowMode.NORMAL)
    missing_normal = {item["section"] for item in svc.get_missing_runtime_api_requirements(cfg, {})}
    assert missing_normal == {"translator", "ocr"}

    apply_workflow_mode_to_cli(cfg, WorkflowMode.DETECT_ONLY)
    assert svc.get_missing_runtime_api_requirements(cfg, {}) == []

    cfg.colorizer.colorizer = "openai_colorizer"
    missing_detect_color = {
        item["section"] for item in svc.get_missing_runtime_api_requirements(cfg, {})
    }
    assert missing_detect_color == {"colorizer"}

    apply_workflow_mode_to_cli(cfg, WorkflowMode.TRANSLATE_FROM_BOXES)
    missing_resume = {item["section"] for item in svc.get_missing_runtime_api_requirements(cfg, {})}
    assert missing_resume == {"translator", "ocr", "colorizer"}

    # MainView candidate validator honors required_sections passed by _validate_runtime_api_requirements.
    checked_sections = []
    monkeypatch.setattr(env_management, "flush_all_pending_env_vars", lambda _self: None)
    monkeypatch.setattr(
        env_management,
        "_collect_required_api_candidate_groups",
        lambda _self, section_key: (
            checked_sections.append(section_key) or (
                {("translation", "openai"): "OpenAI"} if section_key == "translation" else {}
            )
        ),
    )
    monkeypatch.setattr(env_management, "_collect_api_test_items", lambda _self, _section_key: [])

    fake_view = SimpleNamespace(
        controller=SimpleNamespace(_ui_log=lambda *_a, **_kw: None),
        _dialog_parent=lambda: None,
        _t=lambda key, **_kw: key,
    )
    fake_view._validate_api_candidate_availability = (
        lambda *, required_sections=None: env_management.validate_api_candidate_availability(
            fake_view, required_sections=required_sections
        )
    )
    controller = SimpleNamespace(main_view=fake_view)

    detect_cfg = AppSettings()
    apply_workflow_mode_to_cli(detect_cfg, WorkflowMode.DETECT_ONLY)
    assert MainAppLogic._validate_runtime_api_requirements(controller, detect_cfg) is True
    assert checked_sections == ["color"]

    # Even if main view's global config were detect_only, passing a translate_from_boxes task config
    # validates translation/ocr/color/render.
    checked_sections.clear()
    monkeypatch.setattr(
        "PyQt6.QtWidgets.QMessageBox.warning",
        lambda *_a, **_kw: None,
    )
    resume_cfg = AppSettings()
    apply_workflow_mode_to_cli(resume_cfg, WorkflowMode.TRANSLATE_FROM_BOXES)
    assert MainAppLogic._validate_runtime_api_requirements(controller, resume_cfg) is False
    assert checked_sections == ["translation", "ocr", "color", "render"]
