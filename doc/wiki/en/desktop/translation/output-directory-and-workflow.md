---
title: Output Directory and Workflow
description: Configure the translation output location and choose one of the nine desktop translation workspace workflows
pageId: desktop.translation.output-directory-and-workflow
lang: en-US
outline: [2, 4]
lastUpdated: true
---

# Output Directory and Workflow

In the “Translation Task” card on the translation page, you can set the main output directory and choose the processing mode. This guide focuses on the output-path controls, the nine workflows, and their effect on outputs and processing stages. Adding inputs and list states are in [File List and Input](./file-list-and-input.md); start, progress, and stop states are in [Progress, Stop, and Task State](./progress-stop-and-task-state.md).

## What this part handles

This guide covers:

- Entering, browsing, and opening the output directory.
- The nine options of the “Translation Workflow Mode:” combo box, and the button and hint text after switching.
- Input discovery, output files, processing stages, skipped stages, and mutual-exclusion limits for each mode.

It does not define the parameter algorithms of detectors, OCR, translators, inpainting, or renderers, nor does it treat workflow selection as translator or API candidate-slot switching. Setting multiple workflow fields manually is not a GUI-supported combination.

## Use it on the Translation page

### Setting the output directory

1. Type a path in the input next to “Output Directory:”, or drag an output folder into the input. The placeholder text is “Select or drag output folder...”.
2. Click “Browse...” to open the directory-selection action and choose a target folder.
3. Click “Open” to ask the system to open the selected output directory.
4. After choosing files, select the processing mode in “Translation Workflow Mode:” and click that mode’s start button.

In the source, the output input and the Browse/Open buttons connect to the controller’s directory-selection and open actions. This static review did not launch the GUI, so the actual dialog text when a directory does not exist, is not writable, or fails to open still needs a runtime check. The output directory does not replace the per-image work directory; JSON, TXT, and inpainted images still follow the input image’s work-directory rules.

### Choosing a workflow

When the combo box changes, the GUI first clears the eight mutually exclusive CLI workflow fields, then sets only the field for the selected mode and saves the configuration. Switching also updates the title, description text, and start button; it never starts a task automatically.

After a selection, the title shows the current mode and the subtitle shows the matching hint. For example, Export Translation hints to check `manga_translator_work/translations/`, and Import Translation and Render hints to read TXT from `manga_translator_work/originals/` or `translations/`, preferring `_original.txt`. These paths are program-displayed hints and work-directory names, not private user paths.

### Preview steps and skip existing outputs

The pipeline follows the current workflow and settings. Select a step to open its setting. Amber indicates active extras, dashed outlines indicate inactive or skipped steps, and red flags missing configuration.

![Workflow preview in the Chinese UI](/images/desktop/workflow-preview.png)

“Skip existing outputs” reverses the overwrite setting. Incremental processing checks whether an image can be decoded and preserves files that are locked or inaccessible. An explicit output format requires a matching filename. With no format selected, an alternate extension qualifies only if the candidate is unique and the output directory’s `translation_map.json` confirms the source. If another page owns the filename, the app keeps the source extension and adds a number if needed. Case sensitivity follows the output filesystem. Skipped pages split translation batches at each gap. Overwriting an existing image still requires permission to write to that file.

### Projects, translated images and manual edits

When project JSON is enabled, the app saves the project before publishing its image. If the existing image lacks a matching project, incremental translation keeps it and shows a notice. A failed import leaves the previous image intact. Direct paste in Replace Translation mode does not create project JSON.

