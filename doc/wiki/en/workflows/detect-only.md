---
title: Detect Only
description: Run text-box detection only and save boxes to project JSON, skipping OCR, translation, inpainting, and rendering so boxes can be reviewed in the editor first
pageId: workflows.detect-only
lang: en-US
outline: [2, 4]
lastUpdated: true
---

# Detect Only

Use the Detect Only workflow when you want to detect text regions across a batch first, review and edit the boxes in the editor (removing false-positive SFX boxes, drawing missed bubbles, or fixing merged regions), and only then spend OCR and translation API quota. It runs conditional colorization, conditional upscaling, text detection, and text-line merging, writes the detected boxes and mask caches to project JSON, and skips OCR, translation, mask refinement, inpainting, and rendering.

After reviewing boxes, you can either click “Resume Translation” directly on the editor toolbar or switch to [Translate from Existing Boxes](./translate-from-boxes.md) on the translation page. For all eleven workflows, see [Output Directory and Workflow](../desktop/translation/output-directory-and-workflow.md) and [Workflow Matrix](../reference/workflow-matrix.md); for high-visibility review boxes in the editor, see [Display, Compare, and Arrange](../desktop/editor/display-compare-and-arrange.md), and for the one-click toolbar trigger, see [Editor Toolbar and Menus](../desktop/editor/toolbar-and-menus.md).

## When to use it

- Inputs: main input images (same file-discovery rules as normal translation); no project JSON, TXT, or paired-image sidecar is required.
- Stages executed: conditional colorize (when `colorizer.colorizer != none`) → conditional upscale (when `upscale.upscale_ratio` is set) → detection → text-line merge → save project JSON.
- Stages skipped: OCR, text color extraction, translation, mask refinement, inpainting, typesetting/rendering, and main output image writes.
- API validation: the backend validates API credentials strictly by the stages active in the workflow, so Detect Only requires no translation, OCR, or rendering API keys unless an AI colorizer is selected.
- Output files: a per-image project JSON (`manga_translator_work/json/<stem>_translations.json`) marked with `detect_only: true` and `skip_font_scaling: false`, storing detected boxes plus cached raw detection masks (and native bubble masks / panel boxes when provided by the detector), plus an editor base image when conditional colorization or upscaling is active. It writes no main output image and no refined editor mask (so opening the page in the editor does not trigger automatic inpainting).
- Workflow field: combo index 9 writes `cli.detect_only=true` at runtime; GUI switching keeps all ten workflow booleans mutually exclusive.

## Run this workflow

### Select the Detect Only workflow

1. Open the translation page and choose “Detect Only” in the “Translation Workflow Mode:” combo box.
2. The page title becomes “Detect Only” and the subtitle shows: “Tip: Only detect text boxes and save them to JSON without OCR, translation, inpainting or rendering. Review/edit boxes in Editor, then run 'Translate from Existing Boxes'.”
3. The start button becomes “Start Detection”; add files or folders and click it to run.
4. When finished, a prompt asks “Detection completed, N files saved. Open results in editor to review boxes?”; choosing Yes opens the editor directly for box review.

In both the translation page and editor file lists, detect-only drafts display a blue **“Detected”** status dot, distinct from green “Translated” and gray “Untranslated”. While viewing a “Detected” page in the editor, unselected text boxes automatically switch to high-visibility solid accent outlines (with a warm-orange outer locator ring for tiny boxes) so small or missed boxes stand out clearly.

## Processing order

### Stages and outputs

```mermaid
flowchart LR
    Input["Main input images"] --> Pre["Conditional: colorize -> upscale"]
    Pre --> Detect["Detection"]
    Detect --> HasLine{"Text lines detected?"}
    HasLine -->|no| Empty["Save detect_only JSON with empty regions"]
    HasLine -->|yes| Merge["Fill placeholder text and merge text lines"]
    Merge --> Clean["Clear placeholder text and emit region boxes"]
    Clean --> Save["Write project JSON (detect_only=true + cached detection masks)"]
    Save -. "skipped" .-> Skip["OCR / text color / translation / mask refinement / inpainting / rendering / main image"]
```

- When no text lines are detected, the workflow still saves a `detect_only: true` project JSON with an empty `regions` list instead of aborting with an error.
- Placeholder text is filled temporarily so text-line merging behaves identically to normal runs, then cleared before saving; `skip_font_scaling` is kept `false` so subsequent translation lays out text freshly for the real translation.
- Raw detection stroke masks (plus native bubble masks and detected panels from detectors such as `koharu_layout_highres`) are encoded into separate cache fields for [Translate from Existing Boxes](./translate-from-boxes.md) to reuse rather than writing an editor refined mask.

### Concurrency, batch size, and mutual exclusion

- `batch_concurrent` is incompatible: both the desktop controller and backend force non-concurrent execution.
- Single-item batching: the backend forces `force_single_batch=true` (`batch_size=1`) and disables HQ batching so each page's detection and JSON write complete cleanly.
- Batch management isolation: batch-management operations scoped to translated pages automatically exclude `detect_only: true` drafts.

## Inputs, outputs, and limitations

- `cli.overwrite=false`: before starting, the backend checks whether a project JSON already exists for each image and skips images that already have one, preserving existing boxes or translations.
- Saving box geometry edits on a “Detected” page in the editor preserves `detect_only: true`; the flag is cleared (turning the page into “Translated”) once you save mask edits or complete translation via “Translate from Existing Boxes” / “Resume Translation”.
- This mode incurs only detection (and optional conditional colorize/upscale) model and VRAM cost; OCR, translation API, inpainting, and rendering incur no cost.

## Read next {#related-pages}

- Next step: [Translate from Existing Boxes](./translate-from-boxes.md) · [Editor Toolbar and Menus (Resume Translation)](../desktop/editor/toolbar-and-menus.md) · [Editor Layout and File List (Detected status)](../desktop/editor/layout-and-file-list.md)
- Other workflows: [Normal Translation](./normal.md) · [Inpaint Only](./inpaint-only.md) · [Export Original Text](./export-original.md) · [Export Translation](./export-translation.md) · [Translate JSON Only](./translate-json-only.md) · [Import Translation and Render](./import-translation-and-render.md)
- Reference index: [Workflow Matrix](../reference/workflow-matrix.md) · [Output Directory and Workflow](../desktop/translation/output-directory-and-workflow.md) · [Mode-Specific Workflows and Template Alignment](../desktop/settings/mode-specific.md)
