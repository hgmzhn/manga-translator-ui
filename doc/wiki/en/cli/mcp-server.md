---
title: MCP / Agent Server
description: Connect external multimodal agents via a zero-dependency standard MCP stdio server to detect, review boxes, edit, re-inpaint, translate, and re-render manga projects
pageId: cli.mcp-server
lang: en-US
outline: [2, 4]
lastUpdated: true
---

# MCP / Agent Server

Manga Translator UI includes a headless page and AI pipeline service (`manga_translator/agent_service.py`) and a zero-dependency standard **MCP (Model Context Protocol) stdio server** (`manga_translator/mcp_server.py`). External multimodal agents (Antigravity, Claude Code, Codex, Cursor, etc.) can run the full detection, box review, translation, proofreading, re-inpainting, and offscreen re-rendering loop with 100% lossless compatibility with the desktop editor.

A concise reference is also kept in the repository at `doc/MCP_SERVER.md`.

## Key capabilities {#features}

- **Zero extra dependencies**: Implemented with the Python standard library using UTF-8 JSON-RPC 2.0 over stdio with OS file-descriptor isolation for `stdout` and `stdin`, working out of the box in both portable packages and virtual environments.
- **On-demand VRAM, progress heartbeats, and cooperative cancellation**: Phase 1 (7 tools) uses 0 GPU VRAM; Phase 2 (4 AI pipeline tools) runs serially with MCP `notifications/progress` per-page heartbeats, `notifications/cancelled` cooperative cancellation, automatic `.env` mtime hot-reload, and explicit `unload_after=true` / `unload_models` VRAM release.
- **Lossless project compatibility**: Preserves `mask_raw`, `mask_is_refined`, `detect_only`, `detect_*` caches, paint/stamp/paste overlays, and inline rich-text formatting; automatically updates `translation_map.json` and `last_export_dir`; never overwrites original images, `inpainted`, or `editor_base`. When `output_dir` is omitted and `last_output_path` is configured, outputs are placed under `<last_output_path>/<source_book_dir>`.
- **Path sandbox and tool annotations**: Supports `--allowed-roots` / `MTU_MCP_ALLOWED_ROOTS` to confine manga and config access to approved folders; declares MCP `ToolAnnotations` (`readOnlyHint=true` on read-only tools); generates lightweight ≤ 1600px JPEG numbered overlays and supports region/bbox crop zooming.

## Quick start {#quick-start}

### Option 1: One-click copy from the desktop About page (Recommended)

1. Open **About** at the bottom left of the desktop app and locate the **MCP / Agent Integration** card.
2. *(Optional)* Select an allowed manga root directory (leave blank for unrestricted access).
3. Click **Copy AI Setup Prompt** and paste it to Antigravity / Claude Code / Cursor / Codex so the agent merges the config into your client automatically (preserving existing MCP servers), or use **Copy MCP Config** / **Preview Config** to paste the `mcpServers` JSON manually.

> Offscreen Qt and PyTorch / ROCm / MIOpen environment defaults are configured automatically by `manga_translator.mcp_server`, so the generated JSON only needs `PYTHONPATH`, `MANGA_TRANSLATOR_ENV_PATH`, and `PYTHONUTF8`.

### Option 2: Generate config from the CLI

Run from the project root:

```bash
python -m manga_translator.mcp_server --print-config --allowed-roots "D:/manga"
```

Paste the printed `mcpServers` JSON into your MCP client configuration. MCP stdio servers are launched on demand by the client with no background daemon required in the desktop app.

### CLI arguments and environment variables

| Argument | Environment variable | Description |
| --- | --- | --- |
| `--allowed-roots DIR [...]` | `MTU_MCP_ALLOWED_ROOTS` (joined by OS path separator) | Restrict allowed root folders; unrestricted when omitted |
| `--config PATH` | `MTU_MCP_CONFIG_PATH` | Default config file (auto-loads `config/config.json` by default) |
| `--output-dir DIR` | `MTU_MCP_OUTPUT_DIR` | Default render output directory |
| `--log-level LEVEL` | — | `stderr` log level (default `WARNING`) |
| `--print-config` | — | Print client config JSON and exit |

## Available tools (11 total) {#tools}

### Phase 1: Proofreading, glossaries, fonts, and instant re-rendering (0 GPU VRAM)

| Tool | Purpose |
| --- | --- |
| `list_pages` | Scan a folder in natural page order and return page status (`unprocessed` / `detected` / `translated`), region counts, mask/inpaint presence, and paths. |
| `get_book_texts` | Export a compact book-wide text view (page + `#id` + source + translation + `estimated_line_count`) for cross-page terminology and tone checks. |
| `inspect_page` | Return structured region details and generate a high-contrast `#0, #1, ...` numbered JPEG overlay; supports `crop_region_id` / `crop_bbox` zooming and `include_image_data=true` inline previews. |
| `edit_regions` | Atomically add, update, or delete regions with minimal rich-text diff sync, automatic initial font-size estimation for new boxes, and `.bak` backups. |
| `rerender_page` | Fast Qt offscreen single-page or batch re-rendering using the existing `inpainted` base and overlays; persists layout/text replacements and reports zero-VRAM diagnostics (`missing_fonts`, `missing_glyphs`, `overlapping_regions`, `low_contrast_regions`). |
| `manage_glossary` | List, read, create, or atomically merge user glossaries and prompt files in `<app_dir>/dict/` (excluding built-in templates and blocking symlink escapes). |
| `list_fonts` | On-demand lookup of project font files in `fonts/` (excluding OS system fonts), returning filename-to-Qt `font_family` mappings plus configured fonts, with multi-token `query` filtering. |

### Phase 2: Staged AI pipeline and VRAM management

| Tool | Purpose |
| --- | --- |
| `run_detect` | Run Detect Only (`detect_only`), write boxes and detection caches to `_translations.json`, and generate numbered overlay previews for box review. |
| `run_translate_from_boxes` | Resume OCR → color extraction → translation → mask refinement → inpainting → rendering from reviewed `_translations.json` boxes; set `skip_translation=true` to run local OCR/color/inpainting only so an external multimodal agent can supply translations and perform visual QA. |
| `re_inpaint_page` | Rebuild masks from the current regions after deleting, moving, or adding boxes, re-run inpainting to update `inpainted` and `mask_raw`, and immediately re-render; supports `force_mask_region_ids` to force full-polygon masking for stubborn residual strokes. |
| `unload_models` | Explicitly unload detection / OCR / inpainting / color / upscaling / colorization / translation / bubble / linebreak models and clear PyTorch CUDA / ROCm caches. |

## Typical workflow {#typical-workflow}

1. **Inspect status and glossaries**: Call `list_pages` and `manage_glossary(action="list")` to check project state and active glossaries.
2. **Detect and review boxes**: Run `run_detect` (8–12 pages per batch recommended), then use `inspect_page` and `edit_regions` to prune false positives / unwanted SFX and add or expand missed dialogue boxes.
3. **Translate and inpaint**:
   - Built-in translator: call `run_translate_from_boxes(skip_translation=false)`.
   - Agent-native visual translation: call `run_translate_from_boxes(skip_translation=true)` → write translations with `edit_regions` → run `rerender_page(auto_scale_font=true, apply_text_replacements=true)`.
4. **Visual QA and cleanup**: Resolve any diagnostic warnings or layout issues, call `re_inpaint_page` if boxes changed after inpainting, and finish with `unload_models` to reclaim GPU VRAM.