- **Same stem, different extensions.** If `page.jpg` and `page.png` share a directory, existing projects and text files with a known owner can stay where they are. New conflicting files use the full source filename under `manga_translator_work`, in `json/by_filename`, `originals/by_filename` and `translations/by_filename`, respectively. Back up these files separately before downgrading. An older version may only read the old paths. Check your edits in a separate folder with the selected image and copies of its matching project and text.
- **Legacy files with no recorded owner.** Back up the project and edited text files. Confirm which image they belong to before copying them into the directories above. For `page.jpg`, use `page.jpg_translations.json`, `page.jpg_original.txt` and `page.jpg_translated.txt`. Keep the text extension configured in your template. Check for existing edits before copying.
- **Check the page key.** Copying the file leaves the top-level JSON key unchanged. If you have verified that a single-page copy belongs to `page.jpg` but its key is unrelated, such as `chapter.v1`, rename that key to `page.jpg` in the copy. Keep its regions and corrections intact. In a shared project, verify each page and avoid replacing existing keys.
- **Shared projects.** Original and translated text exports select the current image and use a separate output for each page. Exporting a multi-page project without a source image fails and leaves existing text untouched. Saving in the editor preserves other pages. A directory import reports a project as skipped if it cannot match the project to a single local source. Select the images for a page-specific import.
- **Output conflicts.** If another job saves a different page to the planned path first, the current save reports a conflict. Refresh the list and retry. A translated image link must point to the same output directory. The app refuses to write through file links for automatically selected projects or clean bases, even within that directory.
- **Source records.** The editor can reuse a different existing image name from project history only if `translation_map.json` in the output directory confirms ownership. If the map is locked or unreadable, export stops. Release the lock, restore read access or choose another accessible output directory. Keep the existing map.
- **Clean bases for replacement translations.** If the clean base cannot be saved after rendering, the log shows a warning. A `.mt-inpaint-stale` marker in the work directory prevents reuse of the old base. The editor and Photoshop export both ignore a stale base. The editor or batch process clears the marker after successfully saving a complete new base.
- **Interrupted saves.** If a `.mt-pending` file remains beside the project, wait for all jobs to stop. Back up the marker, project and translated image. For normal translation, enable **Editable Image** (`cli.save_text`) and overwrite. Regenerate the page using the original output folder, filename and format. Verify that `.mt-pending` has disappeared. Overwriting just the image or changing the output location leaves the project unconfirmed. Saving a different page in a shared project cannot clear the marker, even when both saves produce identical project content. Recovery saves the previous project contents as `.mt-recovered-*.bak`. Automatic recovery of damaged backups is limited to single-page projects with a confirmed owner. Check a shared project manually if an older marker cannot identify the interrupted page.
- **Import and render.** This mode needs a readable project before it can render a page. After an interrupted save, follow the manual checks below before importing again. Overwrite alone cannot bypass a pending marker.
- **Manual checks.** Work on a copy. New markers begin with a `mt-pending-v2` line that identifies the source page and target image. A `mt-pending-v1` header identifies only the source page. Verify the original output location before recovering an older project. Remove that whole line from the copy to get the previous project bytes. An empty remainder means there was no previous project. Older markers store the previous content without this header. On POSIX systems, if syncing a recovery backup fails, check that you have read access to the project directory. Only restore the backup and move the marker out of the project directory after verifying that the backup matches the translated image.
- **Before downgrading.** Wait for all jobs and saves to finish, then look for `.mt-pending` files beside your projects. Older versions ignore these markers and may open an unfinished project alongside an older image. Complete the recovery above in the current version first. If you already edited the project in an older version, save separate copies of your project and text. During recovery, if the current project differs from both the checkpoint and the incoming data, the app saves it as `.mt-unconfirmed-*.bak` before replacing it. If the backup fails, the save stops. Compare the copies and merge your corrections manually.
- **Blank pages.** An export for a page without source text may contain just the template header and footer. A zero-byte export needs its adjacent `.mt-empty` marker. Moving the marker makes the next incremental job regenerate the empty export. Import checks the current project page. If OCR has since found text, export the page again before importing.
- **Custom templates.** When you set `MANGA_TEMPLATE_PATH`, export, incremental checks and import use the same template and filename extension. Relative paths start at the application directory.

Selecting both `A/Vol` and `B/Vol` produces separate `A_Vol` and `B_Vol` directories. Keep the same selection when resuming. If the calculated destination is the source directory itself, the result goes under `manga_translator_work/result` to protect the original.

## How the task runs

### Normal output chain

Normal Translation conditionally runs colorization and upscaling, then proceeds through detection, OCR, text-line merging, translation, mask refinement, inpainting, and rendering. When there are no detection boxes or OCR text, the core may return the input image or the upscaled image early. Normal Translation is the only mode that may enter the `batch_concurrent` pipeline.

```mermaid
flowchart LR
    Input["Main input image"] --> Pre["Conditional: colorize -> upscale"]
    Pre --> Detect["Detect"] --> OCR["OCR"] --> Merge["Merge lines"] --> Translate["Translate"]
    Translate --> Mask["Refine mask"] --> Inpaint["Inpaint"] --> Render["Render"] --> Output["Main image in output directory"]
    Translate --> Json["save_text=true: project JSON"]
```

### Stages and outputs of the nine modes

