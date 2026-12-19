"""Pure workflow pipeline resolver mapping current AppSettings to executable UI steps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

TAB_GENERAL = "tab_custom_1"
TAB_TRANSLATION = "tab_custom_2"
TAB_INPAINTING = "tab_custom_3"
TAB_TYPESETTING = "tab_custom_4"
TAB_OCR = "tab_custom_5"
TAB_MODE_SPECIFIC = "tab_custom_6"
TAB_DETECTION = "tab_custom_7"

_TAB_TITLE_KEY_BY_ID = {
    TAB_GENERAL: "General",
    TAB_TRANSLATION: "Translation",
    TAB_INPAINTING: "Inpainting",
    TAB_TYPESETTING: "Typesetting",
    TAB_OCR: "OCR",
    TAB_MODE_SPECIFIC: "Mode Specific",
    TAB_DETECTION: "Detection",
}

_DISABLED_UPSCALE_VALUES = frozenset({"", "none", "0", "不使用", "not use", "do not use", "disabled"})
_AI_RENDERERS = frozenset({"openai_renderer", "gemini_renderer"})


@dataclass(frozen=True, slots=True)
class WorkflowPipelineStep:
    step_id: str
    label: str
    detail: str
    tooltip: str
    target_setting_key: str
    target_tab_id: str
    kind: str = "core"  # "core" | "extra" | "inactive" | "warning" | "badge"
    group: str = "flow"  # "flow" | "modifier"


def _section(config: Any, name: str) -> Any:
    if isinstance(config, Mapping):
        return config.get(name, {}) or {}
    return getattr(config, name, None)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _norm_enum_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    raw = getattr(value, "value", value)
    return str(raw).strip()


def resolve_workflow_mode_key(config: Any) -> str:
    """Resolve the active workflow mode key with the same precedence as runtime.py."""
    cli = _section(config, "cli")
    if bool(_field(cli, "replace_translation", False)):
        return "replace_translation"
    if bool(_field(cli, "inpaint_only", False)):
        return "inpaint_only"
    if bool(_field(cli, "upscale_only", False)):
        return "upscale_only"
    if bool(_field(cli, "colorize_only", False)):
        return "colorize_only"
    if bool(_field(cli, "load_text", False)):
        return "load_text"
    if bool(_field(cli, "translate_json_only", False)):
        return "translate_json_only"
    if bool(_field(cli, "template", False)):
        return "export_original"
    if bool(_field(cli, "generate_and_export", False)):
        return "export_translation"
    return "normal"


def is_colorizer_enabled(config: Any) -> bool:
    colorizer = _norm_enum_str(_field(_section(config, "colorizer"), "colorizer", "none"), "none").lower()
    return colorizer not in {"", "none"}


def is_mc2_denoise_enabled(config: Any) -> bool:
    colorizer_cfg = _section(config, "colorizer")
    colorizer = _norm_enum_str(_field(colorizer_cfg, "colorizer", "none"), "none").lower()
    if colorizer != "mc2":
        return False
    sigma = _field(colorizer_cfg, "denoise_sigma", 30)
    try:
        sigma_int = int(sigma)
    except (TypeError, ValueError):
        return False
    return 0 <= sigma_int <= 255


def is_upscaling_enabled(config: Any, disabled_labels: set[str] | None = None) -> bool:
    upscale_cfg = _section(config, "upscale")
    ratio = _field(upscale_cfg, "upscale_ratio", None)
    if ratio is None or ratio is False:
        return False
    if isinstance(ratio, (int, float)):
        return ratio > 0
    text = str(ratio).strip()
    lowered = text.lower()
    if lowered in _DISABLED_UPSCALE_VALUES:
        return False
    if disabled_labels and lowered in disabled_labels:
        return False
    return True


def is_realcugan_denoise_model(config: Any, disabled_labels: set[str] | None = None) -> bool:
    if not is_upscaling_enabled(config, disabled_labels=disabled_labels):
        return False
    upscale_cfg = _section(config, "upscale")
    upscaler = _norm_enum_str(_field(upscale_cfg, "upscaler", ""), "").lower()
    if upscaler != "realcugan":
        return False
    model = _norm_enum_str(_field(upscale_cfg, "realcugan_model", ""), "").lower()
    return "denoise" in model and "no-denoise" not in model


def _mapped(display_mappings: Mapping[str, Mapping[str, str]] | None, map_key: str, value: str) -> str:
    if not display_mappings:
        return value
    table = display_mappings.get(map_key)
    if isinstance(table, Mapping) and value in table:
        return str(table[value])
    return value


def _build_tooltip(
    translate: Callable[..., str],
    title: str,
    summary: str,
    tab_id: str,
    setting_key: str,
    extra_note: str = "",
) -> str:
    tab_title = translate(_TAB_TITLE_KEY_BY_ID.get(tab_id, "Settings"))
    lines = [f"{title}: {summary}" if summary else title]
    if extra_note:
        lines.append(extra_note)
    lines.append(
        translate(
            "pipeline_step_click_hint",
            tab=tab_title,
            config_key=setting_key,
        )
    )
    return "\n".join(lines)


def build_workflow_pipeline(
    config: Any,
    *,
    translate: Callable[..., str] | None = None,
    display_mappings: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[WorkflowPipelineStep, ...]:
    """Return ordered pipeline steps (both active and toggleable optional stages)."""
    _t = translate or (lambda key, **kwargs: key.format(**kwargs) if kwargs else key)
    mappings = display_mappings or {}

    disabled_labels = {str(_t("upscale_ratio_not_use")).strip().lower()}
    mode = resolve_workflow_mode_key(config)
    cli_cfg = _section(config, "cli")
    colorizer_cfg = _section(config, "colorizer")
    upscale_cfg = _section(config, "upscale")
    detector_cfg = _section(config, "detector")
    ocr_cfg = _section(config, "ocr")
    translator_cfg = _section(config, "translator")
    inpainter_cfg = _section(config, "inpainter")
    render_cfg = _section(config, "render")

    steps: list[WorkflowPipelineStep] = []

    colorizer_raw = _norm_enum_str(_field(colorizer_cfg, "colorizer", "none"), "none")
    colorizer_on = is_colorizer_enabled(config)
    mc2_selected = colorizer_raw.lower() == "mc2"
    mc2_denoise_on = is_mc2_denoise_enabled(config)
    upscale_on = is_upscaling_enabled(config, disabled_labels=disabled_labels)
    realcugan_denoise = is_realcugan_denoise_model(config, disabled_labels=disabled_labels)

    detector_raw = _norm_enum_str(_field(detector_cfg, "detector", "default"), "default")
    ocr_raw = _norm_enum_str(_field(ocr_cfg, "ocr", "48px"), "48px")
    hybrid_ocr = bool(_field(ocr_cfg, "use_hybrid_ocr", False))
    secondary_ocr_raw = _norm_enum_str(_field(ocr_cfg, "secondary_ocr", ""), "")
    translator_raw = _norm_enum_str(_field(translator_cfg, "translator", "openai_hq"), "openai_hq")
    inpainter_raw = _norm_enum_str(_field(inpainter_cfg, "inpainter", "lama_mpe"), "lama_mpe")
    renderer_raw = _norm_enum_str(_field(render_cfg, "renderer", "default"), "default")
    ai_renderer_skips_inpaint = renderer_raw.lower() in _AI_RENDERERS
    revert_upscaling = bool(_field(upscale_cfg, "revert_upscaling", False))
    export_psd = bool(_field(cli_cfg, "export_editable_psd", False))
    psd_script_only = bool(_field(cli_cfg, "psd_script_only", False))
    export_from_local_json = bool(_field(cli_cfg, "export_from_local_json", False))
    save_text = bool(_field(cli_cfg, "save_text", True))
    overwrite = bool(_field(cli_cfg, "overwrite", True))
    batch_concurrent = bool(_field(cli_cfg, "batch_concurrent", False))
    template_alignment = bool(_field(render_cfg, "enable_template_alignment", False))
    import_yolo_labels = bool(_field(detector_cfg, "import_yolo_labels", False))

    off_label = _t("pipeline_step_off")
    skipped_label = _t("pipeline_step_skipped")
    inactive_note = _t("pipeline_note_optional_inactive")

    def append_colorize(*, required: bool = False) -> None:
        if colorizer_on:
            colorizer_label = _mapped(mappings, "colorizer", colorizer_raw)
            if mc2_selected:
                denoise_title = _t("pipeline_step_denoise")
                if mc2_denoise_on:
                    sigma = _field(colorizer_cfg, "denoise_sigma", 30)
                    steps.append(
                        WorkflowPipelineStep(
                            step_id="denoise",
                            label=denoise_title,
                            detail=f"σ={sigma}",
                            tooltip=_build_tooltip(
                                _t,
                                denoise_title,
                                f"FFDNet (σ={sigma})",
                                TAB_MODE_SPECIFIC,
                                "colorizer.denoise_sigma",
                                extra_note=_t("pipeline_note_mc2_denoise"),
                            ),
                            target_setting_key="colorizer.denoise_sigma",
                            target_tab_id=TAB_MODE_SPECIFIC,
                            kind="extra",
                        )
                    )
                else:
                    steps.append(
                        WorkflowPipelineStep(
                            step_id="denoise",
                            label=denoise_title,
                            detail=off_label,
                            tooltip=_build_tooltip(
                                _t,
                                denoise_title,
                                off_label,
                                TAB_MODE_SPECIFIC,
                                "colorizer.denoise_sigma",
                                extra_note=inactive_note,
                            ),
                            target_setting_key="colorizer.denoise_sigma",
                            target_tab_id=TAB_MODE_SPECIFIC,
                            kind="inactive",
                        )
                    )
            colorize_title = _t("pipeline_step_colorize")
            steps.append(
                WorkflowPipelineStep(
                    step_id="colorize",
                    label=colorize_title,
                    detail=colorizer_label,
                    tooltip=_build_tooltip(
                        _t,
                        colorize_title,
                        colorizer_label,
                        TAB_MODE_SPECIFIC,
                        "colorizer.colorizer",
                        extra_note="" if required else _t("pipeline_note_optional_active"),
                    ),
                    target_setting_key="colorizer.colorizer",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="core" if required else "extra",
                )
            )
        elif required:
            colorize_title = _t("pipeline_step_colorize")
            not_set = _t("pipeline_step_not_configured")
            steps.append(
                WorkflowPipelineStep(
                    step_id="colorize",
                    label=colorize_title,
                    detail=not_set,
                    tooltip=_build_tooltip(
                        _t,
                        colorize_title,
                        not_set,
                        TAB_MODE_SPECIFIC,
                        "colorizer.colorizer",
                        extra_note=_t("pipeline_note_select_colorizer"),
                    ),
                    target_setting_key="colorizer.colorizer",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="warning",
                )
            )
        else:
            colorize_title = _t("pipeline_step_colorize")
            steps.append(
                WorkflowPipelineStep(
                    step_id="colorize",
                    label=colorize_title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        colorize_title,
                        off_label,
                        TAB_MODE_SPECIFIC,
                        "colorizer.colorizer",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="colorizer.colorizer",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="inactive",
                )
            )

    def append_upscale(*, required: bool = False) -> None:
        if upscale_on:
            upscaler_raw = _norm_enum_str(_field(upscale_cfg, "upscaler", "esrgan"), "esrgan")
            upscaler_label = _mapped(mappings, "upscaler", upscaler_raw)
            ratio = _field(upscale_cfg, "upscale_ratio", None)
            realcugan_model = _norm_enum_str(_field(upscale_cfg, "realcugan_model", ""), "")
            if upscaler_raw.lower() == "realcugan" and realcugan_model:
                model_label = _mapped(mappings, "realcugan_model", realcugan_model)
                chip_detail = model_label
                full_summary = f"{upscaler_label} · {model_label}"
            elif upscaler_raw.lower() == "mangajanai":
                ratio_text = str(ratio) if isinstance(ratio, str) else f"x{ratio}"
                chip_detail = f"{upscaler_label} {ratio_text}"
                full_summary = chip_detail
            else:
                chip_detail = f"{upscaler_label} {ratio}x"
                full_summary = chip_detail

            title = _t("pipeline_step_upscale_denoise") if realcugan_denoise else _t("pipeline_step_upscale")
            extra_notes = []
            if realcugan_denoise:
                extra_notes.append(_t("pipeline_note_realcugan_denoise"))
            if not required:
                extra_notes.append(_t("pipeline_note_optional_active"))
            steps.append(
                WorkflowPipelineStep(
                    step_id="upscale",
                    label=title,
                    detail=chip_detail,
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        full_summary,
                        TAB_MODE_SPECIFIC,
                        "upscale.upscale_ratio",
                        extra_note="\n".join(extra_notes),
                    ),
                    target_setting_key="upscale.upscale_ratio",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="core" if required else "extra",
                )
            )
        elif required:
            title = _t("pipeline_step_upscale")
            not_set = _t("pipeline_step_not_configured")
            steps.append(
                WorkflowPipelineStep(
                    step_id="upscale",
                    label=title,
                    detail=not_set,
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        not_set,
                        TAB_MODE_SPECIFIC,
                        "upscale.upscale_ratio",
                        extra_note=_t("pipeline_note_select_upscale_ratio"),
                    ),
                    target_setting_key="upscale.upscale_ratio",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="warning",
                )
            )
        else:
            title = _t("pipeline_step_upscale")
            steps.append(
                WorkflowPipelineStep(
                    step_id="upscale",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_MODE_SPECIFIC,
                        "upscale.upscale_ratio",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="upscale.upscale_ratio",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="inactive",
                )
            )

    def append_detection(*, optional: bool = False) -> None:
        title = _t("pipeline_step_detect")
        if detector_raw.lower() == "none" and import_yolo_labels:
            key = "detector.import_yolo_labels"
            detail = _t("label_import_yolo_labels")
            steps.append(WorkflowPipelineStep(
                step_id="detect", label=title, detail=detail,
                tooltip=_build_tooltip(_t, title, detail, TAB_DETECTION, key),
                target_setting_key=key, target_tab_id=TAB_DETECTION, kind="core",
            ))
            return
        if detector_raw.lower() == "none" or (optional and not import_yolo_labels):
            setting_key = "detector.import_yolo_labels" if optional else "detector.detector"
            steps.append(
                WorkflowPipelineStep(
                    step_id="detect",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_DETECTION,
                        setting_key,
                        extra_note=inactive_note,
                    ),
                    target_setting_key=setting_key,
                    target_tab_id=TAB_DETECTION,
                    kind="inactive",
                )
            )
            return
        extras = []
        if bool(_field(detector_cfg, "use_yolo_obb", False)):
            extras.append("YOLO")
        if bool(_field(detector_cfg, "use_sfx_filter", False)):
            extras.append("SFX")
        if import_yolo_labels:
            extras.append("YOLO-Import")
        detail = detector_raw if not extras else f"{detector_raw} ({'+'.join(extras)})"
        steps.append(
            WorkflowPipelineStep(
                step_id="detect",
                label=title,
                detail=detail,
                tooltip=_build_tooltip(_t, title, detail, TAB_DETECTION, "detector.detector"),
                target_setting_key="detector.detector",
                target_tab_id=TAB_DETECTION,
                kind="core",
            )
        )

    def append_ocr() -> None:
        title = _t("pipeline_step_ocr")
        if detector_raw.lower() == "none" and not import_yolo_labels:
            steps.append(
                WorkflowPipelineStep(
                    step_id="ocr",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        skipped_label,
                        TAB_OCR,
                        "ocr.ocr",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="ocr.ocr",
                    target_tab_id=TAB_OCR,
                    kind="inactive",
                )
            )
            return
        detail = ocr_raw
        if hybrid_ocr and secondary_ocr_raw and secondary_ocr_raw != ocr_raw:
            detail = f"{ocr_raw}+{secondary_ocr_raw}"
        steps.append(
            WorkflowPipelineStep(
                step_id="ocr",
                label=title,
                detail=detail,
                tooltip=_build_tooltip(_t, title, detail, TAB_OCR, "ocr.ocr"),
                target_setting_key="ocr.ocr",
                target_tab_id=TAB_OCR,
                kind="core",
            )
        )

    def append_translation() -> None:
        title = _t("pipeline_step_translate")
        label = _mapped(mappings, "translator", translator_raw)
        is_disabled = translator_raw.lower() == "none"
        steps.append(
            WorkflowPipelineStep(
                step_id="translate",
                label=title,
                detail=label,
                tooltip=_build_tooltip(
                    _t,
                    title,
                    label,
                    TAB_TRANSLATION,
                    "translator.translator",
                    extra_note=_t("pipeline_note_translator_none") if is_disabled else "",
                ),
                target_setting_key="translator.translator",
                target_tab_id=TAB_TRANSLATION,
                kind="warning" if is_disabled else "core",
            )
        )

    def append_inpainting(*, allow_none_white_fill: bool = False) -> None:
        title = _t("pipeline_step_inpaint")
        if ai_renderer_skips_inpaint and not allow_none_white_fill:
            steps.append(
                WorkflowPipelineStep(
                    step_id="inpaint",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        skipped_label,
                        TAB_INPAINTING,
                        "inpainter.inpainter",
                        extra_note=_t("pipeline_note_ai_renderer_skips_inpaint"),
                    ),
                    target_setting_key="inpainter.inpainter",
                    target_tab_id=TAB_INPAINTING,
                    kind="inactive",
                )
            )
            return
        inpainter_lower = inpainter_raw.lower()
        if inpainter_lower in {"none", "original"}:
            if allow_none_white_fill and inpainter_lower == "none":
                white_fill = _t("pipeline_step_white_fill")
                steps.append(
                    WorkflowPipelineStep(
                        step_id="inpaint",
                        label=title,
                        detail=white_fill,
                        tooltip=_build_tooltip(_t, title, white_fill, TAB_INPAINTING, "inpainter.inpainter"),
                        target_setting_key="inpainter.inpainter",
                        target_tab_id=TAB_INPAINTING,
                        kind="core",
                    )
                )
                return
            steps.append(
                WorkflowPipelineStep(
                    step_id="inpaint",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_INPAINTING,
                        "inpainter.inpainter",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="inpainter.inpainter",
                    target_tab_id=TAB_INPAINTING,
                    kind="inactive",
                )
            )
            return
        steps.append(
            WorkflowPipelineStep(
                step_id="inpaint",
                label=title,
                detail=inpainter_raw,
                tooltip=_build_tooltip(_t, title, inpainter_raw, TAB_INPAINTING, "inpainter.inpainter"),
                target_setting_key="inpainter.inpainter",
                target_tab_id=TAB_INPAINTING,
                kind="core",
            )
        )

    def append_rendering() -> None:
        title = _t("pipeline_step_render")
        if renderer_raw.lower() == "none":
            steps.append(
                WorkflowPipelineStep(
                    step_id="render",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_TYPESETTING,
                        "render.renderer",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="render.renderer",
                    target_tab_id=TAB_TYPESETTING,
                    kind="inactive",
                )
            )
            return
        renderer_label = _mapped(mappings, "renderer", renderer_raw)
        extra_note = _t("pipeline_note_ai_renderer_skips_inpaint") if ai_renderer_skips_inpaint else ""
        steps.append(
            WorkflowPipelineStep(
                step_id="render",
                label=title,
                detail=renderer_label,
                tooltip=_build_tooltip(
                    _t,
                    title,
                    renderer_label,
                    TAB_TYPESETTING,
                    "render.renderer",
                    extra_note=extra_note,
                ),
                target_setting_key="render.renderer",
                target_tab_id=TAB_TYPESETTING,
                kind="core",
            )
        )

    def append_revert_upscale() -> None:
        if not upscale_on:
            return
        title = _t("pipeline_step_revert_upscale")
        if revert_upscaling:
            steps.append(
                WorkflowPipelineStep(
                    step_id="revert_upscale",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        "",
                        TAB_MODE_SPECIFIC,
                        "upscale.revert_upscaling",
                        extra_note=_t("pipeline_note_optional_active"),
                    ),
                    target_setting_key="upscale.revert_upscaling",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="extra",
                )
            )
        else:
            steps.append(
                WorkflowPipelineStep(
                    step_id="revert_upscale",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_MODE_SPECIFIC,
                        "upscale.revert_upscaling",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="upscale.revert_upscaling",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="inactive",
                )
            )

    def append_psd_export() -> None:
        title = _t("pipeline_step_export_psd")
        if export_psd:
            detail = _t("pipeline_step_psd_script_only") if psd_script_only else ""
            steps.append(
                WorkflowPipelineStep(
                    step_id="export_psd",
                    label=title,
                    detail=detail,
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        detail,
                        TAB_GENERAL,
                        "cli.export_editable_psd",
                        extra_note=_t("pipeline_note_optional_active"),
                    ),
                    target_setting_key="cli.export_editable_psd",
                    target_tab_id=TAB_GENERAL,
                    kind="extra",
                )
            )
        else:
            steps.append(
                WorkflowPipelineStep(
                    step_id="export_psd",
                    label=title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        title,
                        off_label,
                        TAB_GENERAL,
                        "cli.export_editable_psd",
                        extra_note=inactive_note,
                    ),
                    target_setting_key="cli.export_editable_psd",
                    target_tab_id=TAB_GENERAL,
                    kind="inactive",
                )
            )

    def append_local_json_modifier() -> None:
        title = _t("pipeline_step_local_json_export")
        steps.append(
            WorkflowPipelineStep(
                step_id="local_json_export",
                label=title,
                detail="",
                tooltip=_build_tooltip(
                    _t,
                    title,
                    off_label,
                    TAB_MODE_SPECIFIC,
                    "cli.export_from_local_json",
                    extra_note=inactive_note,
                ),
                target_setting_key="cli.export_from_local_json",
                target_tab_id=TAB_MODE_SPECIFIC,
                kind="inactive",
                group="modifier",
            )
        )

    if mode == "colorize_only":
        append_colorize(required=True)
        append_psd_export()
    elif mode == "upscale_only":
        append_colorize(required=False)
        append_upscale(required=True)
        append_psd_export()
    elif mode == "inpaint_only":
        append_colorize(required=False)
        append_upscale(required=False)
        append_detection()
        append_inpainting()
        append_psd_export()
    elif mode == "translate_json_only":
        read_title = _t("pipeline_step_read_json")
        steps.append(
            WorkflowPipelineStep(
                step_id="read_json",
                label=read_title,
                detail="JSON",
                tooltip=_build_tooltip(_t, read_title, "JSON", TAB_GENERAL, "cli.save_text"),
                target_setting_key="cli.save_text",
                target_tab_id=TAB_GENERAL,
                kind="core",
            )
        )
        append_translation()
        write_title = _t("pipeline_step_write_json")
        steps.append(
            WorkflowPipelineStep(
                step_id="write_json",
                label=write_title,
                detail="JSON",
                tooltip=_build_tooltip(_t, write_title, "JSON", TAB_GENERAL, "cli.save_text"),
                target_setting_key="cli.save_text",
                target_tab_id=TAB_GENERAL,
                kind="core",
            )
        )
    elif mode == "load_text":
        import_title = _t("pipeline_step_import_text")
        steps.append(
            WorkflowPipelineStep(
                step_id="import_text",
                label=import_title,
                detail="TXT / JSON",
                tooltip=_build_tooltip(_t, import_title, "TXT / JSON", TAB_GENERAL, "cli.save_text"),
                target_setting_key="cli.save_text",
                target_tab_id=TAB_GENERAL,
                kind="core",
            )
        )
        append_detection(optional=True)
        append_inpainting()
        append_rendering()
        append_psd_export()
    elif mode == "export_translation":
        if export_from_local_json:
            title = _t("pipeline_step_read_json")
            steps.append(
                WorkflowPipelineStep(
                    step_id="read_local_json",
                    label=title,
                    detail="JSON",
                    tooltip=_build_tooltip(
                        _t, title, "JSON", TAB_MODE_SPECIFIC, "cli.export_from_local_json"
                    ),
                    target_setting_key="cli.export_from_local_json",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="extra",
                )
            )
        else:
            append_colorize(required=False)
            append_upscale(required=False)
            append_detection()
            append_ocr()
            append_translation()
        export_title = _t("pipeline_step_export_translated_txt")
        steps.append(
            WorkflowPipelineStep(
                step_id="export_translated_txt",
                label=export_title,
                detail="TXT",
                tooltip=_build_tooltip(
                    _t, export_title, "TXT", TAB_MODE_SPECIFIC, "cli.export_from_local_json"
                ),
                target_setting_key="cli.export_from_local_json",
                target_tab_id=TAB_MODE_SPECIFIC,
                kind="core",
            )
        )
        if not export_from_local_json:
            append_local_json_modifier()
    elif mode == "export_original":
        if export_from_local_json and save_text:
            title = _t("pipeline_step_read_json")
            steps.append(
                WorkflowPipelineStep(
                    step_id="read_local_json",
                    label=title,
                    detail="JSON",
                    tooltip=_build_tooltip(
                        _t, title, "JSON", TAB_MODE_SPECIFIC, "cli.export_from_local_json"
                    ),
                    target_setting_key="cli.export_from_local_json",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="extra",
                )
            )
            export_title = _t("pipeline_step_export_original_txt")
            steps.append(
                WorkflowPipelineStep(
                    step_id="export_original_txt",
                    label=export_title,
                    detail="TXT",
                    tooltip=_build_tooltip(
                        _t, export_title, "TXT", TAB_MODE_SPECIFIC, "cli.export_from_local_json"
                    ),
                    target_setting_key="cli.export_from_local_json",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="core",
                )
            )
        else:
            append_colorize(required=False)
            append_upscale(required=False)
            append_detection()
            append_ocr()
            if save_text:
                export_title = _t("pipeline_step_export_original_txt")
                steps.append(
                    WorkflowPipelineStep(
                        step_id="export_original_txt",
                        label=export_title,
                        detail="TXT",
                        tooltip=_build_tooltip(
                            _t, export_title, "TXT", TAB_MODE_SPECIFIC, "cli.export_from_local_json"
                        ),
                        target_setting_key="cli.export_from_local_json",
                        target_tab_id=TAB_MODE_SPECIFIC,
                        kind="core",
                    )
                )
            else:
                append_translation()
                append_inpainting()
                append_rendering()
                append_revert_upscale()
                append_psd_export()
            append_local_json_modifier()
    elif mode == "replace_translation":
        append_colorize(required=False)
        append_upscale(required=False)
        append_detection()
        append_ocr()
        append_inpainting(allow_none_white_fill=True)
        if template_alignment:
            paste_title = _t("pipeline_step_paste_translation")
            steps.append(
                WorkflowPipelineStep(
                    step_id="paste_translation",
                    label=paste_title,
                    detail="",
                    tooltip=_build_tooltip(
                        _t,
                        paste_title,
                        "",
                        TAB_MODE_SPECIFIC,
                        "render.enable_template_alignment",
                    ),
                    target_setting_key="render.enable_template_alignment",
                    target_tab_id=TAB_MODE_SPECIFIC,
                    kind="extra",
                )
            )
        else:
            append_rendering()
            append_psd_export()
    else:
        # Normal Translation
        append_colorize(required=False)
        append_upscale(required=False)
        append_detection()
        append_ocr()
        append_translation()
        append_inpainting()
        append_rendering()
        append_revert_upscale()
        append_psd_export()
        concurrent_title = _t("pipeline_step_concurrent")
        steps.append(
            WorkflowPipelineStep(
                step_id="batch_concurrent",
                label=concurrent_title,
                detail="",
                tooltip=_build_tooltip(
                    _t,
                    concurrent_title,
                    "" if batch_concurrent else off_label,
                    TAB_GENERAL,
                    "cli.batch_concurrent",
                    extra_note="" if batch_concurrent else inactive_note,
                ),
                target_setting_key="cli.batch_concurrent",
                target_tab_id=TAB_GENERAL,
                kind="badge" if batch_concurrent else "inactive",
                group="modifier",
            )
        )

    if not overwrite:
        skip_title = _t("pipeline_step_skip_existing")
        steps.append(
            WorkflowPipelineStep(
                step_id="skip_existing",
                label=skip_title,
                detail="",
                tooltip=_build_tooltip(
                    _t,
                    skip_title,
                    "",
                    TAB_GENERAL,
                    "cli.overwrite",
                    extra_note=_t("skip_existing_outputs_tooltip"),
                ),
                target_setting_key="cli.overwrite",
                target_tab_id=TAB_GENERAL,
                kind="badge",
                group="modifier",
            )
        )

    return tuple(steps)
