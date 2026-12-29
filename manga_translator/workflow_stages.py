"""Unified workflow mode definitions and pipeline stage planning.

Provides a single source of truth mapping legacy mutually-exclusive CLI boolean
flags (``template``, ``load_text``, ``detect_only``, ``translate_from_boxes``,
etc.) to canonical ``WorkflowMode`` values, ``PipelineStage`` sets, backend
execution policies, and desktop UI metadata.

This module intentionally has zero Qt dependencies so both backend
(``manga_translator``) and desktop UI (``desktop_qt_ui``) consume the exact
same definitions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, FrozenSet, Mapping, Optional, Tuple


class PipelineStage(str, Enum):
    """Atomic execution stages of the translation pipeline."""

    COLORIZE = "colorize"
    UPSCALE = "upscale"
    DETECT = "detect"
    LOAD_BOXES = "load_boxes"
    OCR = "ocr"
    TEXT_COLOR = "text_color"
    TRANSLATE = "translate"
    MASK_REFINEMENT = "mask_refinement"
    INPAINT = "inpaint"
    RENDER = "render"
    EXPORT_ORIGINAL_TEXT = "export_original_text"
    EXPORT_TRANSLATED_TEXT = "export_translated_text"
    LOAD_EXTERNAL_TEXT = "load_external_text"
    REPLACE_TRANSLATION = "replace_translation"


class WorkflowMode(str, Enum):
    """Canonical preset workflow modes exposed by CLI and Desktop UI."""

    NORMAL = "normal"
    EXPORT_TRANSLATION = "export_translation"
    EXPORT_ORIGINAL = "export_original"
    TRANSLATE_JSON_ONLY = "translate_json_only"
    LOAD_TEXT = "load_text"
    COLORIZE_ONLY = "colorize_only"
    UPSCALE_ONLY = "upscale_only"
    INPAINT_ONLY = "inpaint_only"
    REPLACE_TRANSLATION = "replace_translation"
    DETECT_ONLY = "detect_only"
    TRANSLATE_FROM_BOXES = "translate_from_boxes"


@dataclass(frozen=True)
class WorkflowSpec:
    """Static definition of one workflow preset."""

    mode: WorkflowMode
    ui_index: int
    cli_flag: Optional[str]
    stages: FrozenSet[PipelineStage]
    label_key: str
    start_button_key: str
    tip_key: str
    local_json_tip_key: Optional[str] = None
    concurrent_block_label: Optional[str] = None
    supports_concurrent: bool = False
    supports_hq_batch: bool = False
    force_single_batch: bool = False
    prompt_open_in_editor: bool = False
    context_eligible_on_skip: bool = False
    skip_translation_and_render: bool = False

    def resolve_tip_key(self, *, export_from_local_json: bool = False) -> str:
        if export_from_local_json and self.local_json_tip_key:
            return self.local_json_tip_key
        return self.tip_key


_STANDARD_TRANSLATE_STAGES: FrozenSet[PipelineStage] = frozenset(
    {
        PipelineStage.COLORIZE,
        PipelineStage.UPSCALE,
        PipelineStage.DETECT,
        PipelineStage.OCR,
        PipelineStage.TEXT_COLOR,
        PipelineStage.TRANSLATE,
        PipelineStage.MASK_REFINEMENT,
        PipelineStage.INPAINT,
        PipelineStage.RENDER,
    }
)


# Ordered strictly by Desktop UI dropdown index (0..10).
WORKFLOW_SPECS: Tuple[WorkflowSpec, ...] = (
    WorkflowSpec(
        mode=WorkflowMode.NORMAL,
        ui_index=0,
        cli_flag=None,
        stages=_STANDARD_TRANSLATE_STAGES,
        label_key="Normal Translation",
        start_button_key="Start Translation",
        tip_key="Tip: Standard translation pipeline with detection, OCR, translation and rendering",
        supports_concurrent=True,
        supports_hq_batch=True,
        prompt_open_in_editor=True,
        context_eligible_on_skip=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.EXPORT_TRANSLATION,
        ui_index=1,
        cli_flag="generate_and_export",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.DETECT,
                PipelineStage.OCR,
                PipelineStage.TEXT_COLOR,
                PipelineStage.TRANSLATE,
                PipelineStage.EXPORT_TRANSLATED_TEXT,
            }
        ),
        label_key="Export Translation",
        start_button_key="Export Translation",
        tip_key="Tip: After exporting, check manga_translator_work/translations/ for imagename_translated.txt files",
        local_json_tip_key="Tip: Reads existing local JSON and exports translated text only; no detection, OCR, API translation, or JSON write-back",
        concurrent_block_label="export translation",
        supports_hq_batch=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.EXPORT_ORIGINAL,
        ui_index=2,
        cli_flag="template",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.DETECT,
                PipelineStage.OCR,
                PipelineStage.TEXT_COLOR,
                PipelineStage.EXPORT_ORIGINAL_TEXT,
            }
        ),
        label_key="Export Original Text",
        start_button_key="Generate Original Text Template",
        tip_key="Tip: After exporting, manually translate imagename_original.txt in manga_translator_work/originals/, then use 'Import Translation and Render' mode",
        local_json_tip_key="Tip: Reads existing local JSON and exports original text only; no detection, OCR, API translation, or JSON write-back",
        concurrent_block_label="export original text",
        force_single_batch=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.TRANSLATE_JSON_ONLY,
        ui_index=3,
        cli_flag="translate_json_only",
        stages=frozenset({PipelineStage.TRANSLATE}),
        label_key="Translate JSON Only",
        start_button_key="Start JSON Translation",
        tip_key="Tip: Requires existing JSON data. The app reads original text from JSON, translates it, writes results back to JSON, and deletes imagename_original.txt after success",
        concurrent_block_label="translate JSON only",
    ),
    WorkflowSpec(
        mode=WorkflowMode.LOAD_TEXT,
        ui_index=4,
        cli_flag="load_text",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.LOAD_EXTERNAL_TEXT,
                PipelineStage.MASK_REFINEMENT,
                PipelineStage.INPAINT,
                PipelineStage.RENDER,
            }
        ),
        label_key="Import Translation and Render",
        start_button_key="Import Translation and Render",
        tip_key="Tip: Will read TXT files from manga_translator_work/originals/ or translations/ and render (prioritize _original.txt)",
        concurrent_block_label="load translation",
        prompt_open_in_editor=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.COLORIZE_ONLY,
        ui_index=5,
        cli_flag="colorize_only",
        stages=frozenset({PipelineStage.COLORIZE}),
        label_key="Colorize Only",
        start_button_key="Start Colorizing",
        tip_key="Tip: Only colorize images, no detection, OCR, translation or rendering",
        concurrent_block_label="colorize only",
        supports_hq_batch=True,
        skip_translation_and_render=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.UPSCALE_ONLY,
        ui_index=6,
        cli_flag="upscale_only",
        stages=frozenset({PipelineStage.COLORIZE, PipelineStage.UPSCALE}),
        label_key="Upscale Only",
        start_button_key="Start Upscaling",
        tip_key="Tip: Only upscale images, no detection, OCR, translation or rendering",
        concurrent_block_label="upscale only",
        supports_hq_batch=True,
        skip_translation_and_render=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.INPAINT_ONLY,
        ui_index=7,
        cli_flag="inpaint_only",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.DETECT,
                PipelineStage.MASK_REFINEMENT,
                PipelineStage.INPAINT,
            }
        ),
        label_key="Inpaint Only",
        start_button_key="Start Inpainting",
        tip_key="Tip: Detect text regions and inpaint to output clean images, no translation or rendering",
        concurrent_block_label="inpaint only",
        supports_hq_batch=True,
        skip_translation_and_render=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.REPLACE_TRANSLATION,
        ui_index=8,
        cli_flag="replace_translation",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.DETECT,
                PipelineStage.OCR,
                PipelineStage.TEXT_COLOR,
                PipelineStage.REPLACE_TRANSLATION,
                PipelineStage.MASK_REFINEMENT,
                PipelineStage.INPAINT,
                PipelineStage.RENDER,
            }
        ),
        label_key="Replace Translation",
        start_button_key="Start Replace Translation",
        tip_key="Tip: Place translated images in manga_translator_work/translated_images with matching filenames. The app extracts translated text, matches regions on raw images, inpaints originals, and renders translated text.",
        concurrent_block_label="replace translation",
        prompt_open_in_editor=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.DETECT_ONLY,
        ui_index=9,
        cli_flag="detect_only",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.DETECT,
            }
        ),
        label_key="Detect Only",
        start_button_key="Start Detection",
        tip_key="Tip: Only detect text boxes and save them to JSON without OCR, translation, inpainting or rendering. Review/edit boxes in Editor, then run 'Translate from Existing Boxes'.",
        concurrent_block_label="detect only",
        force_single_batch=True,
        prompt_open_in_editor=True,
        skip_translation_and_render=True,
    ),
    WorkflowSpec(
        mode=WorkflowMode.TRANSLATE_FROM_BOXES,
        ui_index=10,
        cli_flag="translate_from_boxes",
        stages=frozenset(
            {
                PipelineStage.COLORIZE,
                PipelineStage.UPSCALE,
                PipelineStage.LOAD_BOXES,
                PipelineStage.OCR,
                PipelineStage.TEXT_COLOR,
                PipelineStage.TRANSLATE,
                PipelineStage.MASK_REFINEMENT,
                PipelineStage.INPAINT,
                PipelineStage.RENDER,
            }
        ),
        label_key="Translate from Existing Boxes",
        start_button_key="Start Translation from Boxes",
        tip_key="Tip: Reads saved text boxes from existing JSON (skipping detection) and runs OCR, translation, inpainting and rendering.",
        concurrent_block_label="translate from boxes",
        supports_hq_batch=True,
        prompt_open_in_editor=True,
        context_eligible_on_skip=True,
    ),
)

WORKFLOW_SPEC_BY_MODE: Mapping[WorkflowMode, WorkflowSpec] = {
    spec.mode: spec for spec in WORKFLOW_SPECS
}
WORKFLOW_SPEC_BY_INDEX: Mapping[int, WorkflowSpec] = {
    spec.ui_index: spec for spec in WORKFLOW_SPECS
}
WORKFLOW_CLI_FLAGS: Tuple[str, ...] = tuple(
    spec.cli_flag for spec in WORKFLOW_SPECS if spec.cli_flag is not None
)

# Canonical resolution priority when multiple legacy boolean flags are set at once.
# Matches Desktop UI dropdown priority (highest index wins, NORMAL fallback).
_MODE_RESOLUTION_ORDER: Tuple[WorkflowSpec, ...] = tuple(
    spec for spec in reversed(WORKFLOW_SPECS) if spec.cli_flag is not None
)


@dataclass(frozen=True)
class WorkflowPlan:
    """Resolved execution plan for a specific runtime config or translator."""

    mode: WorkflowMode
    spec: WorkflowSpec
    stages: FrozenSet[PipelineStage]
    template_export_only: bool
    local_json_export: bool
    supports_concurrent: bool
    supports_hq_batch: bool
    force_single_batch: bool
    active_concurrent_block_labels: Tuple[str, ...]

    def has_stage(self, stage: PipelineStage) -> bool:
        return stage in self.stages

    @property
    def required_api_sections(self) -> FrozenSet[str]:
        """Return API validation sections active for this workflow's stages."""
        sections = set()
        if self.has_stage(PipelineStage.TRANSLATE):
            sections.add("translation")
        if self.has_stage(PipelineStage.OCR):
            sections.add("ocr")
        if self.has_stage(PipelineStage.COLORIZE):
            sections.add("color")
        if self.has_stage(PipelineStage.RENDER):
            sections.add("render")
        return frozenset(sections)

    @property
    def prompt_open_in_editor(self) -> bool:
        return self.spec.prompt_open_in_editor

    @property
    def context_eligible_on_skip(self) -> bool:
        return self.spec.context_eligible_on_skip

    @property
    def skip_translation_and_render(self) -> bool:
        return self.spec.skip_translation_and_render

    @property
    def tip_key(self) -> str:
        if self.local_json_export and self.spec.local_json_tip_key:
            return self.spec.local_json_tip_key
        return self.spec.tip_key