| Workflow | Input/discovery | Output | Running stages | Skipped or special boundary |
| --- | --- | --- | --- | --- |
| Normal Translation | Main input image | Main output image; project JSON when `save_text=true`; inpainted image when inpainting runs; editor base when colorization/upscaling is enabled | Conditional colorize → upscale → detect → OCR → merge → translate → mask → inpaint → render | May return early when no detection boxes or OCR text; the only mode that uses the concurrent pipeline |
| Export Translation | Main image by default; existing project JSON and template when the toggle is on | Project JSON and translated sidecar by default; with the toggle on only `<stem>_translated.<template-format>` and unchanged JSON; no main image | Detect → OCR → translate → template export by default; with the toggle on read JSON `translation` and export through template | `export_from_local_json=true` skips image loading, detection, OCR, API translation, and JSON write-back |
| Export Original Text | Main image and template by default; existing project JSON and template when the toggle is on | Project JSON and original sidecar by default; with the toggle on only `<stem>_original.<template-format>` and unchanged JSON; no main image | Detect → OCR → template export by default; with the toggle on read JSON `text` and export through template | `export_from_local_json=true` skips image loading, detection, OCR, and JSON write-back |
| Translate JSON Only | Must find a project JSON; supports legacy region lists and the new `regions` object | Writes the project JSON back; deletes the same-image original sidecar on success; no main output image | Load JSON → translate → write JSON back | Skips colorize, upscale, detect, OCR, merge, mask, inpaint, and render; saving does not depend on `save_text` |
| Import Translation and Render | Requires a project JSON; TXT prefers the original sidecar, otherwise the translation sidecar | Main output image and updated project JSON; inpainted image when needed | Read JSON/in-memory payload → reuse or refine mask → inpaint → render | Skips colorize, upscale, detect, OCR, merge, and translate; extra detection when JSON has no mask and YOLO labels are imported; reuses an existing inpainted image and may skip real inpainting with an AI renderer |
| Colorize Only | Main input image | Main output image; editor base when colorization is active | Conditional colorize | Skips upscale, detect, OCR, merge, translate, mask, inpaint, and render; does not force a colorizer, so `none` may pass the image through |
| Upscale Only | Main input image; ratio from `upscale.upscale_ratio` | Main output image; editor base when colorization or a ratio is enabled | Conditional colorize → conditional upscale | Skips detect, OCR, merge, translate, mask, inpaint, and render; does not force a ratio, so an empty ratio keeps the colorized result or the original |
| Inpaint Only | Main input image | Main output image; the branch clears `text_regions` and does not render translation | Conditional colorize → upscale → detect → fill detected lines with literal `TEXT` → merge → mask → inpaint | Skips OCR, translation, and rendering; may return an uninpainted image when no lines/mask/merged regions exist; an AI renderer skips real inpainting and uses the working image |
| Replace Translation | Raw image; a same-name translated image must exist in the work directory | Main output image; the re-render branch can write an inpainted image and JSON, the direct-paste branch writes neither nor PSD | Both images conditional colorize → upscale → detect → OCR → merge → region pairing → inpaint and render, or paste text directly | Does not call a translation service; forces `disable_auto_wrap=true` and `layout_mode='strict'`; `enable_template_alignment=true` uses direct paste, and `paste_mask_dilation_pixels` is consumed only by that branch |

A workflow’s display name describes its goal and does not always auto-enable the related model: for example, Upscale Only does not force a ratio and the source may still run an enabled colorizer first; Colorize Only does not force the colorizer from `none` to a concrete implementation.

### Workflow mutual exclusion and concurrency

When the GUI switches, the eight boolean fields are mutually exclusive. When the combo box is synced from an existing configuration, the source priority is: Replace Translation, Inpaint Only, Upscale Only, Colorize Only, Import Translation, Translate JSON Only, Export Original Text, Export Translation, Normal. Manual JSON, service requests, or other entry points can provide combinations, but runtime dispatch handles them with a fixed priority; there is no “run simultaneously” contract.

`batch_concurrent` is incompatible with Import Translation, JSON-only, both exports, Colorize Only, Upscale Only, Inpaint Only, and Replace Translation; both the desktop controller and the core treat these modes as non-concurrent. Special modes do not become concurrent pipelines just because the UI still saves a concurrent configuration.

## Task limitations

- Both text exports use legacy detection/OCR from the main image by default. Only enabling `cli.export_from_local_json` requires an existing project JSON; missing JSON then fails explicitly without OCR fallback.
- `cli.overwrite` checks existing TXT, sidecar, or main output files per mode before starting.
- `cli.save_text` defaults to `true` in Qt/release configuration and affects normal-mode and legacy-export project writes. It remains part of the Export Original Text workflow flags.
- Selected stage parameters determine model, VRAM, network, and API costs; enabling local text export skips those stages.
