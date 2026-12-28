---
title: Translate from Existing Boxes
description: Load saved text boxes from project JSON (skipping detection) and run OCR, text color extraction, translation, mask refinement, inpainting, and rendering
pageId: workflows.translate-from-boxes
lang: en-US
outline: [2, 4]
lastUpdated: true
---

# Translate from Existing Boxes

Use Translate from Existing Boxes after running [Detect Only](./detect-only.md) and reviewing text boxes in the editor (or after drawing and saving text boxes manually in the editor) when you want OCR, text color extraction, translation, inpainting, and typesetting to run strictly on those saved boxes. It skips text detection, loads the reviewed boxes from project JSON, and runs the rest of the full translation pipeline.

In addition to batch-running it from the translation page dropdown, you can trigger it directly from the editor toolbar’s **“Resume Translation”** dropdown for the current page or all “Detected” pages in the editor list (see [Editor Toolbar and Menus](../desktop/editor/toolbar-and-menus.md)). For all eleven workflows, see [Workflow Matrix](../reference/workflow-matrix.md) and [Output Directory and Workflow](../desktop/translation/output-directory-and-workflow.md).

## When to use it

- Inputs and prerequisites: main input images, each with an existing project JSON (`manga_translator_work/json/<stem>_translations.json`, falling back to legacy `<image-dir>/<stem>_translations.json`). Missing JSON fails that image explicitly and never falls back to detection.
- Stages executed: conditional colorize → conditional upscale → load saved boxes and cached masks → OCR → text color extraction → translation → mask refinement → inpainting → typesetting/rendering.
- Stages skipped: text detection (`DETECT`). Cached raw stroke masks, bubble masks, and detected panels stored during detection are reused after aligning dimensions; newly drawn or expanded custom boxes automatically receive mask seeds.
- Output files: main output image, inpainted image (after inpainting runs), and updated project JSON. When resuming from a `detect_only: true` draft, the backend writes the project JSON back unconditionally (even if `cli.save_text=false`) so the `detect_only` flag is cleared and the page status transitions to “Translated”.
- Workflow field: combo index 10 writes `cli.translate_from_boxes=true` at runtime; GUI switching keeps all ten workflow booleans mutually exclusive.

## Run this workflow

### Option 1: Batch run on the Translation page

1. Open the translation page and choose “Translate from Existing Boxes” in the “Translation Workflow Mode:” combo box.
2. The page title becomes “Translate from Existing Boxes” and the subtitle shows: “Tip: Reads saved text boxes from existing JSON (skipping detection) and runs OCR, translation, inpainting and rendering.”
3. The start button becomes “Start Translation from Boxes”; add the reviewed images or folders and click it to start.
4. When finished, a dialog offers to open the results in the editor.

### Option 2: One-click “Resume Translation” on the Editor toolbar

After reviewing boxes in the editor, you do not need to switch back to the translation page. Click the top-bar **“Resume Translation”** dropdown directly:

- **Translate Current Page from Boxes**: requires at least one text box on the current page (shows an info toast if none exist), automatically saves any unsaved box edits (or writes a new JSON if the page had none yet), and runs Translate from Existing Boxes on the current page with `force_overwrite=true`.
- **Translate All Detected Pages (N)**: saves unsaved edits on the current page if any, collects every page with blue “Detected” status in the editor file list, and runs Translate from Existing Boxes across them in order with `force_overwrite=true`.

While running, the toolbar button disables and shows “Translating...”, without altering the main page’s selected workflow mode. When finished, the editor hot-reloads the resumed page(s), updates the file-list status dot from blue “Detected” to green “Translated”, and shows a completion toast.

## Processing order

### Stages and outputs

```mermaid
flowchart LR
    Input["Main input image + existing project JSON"] --> Pre["Conditional: colorize -> upscale"]
    Pre --> Load["Load JSON boxes and cached masks/bubbles (skip detection)"]
    Load --> OCR["OCR and text color extraction"]
    OCR --> Trans["Translation (supports HQ batching)"]
    Trans --> Mask["Mask refinement (reuse caches + seed custom boxes)"]
    Mask --> Inpaint["Inpainting"]
    Inpaint --> Render["Typesetting and rendering"]
    Render --> Out["Main output image + inpainted image + updated JSON (clears detect_only)"]
    Load -. "skipped" .-> Skip["Text detection"]
```

- When boxes were resized in the editor, the backend refines line counts after OCR while preserving sensible font-size bounds; default global fonts on empty detect-only drafts do not lock per-region fonts.
- Cached bubble masks and panel boxes are resized/aligned to the active working image dimensions so coordinates stay accurate with conditional colorization or upscaling.
- Like Normal Translation, this mode supports HQ batching (`supports_hq_batch=true`) and skipped-page context continuity (`context_eligible_on_skip=true`).

### Concurrency and mutual exclusion

- `batch_concurrent` is incompatible: both the desktop controller and backend force non-concurrent execution.
- When multiple legacy workflow flags are set at once, `translate_from_boxes` has the highest resolution priority (index 10) in `resolve_workflow_mode()`; GUI switching always keeps all ten flags mutually exclusive.

## Inputs, outputs, and limitations

- Missing project JSON: running from the translation page on an image without a project JSON raises a file-not-found error (recorded as a per-file failure when `ignore_errors` is enabled) and never falls back to detection.
- `cli.overwrite=false`: from the translation page, existing main output images are skipped; from the editor toolbar’s “Resume Translation”, `force_overwrite=true` is passed so the resumed page updates immediately.
- If conditional colorization or upscaling was enabled during Detect Only, keep matching preprocessing settings when running Translate from Existing Boxes so working-image dimensions match the saved boxes.
- This mode skips the detector model, while still incurring model, VRAM, and API costs for OCR, translation, inpainting, and rendering.

## Read next {#related-pages}

- Previous step: [Detect Only](./detect-only.md)
- Editor trigger and status: [Editor Toolbar and Menus](../desktop/editor/toolbar-and-menus.md) · [Editor Layout and File List](../desktop/editor/layout-and-file-list.md)
- Other workflows: [Normal Translation](./normal.md) · [Import Translation and Render](./import-translation-and-render.md) · [Translate JSON Only](./translate-json-only.md) · [Inpaint Only](./inpaint-only.md)
- Reference index: [Workflow Matrix](../reference/workflow-matrix.md) · [Output Directory and Workflow](../desktop/translation/output-directory-and-workflow.md) · [Mode-Specific Workflows and Template Alignment](../desktop/settings/mode-specific.md)