def _extract_cli_source(source: Any) -> Any:
    """Unwrap an AppSettings/config dict to its ``cli`` section when present."""
    if source is None:
        return None
    if isinstance(source, Mapping):
        if "cli" in source and isinstance(source["cli"], Mapping):
            return source["cli"]
        return source
    cli_attr = getattr(source, "cli", None)
    if cli_attr is not None:
        return cli_attr
    return source


def _read_flag(cli_source: Any, name: str, default: bool = False) -> bool:
    if cli_source is None:
        return default
    if isinstance(cli_source, Mapping):
        return bool(cli_source.get(name, default))
    return bool(getattr(cli_source, name, default))


def get_workflow_spec(mode_or_index: WorkflowMode | int) -> WorkflowSpec:
    """Return the ``WorkflowSpec`` for a ``WorkflowMode`` or UI dropdown index."""
    if isinstance(mode_or_index, WorkflowMode):
        return WORKFLOW_SPEC_BY_MODE[mode_or_index]
    return WORKFLOW_SPEC_BY_INDEX.get(int(mode_or_index), WORKFLOW_SPEC_BY_MODE[WorkflowMode.NORMAL])


def resolve_workflow_mode(source: Any) -> WorkflowMode:
    """Resolve the active ``WorkflowMode`` from a config, cli dict, or translator."""
    if isinstance(source, WorkflowMode):
        return source
    if isinstance(source, WorkflowSpec):
        return source.mode
    if isinstance(source, WorkflowPlan):
        return source.mode

    cli_source = _extract_cli_source(source)
    for spec in _MODE_RESOLUTION_ORDER:
        if spec.cli_flag and _read_flag(cli_source, spec.cli_flag, False):
            return spec.mode
    return WorkflowMode.NORMAL


def resolve_workflow_plan(source: Any) -> WorkflowPlan:
    """Resolve the complete ``WorkflowPlan`` (mode, stage set, routing policies)."""
    if isinstance(source, WorkflowPlan):
        return source

    cli_source = _extract_cli_source(source)
    mode = resolve_workflow_mode(cli_source)
    spec = WORKFLOW_SPEC_BY_MODE[mode]

    save_text = _read_flag(cli_source, "save_text", False)
    export_from_local_json = _read_flag(cli_source, "export_from_local_json", False)
    template_flag = _read_flag(cli_source, "template", False)
    generate_and_export_flag = _read_flag(cli_source, "generate_and_export", False)

    template_export_only = bool(template_flag and save_text)
    local_json_export = bool(
        export_from_local_json and (generate_and_export_flag or template_export_only)
    )

    if local_json_export:
        stages: FrozenSet[PipelineStage] = frozenset(
            {
                PipelineStage.EXPORT_TRANSLATED_TEXT
                if generate_and_export_flag
                else PipelineStage.EXPORT_ORIGINAL_TEXT
            }
        )
    elif mode is WorkflowMode.EXPORT_ORIGINAL and not save_text:
        # Legacy CLI compatibility: template=True without save_text runs the
        # standard translation/rendering stages while still disabling HQ mode.
        stages = _STANDARD_TRANSLATE_STAGES
    else:
        stages = spec.stages

    # Compute concurrent-pipeline compatibility across all active flags so
    # multi-flag CLI invocations remain guarded identically to legacy checks.
    block_labels = []
    for candidate in (
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.LOAD_TEXT],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.TRANSLATE_JSON_ONLY],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.EXPORT_ORIGINAL],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.EXPORT_TRANSLATION],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.COLORIZE_ONLY],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.UPSCALE_ONLY],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.INPAINT_ONLY],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.DETECT_ONLY],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.TRANSLATE_FROM_BOXES],
        WORKFLOW_SPEC_BY_MODE[WorkflowMode.REPLACE_TRANSLATION],
    ):
        if candidate.mode is WorkflowMode.EXPORT_ORIGINAL:
            active = template_export_only
        else:
            active = bool(candidate.cli_flag and _read_flag(cli_source, candidate.cli_flag, False))
        if active and candidate.concurrent_block_label:
            block_labels.append(candidate.concurrent_block_label)

    supports_concurrent = len(block_labels) == 0

    hq_blocked = (
        _read_flag(cli_source, "load_text", False)
        or template_flag
        or _read_flag(cli_source, "translate_json_only", False)
        or _read_flag(cli_source, "detect_only", False)
        or _read_flag(cli_source, "replace_translation", False)
    )
    supports_hq_batch = not hq_blocked

    force_single_batch = bool(
        template_export_only or _read_flag(cli_source, "detect_only", False)
    )

    return WorkflowPlan(
        mode=mode,
        spec=spec,
        stages=stages,
        template_export_only=template_export_only,
        local_json_export=local_json_export,
        supports_concurrent=supports_concurrent,
        supports_hq_batch=supports_hq_batch,
        force_single_batch=force_single_batch,
        active_concurrent_block_labels=tuple(block_labels),
    )


def apply_workflow_mode_to_cli(
    cli_target: Any,
    mode_or_index: WorkflowMode | int,
) -> WorkflowSpec:
    """Apply a workflow preset onto a ``CliConfig`` object or ``cli`` dict.

    Clears all legacy mutually-exclusive mode booleans and activates the
    selected preset's flag (if any).
    """
    spec = get_workflow_spec(mode_or_index)
    target = _extract_cli_source(cli_target)
    if target is None:
        return spec

    if isinstance(target, dict):
        for flag in WORKFLOW_CLI_FLAGS:
            target[flag] = False
        if spec.cli_flag is not None:
            target[spec.cli_flag] = True
    else:
        for flag in WORKFLOW_CLI_FLAGS:
            if hasattr(target, flag):
                setattr(target, flag, False)
        if spec.cli_flag is not None and hasattr(target, spec.cli_flag):
            setattr(target, spec.cli_flag, True)
    return spec
