"""Headless page inspection, lossless region editing, and offscreen re-rendering service.

Designed as the single shared backend for:
1. External MCP clients via ``manga_translator.mcp_server`` (stdio JSON-RPC 2.0)
2. Future in-app Agent function calling (sharing ``AGENT_TOOL_DEFINITIONS`` and ``call_tool``)

Design invariants:
- Zero PyQt widget / GUI imports and zero GPU model allocation in Phase 1 tools.
- 100% compatible with existing ``manga_translator_work/json/*_translations.json``,
  ``inpainted/``, ``editor_base/``, ``translation_map.json``, and desktop editor state.
- Lossless JSON read-modify-write: preserves ``mask_raw``, ``mask_is_refined``,
  ``detect_only``, ``detect_*`` caches, ``paint_overlay``, ``stamp_overlay``,
  ``paste_overlays``, ``original_width/height``, ``upscale_ratio``, ``colorizer``,
  and ``last_export_dir``.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextvars
import copy
import difflib
import gc
import inspect
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
import weakref
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image

from manga_translator.config import (
    CliConfig,
    ColorizerConfig,
    Config,
    DetectorConfig,
    InpainterConfig,
    OcrConfig,
    RenderConfig,
    Renderer,
    TranslatorConfig,
    UpscaleConfig,
)
from manga_translator.image_formats import (
    SUPPORTED_IMAGE_EXTENSIONS,
    resolve_pil_image_format,
)
from manga_translator.rendering.rich_text import (
    ensure_rich_text_document,
    is_redundant_plain_document,
)
from manga_translator.rendering.rich_text_sync import (
    document_has_styling,
    sync_region_rich_translation,
)
from manga_translator.runtime_paths import get_application_dir, get_config_path
from manga_translator.utils import (
    Context,
    TextBlock,
    dump_image,
    load_image,
    open_pil_image,
    save_pil_image,
)
from manga_translator.utils.box_workflow import (
    decode_single_channel_mask_b64,
    encode_single_channel_mask_b64,
    ensure_mask_raw_covers_regions,
    parse_detected_panels,
    resolve_saved_region_world_lines,
)
from manga_translator.utils.bubble import calc_region_bubble_overlap_ratio
from manga_translator.utils.dotenv_utils import (
    APP_DOTENV_PATH_ENV,
    read_dotenv_file,
)
from manga_translator.utils.system_proxy import set_system_proxy_enabled
from manga_translator.utils.path_manager import (
    WORK_DIR_NAME,
    find_inpainted_path,
    find_json_path,
    find_paint_overlay_path,
    find_work_image_path,
    find_yolo_label_path,
    get_inpainted_path,
    get_json_path,
    get_work_dir,
    get_work_image_path,
    resolve_original_image_path,
)
from manga_translator.utils.textblock import apply_saved_render_frame_to_region_dict
from manga_translator.workflow_stages import (
    WORKFLOW_CLI_FLAGS,
    WorkflowMode,
    apply_workflow_mode_to_cli,
)

logger = logging.getLogger("manga_translator.agent_service")

MCP_PREVIEWS_SUBDIR = "mcp_previews"
_OVERLAY_PREVIEW_MAX_SIDE = 1600
_OVERLAY_JPEG_QUALITY = 85
_OUTSIDE_BUBBLE_FONT_OVERLAP_THRESHOLD = 0.30
_WINDOWS_TRANSIENT_REPLACE_WINERRORS = frozenset({5, 32})
_ATOMIC_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15, 0.2, 0.3)

_DIRECTION_TO_SHORT = {
    "h": "h",
    "horizontal": "h",
    "hr": "h",
    "v": "v",
    "vertical": "v",
    "vr": "v",
    "auto": "auto",
}
_DIRECTION_TO_CONFIG = {
    "h": "horizontal",
    "hr": "horizontal",
    "horizontal": "horizontal",
    "v": "vertical",
    "vr": "vertical",
    "vertical": "vertical",
    "auto": "auto",
}
_VALID_ALIGNMENTS = frozenset({"left", "center", "right", "auto"})
_COLLAPSE_BREAKS_RE = re.compile(r"\n+")

_ALLOWED_UPDATE_KEYS = frozenset(
    {
        "action",
        "region_id",
        "translation",
        "replace_text",
        "clear_rich_text",
        "source_text",
        "text",
        "font_size",
        "fg_color",
        "font_color",
        "fg_colors",
        "bg_color",
        "bg_colors",
        "stroke_width",
        "direction",
        "alignment",
        "font_family",
        "angle",
        "line_spacing",
        "letter_spacing",
        "target_lang",
        "bbox",
    }
)
_ALLOWED_DELETE_KEYS = frozenset({"action", "region_id", "delete"})
_ALLOWED_ADD_KEYS = frozenset(
    {
        "action",
        "add",
        "bbox",
        "translation",
        "source_text",
        "text",
        "font_size",
        "fg_color",
        "font_color",
        "fg_colors",
        "bg_color",
        "bg_colors",
        "stroke_width",
        "direction",
        "alignment",
        "font_family",
        "angle",
        "line_spacing",
        "letter_spacing",
        "target_lang",
    }
)

# High-contrast, colorblind-friendly RGB palette for numbered overlay boxes.
_OVERLAY_PALETTE_RGB: Tuple[Tuple[int, int, int], ...] = (
    (230, 57, 70),    # crimson red
    (29, 112, 224),   # royal blue
    (20, 160, 90),    # emerald green
    (235, 120, 16),   # vivid orange
    (186, 45, 195),   # magenta
    (0, 158, 178),    # teal cyan
    (112, 66, 214),   # indigo purple
    (196, 150, 0),    # deep gold
)

_SUPPORTED_EXTS = frozenset(ext.lower() for ext in SUPPORTED_IMAGE_EXTENSIONS)
_VALID_UNLOAD_CATEGORIES = (
    "detection",
    "ocr",
    "inpainting",
    "text_color",
    "upscaling",
    "colorization",
    "translation",
    "bubble",
    "linebreak",
)
_VALID_UNLOAD_CATEGORY_SET = frozenset(_VALID_UNLOAD_CATEGORIES)
_FORBIDDEN_TRANSLATOR_PARAM_KEYS = frozenset({"save_text_file", "model_dir", "input", "dest"})
_ALLOWED_OUTPUT_FORMATS = frozenset({"png", "jpg", "jpeg", "webp", "avif", "bmp", "tif", "tiff"})
_CALLER_CONFIG_STRIPPED_TRANSLATOR_KEYS = frozenset({"user_api_base", "user_api_key", "user_api_model"})
_SYSTEM_PROMPT_STEMS = frozenset(
    {
        "system_prompt_hq",
        "system_prompt_hq_format",
        "system_prompt_line_break",
        "glossary_extraction_prompt",
        "ai_ocr_prompt",
        "ai_colorizer_prompt",
        "ai_renderer_prompt",
    }
)
_GLOSSARY_FILE_EXTENSIONS = (".yaml", ".yml", ".json")
_GLOSSARY_CATEGORIES: Tuple[str, ...] = ("Person", "Location", "Org", "Item", "Skill", "Creature")
_GLOSSARY_CATEGORY_MAP: Dict[str, str] = {
    "person": "Person",
    "location": "Location",
    "org": "Org",
    "organization": "Org",
    "item": "Item",
    "skill": "Skill",
    "creature": "Creature",
}
_GLOSSARY_INVALID_NAME_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_DEVICE_STEMS = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


_PROJECT_FONT_EXTENSIONS = frozenset({".ttf", ".otf", ".ttc", ".otc"})


def _get_glossary_dict_dir() -> str:
    return os.path.abspath(os.path.join(get_application_dir(), "dict"))


def _get_project_fonts_dir() -> str:
    return os.path.abspath(os.path.join(get_application_dir(), "fonts"))


def _resolve_glossary_file_path(
    name: Any,
    *,
    allow_default_ext: bool = False,
    require_exists: bool = False,
) -> Tuple[str, str]:
    """Validate and resolve a user prompt/glossary filename strictly inside ``<app_dir>/dict``."""
    raw = str(name or "").strip().strip('"').strip("'").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Glossary 'name' must be a non-empty filename inside dict/")
    # Accept convenient "dict/foo.yaml" or "dict\\foo.yaml" shorthand from config.json.
    for prefix in ("./dict/", ".\\dict\\", "dict/", "dict\\"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix):]
            break
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or ".." in raw
        or raw.startswith(".")
        or raw != raw.rstrip(". ")
        or any(ord(ch) < 32 or ch in _GLOSSARY_INVALID_NAME_CHARS for ch in raw)
    ):
        raise ValueError(
            f"Invalid glossary filename {name!r}: must be a single filename inside dict/ without path separators"
        )
    stem, ext = os.path.splitext(raw)
    if not stem or not stem.strip() or stem != stem.rstrip(". "):
        raise ValueError(f"Invalid glossary filename {name!r}: missing or invalid filename stem")
    device_stem = stem.split(".", 1)[0].strip().lower()
    if device_stem in _WINDOWS_RESERVED_DEVICE_STEMS:
        raise ValueError(
            f"Invalid glossary filename {name!r}: reserved Windows device name is not allowed"
        )
    ext_lower = ext.lower()
    if not ext_lower and allow_default_ext:
        raw = f"{raw}.yaml"
        ext_lower = ".yaml"
    if ext_lower not in _GLOSSARY_FILE_EXTENSIONS:
        raise ValueError(
            f"Unsupported glossary extension for {name!r}; expected one of {list(_GLOSSARY_FILE_EXTENSIONS)}"
        )
    if stem.strip().lower() in _SYSTEM_PROMPT_STEMS:
        raise PermissionError(
            f"Access denied for {raw!r}: internal system prompt templates cannot be modified via manage_glossary"
        )
    dict_dir = _get_glossary_dict_dir()
    target = os.path.abspath(os.path.join(dict_dir, raw))
    if os.path.islink(target):
        raise PermissionError(f"Access denied for {raw!r}: symlinked glossary files are not allowed")
    if not _is_inside_directory(target, dict_dir):
        raise PermissionError(f"Access denied for {name!r}: escapes dict/ directory")
    if require_exists and not os.path.isfile(target):
        raise FileNotFoundError(f"Glossary file not found in dict/: {raw}")
    return raw, target


def _resolve_active_glossary_name(raw_config: Dict[str, Any]) -> Optional[str]:
    """Return the active user glossary filename inside ``dict/`` from ``config.json``, if any."""
    translator_cfg = raw_config.get("translator") if isinstance(raw_config.get("translator"), dict) else {}
    raw_path = translator_cfg.get("high_quality_prompt_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cleaned = raw_path.strip()
    dict_dir = _get_glossary_dict_dir()
    candidates: List[str] = []
    if os.path.isabs(cleaned):
        base_candidate = os.path.abspath(cleaned)
        candidates.append(base_candidate)
    else:
        candidates.append(os.path.abspath(os.path.join(get_application_dir(), cleaned)))
        if "/" not in cleaned and "\\" not in cleaned:
            candidates.append(os.path.abspath(os.path.join(dict_dir, cleaned)))

    # Match prompt_loader.load_custom_prompt extension fallback (.yaml/.yml/.json).
    expanded_candidates: List[str] = []
    for cand in candidates:
        expanded_candidates.append(cand)
        base, ext = os.path.splitext(cand)
        for alt_ext in _GLOSSARY_FILE_EXTENSIONS:
            if alt_ext != ext.lower():
                expanded_candidates.append(base + alt_ext)

    dict_dir_key = os.path.normcase(_real_path_key(dict_dir))
    for candidate in expanded_candidates:
        if not os.path.isfile(candidate) or os.path.islink(candidate):
            continue
        if os.path.normcase(os.path.dirname(_real_path_key(candidate))) != dict_dir_key:
            continue
        basename = os.path.basename(candidate)
        stem, ext = os.path.splitext(basename)
        if ext.lower() not in _GLOSSARY_FILE_EXTENSIONS or stem.lower() in _SYSTEM_PROMPT_STEMS:
            continue
        return basename
    return None


def _count_glossary_terms(glossary_obj: Any) -> Tuple[Dict[str, int], int]:
    counts: Dict[str, int] = {cat: 0 for cat in _GLOSSARY_CATEGORIES}
    total = 0
    if isinstance(glossary_obj, dict):
        for key, entries in glossary_obj.items():
            if not isinstance(entries, list):
                continue
            n = sum(1 for item in entries if isinstance(item, dict) and str(item.get("original") or "").strip())
            counts[str(key)] = n
            total += n
    return counts, total


def _normalize_glossary_merge_term(raw_term: Any) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Normalize shorthand or canonical glossary term into ``(category, original, aliases)``."""
    if not isinstance(raw_term, dict):
        raise ValueError("Each glossary term must be a JSON object")
    original = str(raw_term.get("original") or "").strip()
    if not original:
        raise ValueError("Glossary term requires a non-empty 'original' string")
    raw_category = str(raw_term.get("category") or "").strip().lower()
    category = _GLOSSARY_CATEGORY_MAP.get(raw_category)
    if category is None:
        raise ValueError(
            f"Invalid glossary category {raw_term.get('category')!r}; expected one of {list(_GLOSSARY_CATEGORIES)}"
        )

    aliases_out: List[Dict[str, Any]] = []
    seen_keys: Dict[str, int] = {}

    def _add_alias(alias_orig: str, trans_text: str) -> None:
        a_orig = str(alias_orig or "").strip()
        t_text = str(trans_text or "").strip()
        if not a_orig or not t_text:
            return
        if a_orig in seen_keys:
            return
        seen_keys[a_orig] = len(aliases_out)
        aliases_out.append({"original": a_orig, "translations": [{"text": t_text}]})

    shorthand_translation = raw_term.get("translation")
    if isinstance(shorthand_translation, str) and shorthand_translation.strip():
        _add_alias(original, shorthand_translation)

    raw_aliases = raw_term.get("aliases")
    if raw_aliases is not None:
        if not isinstance(raw_aliases, list):
            raise ValueError(f"Glossary term {original!r} 'aliases' must be a list")
        for item in raw_aliases:
            if not isinstance(item, dict):
                raise ValueError(f"Glossary term {original!r} alias entries must be objects")
            a_orig = str(item.get("original") or "").strip()
            if not a_orig:
                continue
            if isinstance(item.get("translation"), str) and item["translation"].strip():
                _add_alias(a_orig, item["translation"])
            elif isinstance(item.get("translations"), list) and item["translations"]:
                first_tr = item["translations"][0]
                if isinstance(first_tr, dict) and isinstance(first_tr.get("text"), str) and first_tr["text"].strip():
                    _add_alias(a_orig, first_tr["text"])

    if not aliases_out:
        raise ValueError(
            f"Glossary term {original!r} requires a non-empty 'translation' or canonical 'aliases'"
        )
    # Ensure canonical original appears first (matching merge_glossary_to_file invariant).
    if original in seen_keys:
        canon_idx = seen_keys[original]
        if canon_idx != 0:
            aliases_out.insert(0, aliases_out.pop(canon_idx))
    else:
        raise ValueError(
            f"Glossary term {original!r} must include a translation for its canonical 'original'"
        )
    return category, original, aliases_out


def _atomic_write_glossary_file(
    file_path: str,
    data: Dict[str, Any],
    *,
    backup: bool = True,
) -> Optional[str]:
    """Atomically write a YAML or JSON prompt/glossary file with optional symlink-safe ``.bak``."""
    directory = os.path.dirname(os.path.abspath(file_path)) or "."
    os.makedirs(directory, exist_ok=True)
    ext = os.path.splitext(file_path)[1].lower()
    is_yaml = ext in (".yaml", ".yml")

    if is_yaml:
        from manga_translator.translators.prompt_loader import _get_yaml

        yaml_mod = _get_yaml()
        if yaml_mod is None:
            raise RuntimeError("PyYAML is required to write .yaml/.yml glossary files")
        class _LiteralStrDumper(yaml_mod.SafeDumper):
            pass

        def _represent_str(dumper: Any, value: str) -> Any:
            if "\n" in value and "\r" not in value:
                return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
            return dumper.represent_scalar("tag:yaml.org,2002:str", value)

        _LiteralStrDumper.add_representer(str, _represent_str)
        serialized = yaml_mod.dump(
            data,
            Dumper=_LiteralStrDumper,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        )
    else:
        serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    backup_path = None
    if backup and os.path.exists(file_path):
        backup_path = file_path + ".bak"
        bak_fd, temp_bak = tempfile.mkstemp(
            dir=directory,
            prefix=f".{os.path.basename(backup_path)}.",
            suffix=".tmp",
        )
        try:
            with open(file_path, "rb") as src_f, os.fdopen(bak_fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
                dst_f.flush()
            _atomic_replace_file(temp_bak, backup_path)
        except BaseException:
            try:
                os.unlink(temp_bak)
            except OSError:
                pass
            raise

    fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{os.path.basename(file_path)}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
        _atomic_replace_file(temp_path, file_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return backup_path


def _sanitize_output_format(raw_fmt: Any) -> Optional[str]:
    """Validate an output format extension strictly against an image allowlist."""
    text = str(raw_fmt or "").strip()
    if not text or text == "不指定" or text.lower() == "none":
        return None
    if "/" in text or "\\" in text or ".." in text or "\x00" in text:
        raise ValueError(f"Unsafe output format containing path characters: {raw_fmt!r}")
    normalized = text.lower().lstrip(".")
    if normalized not in _ALLOWED_OUTPUT_FORMATS:
        raise ValueError(
            f"Unsupported output format {raw_fmt!r}; allowed formats: {sorted(_ALLOWED_OUTPUT_FORMATS)}"
        )
    return normalized


def _is_inside_directory(path: str, directory: str) -> bool:
    try:
        return os.path.commonpath([_real_path_key(path), _real_path_key(directory)]) == _real_path_key(directory)
    except ValueError:
        return False


def _validate_config_auxiliary_file(
    raw_path: Any,
    *,
    field_name: str,
    project_root: str,
    path_allowed_fn: Optional[Callable[[str], bool]],
    is_caller_config: bool,
) -> Optional[str]:
    """Resolve and sandbox-check an auxiliary config file (prompt / pre_dict / post_dict)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    cleaned = raw_path.strip()
    if os.path.isabs(cleaned):
        resolved = os.path.abspath(cleaned)
    else:
        app_candidate = os.path.abspath(os.path.join(project_root, cleaned))
        resolved = app_candidate if os.path.exists(app_candidate) else os.path.abspath(cleaned)
    if path_allowed_fn is not None:
        in_allowed = path_allowed_fn(resolved)
        in_app_dict = (not is_caller_config) and _is_inside_directory(
            resolved, os.path.join(project_root, "dict")
        )
        if not in_allowed and not in_app_dict:
            raise PermissionError(
                f"Access denied for {field_name} {resolved!r}: outside allowed roots"
            )
    return resolved

def _sanitize_font_family_value(
    raw_value: Any,
    *,
    field_name: str,
    project_root: str,
    path_allowed_fn: Optional[Callable[[str], bool]],
    is_caller_config: bool,
    strict_name_only: bool = False,
) -> str:
    """Reject arbitrary filesystem / UNC paths smuggled in ``font_family`` fields."""
    text = str(raw_value or "")
    if not text.strip():
        return text
    cleaned = text.strip()
    looks_like_path = (
        "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or os.path.isabs(cleaned)
        or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha())
    )
    if not looks_like_path:
        return text
    if strict_name_only or is_caller_config:
        raise ValueError(
            f"{field_name} must be a Qt font family name, not a filesystem path: {raw_value!r}"
        )
    if path_allowed_fn is not None:
        resolved = (
            os.path.abspath(cleaned)
            if os.path.isabs(cleaned)
            else os.path.abspath(os.path.join(project_root, cleaned))
        )
        in_allowed = path_allowed_fn(resolved)
        in_app_fonts = _is_inside_directory(resolved, os.path.join(project_root, "fonts"))
        if not in_allowed and not in_app_fonts:
            raise PermissionError(
                f"Access denied for {field_name} {resolved!r}: outside allowed roots"
            )
    return text


# Per-task re-entrancy guards (avoid cross-task false positives & lock-owner poisoning on cancel).
_IN_PIPELINE_LOCK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_mtu_agent_in_pipeline_lock", default=False
)
_IN_RENDER_LOCK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_mtu_agent_in_render_lock", default=False
)
_PROGRESS_CALLBACK: contextvars.ContextVar[
    Optional[Callable[[float, Optional[float], Optional[str]], None]]
] = contextvars.ContextVar("_mtu_agent_progress_callback", default=None)
_CANCEL_EVENT: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "_mtu_agent_cancel_event", default=None
)


@contextmanager
def bind_progress_callback(
    callback: Optional[Callable[[float, Optional[float], Optional[str]], None]],
):
    """Bind a per-call progress reporter used by long-running Phase 2 tools (e.g. MCP notifications/progress)."""
    token = _PROGRESS_CALLBACK.set(callback)
    try:
        yield
    finally:
        _PROGRESS_CALLBACK.reset(token)


@contextmanager
def bind_cancel_event(cancel_event: Optional[threading.Event]):
    """Bind a per-call cooperative cancellation flag (e.g. MCP notifications/cancelled)."""
    token = _CANCEL_EVENT.set(cancel_event)
    try:
        yield
    finally:
        _CANCEL_EVENT.reset(token)


def is_cancelled() -> bool:
    """Return True when the current MCP/Agent tool call has been cancelled."""
    ev = _CANCEL_EVENT.get()
    return bool(ev is not None and ev.is_set())


def _raise_if_cancelled(message: str = "Operation cancelled") -> None:
    if is_cancelled():
        raise asyncio.CancelledError(message)


def _attach_translator_cancel_hook(translator: Any) -> None:
    """Forward the active cooperative cancellation flag to ``MangaTranslator``."""
    cancel_event = _CANCEL_EVENT.get()
    if cancel_event is None:
        return
    setter = getattr(translator, "set_cancel_check_callback", None)
    if callable(setter):
        setter(cancel_event.is_set)


def _emit_progress(
    progress: float,
    total: Optional[float] = None,
    message: Optional[str] = None,
) -> None:
    if is_cancelled():
        return
    cb = _PROGRESS_CALLBACK.get()
    if cb is None:
        return
    try:
        cb(progress, total, message)
    except Exception as exc:
        logger.debug("Ignoring progress callback error: %s", exc)


_PIPELINE_STAGE_FRACTIONS: Dict[str, float] = {
    "colorizing": 0.10,
    "upscaling": 0.15,
    "detection": 0.25,
    "ocr": 0.40,
    "translating": 0.55,
    "mask-generation": 0.70,
    "inpainting": 0.80,
    "rendering": 0.90,
    "downscaling": 0.95,
}


def _attach_translator_progress_hooks(
    translator: Any,
    *,
    tool_name: str,
    total_pages: int,
) -> Dict[str, Any]:
    """Attach monotonic per-stage / per-page progress hooks onto a ``MangaTranslator`` instance."""
    state: Dict[str, Any] = {
        "completed": 0,
        "last_progress": 0.0,
        "last_file": "",
    }
    if _PROGRESS_CALLBACK.get() is None:
        return state

    total_f = float(max(1, total_pages))

    def _on_file_completed(ctx: Any) -> None:
        img_name = getattr(ctx, "image_name", None)
        if img_name:
            state["last_file"] = os.path.basename(str(img_name))

    async def _on_progress(progress_state: Any, finished: bool = False) -> None:
        text = str(progress_state or "").strip()
        if not text:
            return
        if text.startswith("batch:"):
            parts = text.split(":")
            try:
                completed = int(parts[1])
                total = int(parts[3]) if len(parts) > 3 and int(parts[3]) > 0 else total_pages
                failed = int(parts[4]) if len(parts) > 4 else 0
                skipped = int(parts[5]) if len(parts) > 5 else 0
            except (IndexError, ValueError):
                return
            state["completed"] = max(state["completed"], completed)
            next_prog = float(min(completed, total))
            if next_prog > state["last_progress"]:
                state["last_progress"] = next_prog
                suffix_parts: List[str] = []
                if state["last_file"]:
                    suffix_parts.append(state["last_file"])
                if skipped:
                    suffix_parts.append(f"{skipped} skipped")
                if failed:
                    suffix_parts.append(f"{failed} failed")
                suffix = f" ({', '.join(suffix_parts)})" if suffix_parts else ""
                _emit_progress(
                    completed,
                    total,
                    f"{tool_name}: {completed}/{total} page(s){suffix}",
                )
            return

        if text in _PIPELINE_STAGE_FRACTIONS:
            frac = _PIPELINE_STAGE_FRACTIONS[text]
            base = float(min(state["completed"], max(0, total_pages - 1)))
            candidate = min(total_f - 0.01, max(state["last_progress"] + 0.02, base + frac))
            if candidate > state["last_progress"]:
                state["last_progress"] = round(candidate, 2)
                _emit_progress(
                    state["last_progress"],
                    total_pages,
                    f"{tool_name}: {text} ({state['completed']}/{total_pages})",
                )

    add_file_hook = getattr(translator, "add_file_completed_hook", None)
    if callable(add_file_hook):
        add_file_hook(_on_file_completed)
    add_prog_hook = getattr(translator, "add_progress_hook", None)
    if callable(add_prog_hook):
        add_prog_hook(_on_progress)
    return state

# Shared single persistent worker for sync callers invoking rerender_page() from an
# already-running asyncio event loop (keeps Qt offscreen QGuiApplication bound to one live thread).
_SYNC_RENDER_EXECUTOR_LOCK = threading.Lock()
_SYNC_RENDER_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _get_sync_render_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _SYNC_RENDER_EXECUTOR
    with _SYNC_RENDER_EXECUTOR_LOCK:
        if _SYNC_RENDER_EXECUTOR is None:
            _SYNC_RENDER_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="agent-rerender",
            )
        return _SYNC_RENDER_EXECUTOR


@dataclass(frozen=True, slots=True)
class _DesktopHelpers:
    RegionGeometryState: Any
    document_from_region: Any
    plain_text_to_storage_text: Any
    storage_text_to_editor_text: Any
    visible_text_from_document: Any
    batch_edit_engine: Any
    CustomJSONEncoder: Any


_DESKTOP_HELPERS: Optional[_DesktopHelpers] = None


def _ensure_desktop_qt_ui_on_path() -> None:
    """Ensure repo root and ``desktop_qt_ui`` are importable without manual PYTHONPATH."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    desktop_dir = os.path.join(repo_root, "desktop_qt_ui")
    for candidate in (repo_root, desktop_dir):
        if os.path.isdir(candidate) and candidate not in sys.path:
            sys.path.insert(0, candidate)


def _get_desktop_helpers() -> _DesktopHelpers:
    """Lazily import zero-GUI helper modules from ``desktop_qt_ui``."""
    global _DESKTOP_HELPERS
    if _DESKTOP_HELPERS is not None:
        return _DESKTOP_HELPERS
    _ensure_desktop_qt_ui_on_path()
    from editor.region_geometry_state import RegionGeometryState  # type: ignore[import-not-found]
    from editor.rich_text_editing import (  # type: ignore[import-not-found]
        document_from_region,
        plain_text_to_storage_text,
        storage_text_to_editor_text,
        visible_text_from_document,
    )
    from services import batch_edit_engine  # type: ignore[import-not-found]
    from utils.json_encoder import CustomJSONEncoder  # type: ignore[import-not-found]

    _DESKTOP_HELPERS = _DesktopHelpers(
        RegionGeometryState=RegionGeometryState,
        document_from_region=document_from_region,
        plain_text_to_storage_text=plain_text_to_storage_text,
        storage_text_to_editor_text=storage_text_to_editor_text,
        visible_text_from_document=visible_text_from_document,
        batch_edit_engine=batch_edit_engine,
        CustomJSONEncoder=CustomJSONEncoder,
    )
    return _DESKTOP_HELPERS


def _is_unc_or_device_path(path: str) -> bool:
    """Detect Windows UNC (``\\\\host\\share`` / ``//host/share``) and device (``\\\\?\\``, ``\\\\.\\``) paths."""
    raw = str(path or "").strip()
    return raw.startswith("\\\\") or raw.startswith("//")


def _normalize_windows_real_path_key(resolved: str) -> str:
    """Normalize extended-length ``\\\\?\\`` prefixes and bare UNC share roots for ``os.path.commonpath``."""
    out = resolved
    if os.name == "nt":
        upper = out.upper()
        if upper.startswith("\\\\?\\UNC\\"):
            out = "\\\\" + out[8:]
        elif out.startswith("\\\\?\\"):
            out = out[4:]
        if out.startswith("\\\\"):
            # Ensure bare UNC share root \\server\share keeps trailing backslash for os.path.commonpath.
            parts = [p for p in out[2:].split("\\") if p]
            if len(parts) == 2 and not out.endswith("\\"):
                out = out + "\\"
    return os.path.normcase(out)


def _canonical_path_key(path: str) -> str:
    return _normalize_windows_real_path_key(os.path.abspath(os.path.normpath(path)))


def _real_path_key(path: str) -> str:
    return _normalize_windows_real_path_key(
        os.path.realpath(os.path.abspath(os.path.normpath(path)))
    )


def _paths_refer_to_same_file(left: str, right: str) -> bool:
    if _real_path_key(left) == _real_path_key(right):
        return True
    if os.path.exists(left) and os.path.exists(right):
        try:
            return os.path.samefile(left, right)
        except OSError:
            return False
    return False


def _natural_sort_key(path: str) -> tuple:
    normalized = path.replace("\\", "/")
    parts: list[tuple[bool, Any]] = []
    for part in re.split(r"(\d+)", normalized):
        if part.isdigit():
            parts.append((False, int(part)))
        elif part:
            parts.append((True, part.casefold()))
    return tuple(parts)


def _atomic_replace_file(
    src: str,
    dst: str,
    *,
    retry_delays: tuple[float, ...] = _ATOMIC_REPLACE_RETRY_DELAYS,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows locks."""
    for attempt, delay in enumerate((*retry_delays, None)):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            is_transient_windows_lock = os.name == "nt" and (
                isinstance(exc, PermissionError)
                or winerror in _WINDOWS_TRANSIENT_REPLACE_WINERRORS
            )
            if not is_transient_windows_lock or delay is None:
                raise
            logger.warning(
                "Transient error replacing %s -> %s (attempt %d/%d): %s; retrying in %.2fs",
                src,
                dst,
                attempt + 1,
                len(retry_delays),
                exc,
                delay,
            )
            time.sleep(delay)


def _atomic_write_json(
    json_path: str,
    data: Any,
    *,
    indent: int = 4,
    backup: bool = True,
) -> Optional[str]:
    helpers = _get_desktop_helpers()
    directory = os.path.dirname(os.path.abspath(json_path)) or "."
    os.makedirs(directory, exist_ok=True)
    backup_path = None
    if backup and os.path.exists(json_path):
        backup_path = json_path + ".bak"
        # Write backup atomically via temp + os.replace so a destination symlink is never followed.
        bak_fd, temp_bak = tempfile.mkstemp(
            dir=directory,
            prefix=f".{os.path.basename(backup_path)}.",
            suffix=".tmp",
        )
        try:
            with open(json_path, "rb") as src_f, os.fdopen(bak_fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
                dst_f.flush()
            try:
                shutil.copystat(json_path, temp_bak)
            except OSError:
                pass
            _atomic_replace_file(temp_bak, backup_path)
        except BaseException:
            try:
                os.unlink(temp_bak)
            except OSError:
                pass
            raise

    fd, temp_path = tempfile.mkstemp(
        dir=directory,
        prefix=f".{os.path.basename(json_path)}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(
                data,
                handle,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
                cls=helpers.CustomJSONEncoder,
            )
            handle.flush()
            os.fsync(handle.fileno())
        _atomic_replace_file(temp_path, json_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return backup_path


def _parse_bool_arg(value: Any, *, field_name: str, default: bool) -> bool:
    """Strictly parse boolean tool arguments (handles JSON bools and stringified 'true'/'false')."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on"):
            return True
        if token in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"Invalid boolean for {field_name}: {value!r}")


def _parse_finite_float(
    value: Any,
    *,
    field_name: str,
    min_value: Optional[float] = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Invalid {field_name}: {value!r} (expected a finite number)")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"Non-finite {field_name}: {value!r}")
    if strictly_positive and num <= 0.0:
        raise ValueError(f"Invalid {field_name}: {value!r} (must be > 0)")
    if min_value is not None and num < min_value:
        raise ValueError(f"Invalid {field_name}: {value!r} (must be >= {min_value})")
    return num


def _parse_font_size(value: Any, *, field_name: str = "font_size") -> int:
    num = _parse_finite_float(value, field_name=field_name, strictly_positive=True)
    rounded = int(round(num))
    if rounded < 1:
        raise ValueError(f"Invalid {field_name}: {value!r} (rounds to < 1)")
    return rounded


def _estimate_new_region_font_size(
    w: float,
    h: float,
    *,
    direction: str,
    translation: str = "",
) -> int:
    """Estimate a sensible initial font size for an added box without exploding on large blocks."""
    short_side = max(1.0, min(float(w), float(h)))
    long_side = max(short_side, max(float(w), float(h)))
    effective_dir = direction if direction in ("h", "v") else ("v" if float(h) > float(w) * 1.1 else "h")
    cross_side = max(1.0, float(h) if effective_dir == "h" else float(w))
    along_side = max(1.0, float(w) if effective_dir == "h" else float(h))

    normalized = re.sub(
        r"\r\n|\r|\[BR\]|【BR】|<br\s*/?>",
        "\n",
        str(translation or ""),
        flags=re.IGNORECASE,
    )
    lines = [ln.strip() for ln in normalized.split("\n") if ln.strip()]

    if len(lines) >= 2:
        per_line = (cross_side / float(len(lines))) * 0.72
        max_chars = max((len(ln) for ln in lines), default=1)
        by_length = (along_side * 0.95) / float(max(max_chars, 1))
        est = min(per_line, by_length)
    else:
        aspect = long_side / short_side
        if aspect >= 2.2:
            # Slender single-line strip (titles, headings, single-column dialogue).
            est = short_side * 0.72
        else:
            # Square-ish / multi-line block: interpolate conservatively and cap empty blocks
            # so a full-page afterword/colophon box never gets a giant single-line font size.
            t = max(0.0, min(1.0, (aspect - 1.0) / 1.2))
            est = short_side * (0.25 + t * (0.55 - 0.25))
            if not lines:
                est = min(est, 96.0)
        if lines:
            max_chars = max(len(lines[0]), 1)
            est = min(est, (along_side * 0.95) / float(max_chars))

    return max(16, min(200, int(round(est))))


def _parse_region_id_list(
    raw: Any,
    *,
    field_name: str,
    region_count: int,
) -> List[int]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of non-negative integer region_ids")
    seen: set[int] = set()
    parsed: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(
                f"{field_name} entries must be integer region_ids, got {type(item).__name__}: {item!r}"
            )
        if item < 0 or item >= region_count:
            raise ValueError(
                f"{field_name} contains out-of-range region_id {item} (region_count={region_count})"
            )
        if item not in seen:
            seen.add(item)
            parsed.append(item)
    return parsed


def _parse_color_rgb(value: Any, *, field_name: str = "color") -> List[int]:
    """Parse ``#RRGGBB`` or ``[r, g, b]`` into ``[r, g, b]`` ints in ``0..255``."""
    if isinstance(value, str):
        raw = value.strip().lstrip("#")
        if len(raw) == 3:
            raw = "".join(ch * 2 for ch in raw)
        if len(raw) == 6:
            try:
                return [int(raw[i : i + 2], 16) for i in (0, 2, 4)]
            except ValueError as exc:
                raise ValueError(f"Invalid hex {field_name}: {value!r}") from exc
        raise ValueError(f"Invalid hex {field_name}: {value!r} (expected #RRGGBB)")
    if isinstance(value, (list, tuple)) and len(value) == 3:
        channels: list[int] = []
        for ch in value:
            num = _parse_finite_float(ch, field_name=field_name)
            rounded = int(round(num))
            if not (0 <= rounded <= 255):
                raise ValueError(
                    f"RGB channel out of range 0..255 in {field_name}: {value!r}"
                )
            channels.append(rounded)
        return channels
    raise ValueError(
        f"Invalid {field_name}: {value!r} (expected '#RRGGBB' or [r, g, b])"
    )


def _rgb_to_hex(rgb: Optional[Sequence[Any]]) -> Optional[str]:
    if not rgb or len(rgb) < 3:
        return None
    try:
        r, g, b = (max(0, min(255, int(round(float(c))))) for c in rgb[:3])
        return f"#{r:02x}{g:02x}{b:02x}"
    except (TypeError, ValueError):
        return None


def _extract_region_color_hex(
    region: Dict[str, Any],
    *,
    keys: Sequence[str],
) -> Optional[str]:
    for key in keys:
        value = region.get(key)
        if value in (None, "", []):
            continue
        try:
            rgb = _parse_color_rgb(value, field_name=key)
            return _rgb_to_hex(rgb)
        except ValueError:
            continue
    return None


def _parse_bbox(value: Any, *, field_name: str = "bbox") -> Tuple[float, float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError(
            f"Invalid {field_name}: expected [x1, y1, x2, y2], got {value!r}"
        )
    coords = [_parse_finite_float(item, field_name=field_name) for item in value]
    x1, y1, x2, y2 = coords
    x1, x2 = min(x1, x2), max(x1, x2)
    y1, y2 = min(y1, y2), max(y1, y2)
    if x2 - x1 < 1.0 or y2 - y1 < 1.0:
        raise ValueError(
            f"Degenerate {field_name}: width and height must be >= 1px, got {value!r}"
        )
    return x1, y1, x2, y2


def _normalize_direction(value: Any) -> str:
    if hasattr(value, "value"):
        value = value.value
    token = str(value or "").strip().lower()
    mapped = _DIRECTION_TO_SHORT.get(token)
    if mapped is None:
        raise ValueError(
            f"Invalid direction: {value!r} (expected 'h', 'v', or 'auto')"
        )
    return mapped


def _normalize_alignment(value: Any) -> str:
    if hasattr(value, "value"):
        value = value.value
    token = str(value or "").strip().lower()
    if token not in _VALID_ALIGNMENTS:
        raise ValueError(
            f"Invalid alignment: {value!r} (expected one of {sorted(_VALID_ALIGNMENTS)})"
        )
    return token


def _source_bbox_from_lines(lines: Any) -> Optional[List[int]]:
    if not isinstance(lines, (list, tuple, np.ndarray)) or len(lines) == 0:
        return None
    try:
        arr = np.asarray(lines, dtype=np.float64).reshape(-1, 2)
    except (TypeError, ValueError):
        return None
    if arr.shape[0] == 0 or not np.all(np.isfinite(arr)):
        return None
    return [
        int(round(float(arr[:, 0].min()))),
        int(round(float(arr[:, 1].min()))),
        int(round(float(arr[:, 0].max()))),
        int(round(float(arr[:, 1].max()))),
    ]


def _region_world_polygon_and_bboxes(
    region: Dict[str, Any],
) -> Tuple[Optional[List[List[float]]], Optional[List[int]], Optional[List[int]]]:
    """Return ``(display_quad_world, display_bbox, source_bbox)`` for a region."""
    helpers = _get_desktop_helpers()
    source_bbox = _source_bbox_from_lines(region.get("lines"))
    safe_region = region if region.get("angle") is not None else {**region, "angle": 0.0}
    try:
        geom = helpers.RegionGeometryState.from_region_data(safe_region)
        # Compute true rotated world source_bbox from geom.polygons_local when available.
        world_src_pts: list[tuple[float, float]] = []
        for poly in getattr(geom, "polygons_local", None) or ():
            for px, py in poly:
                wx, wy = geom.local_to_world(float(px), float(py))
                if math.isfinite(wx) and math.isfinite(wy):
                    world_src_pts.append((wx, wy))
        if world_src_pts:
            source_bbox = [
                int(round(min(p[0] for p in world_src_pts))),
                int(round(min(p[1] for p in world_src_pts))),
                int(round(max(p[0] for p in world_src_pts))),
                int(round(max(p[1] for p in world_src_pts))),
            ]

        poly_local = geom.white_frame_polygon_local()
        if poly_local and len(poly_local) >= 4:
            quad_world = [
                list(geom.local_to_world(float(px), float(py)))
                for px, py in poly_local[:4]
            ]
            xs = [p[0] for p in quad_world]
            ys = [p[1] for p in quad_world]
            if all(math.isfinite(v) for v in (*xs, *ys)):
                display_bbox = [
                    int(round(min(xs))),
                    int(round(min(ys))),
                    int(round(max(xs))),
                    int(round(max(ys))),
                ]
                return quad_world, display_bbox, source_bbox
    except Exception:
        pass

    if source_bbox is not None:
        x1, y1, x2, y2 = source_bbox
        return (
            [[float(x1), float(y1)], [float(x2), float(y1)], [float(x2), float(y2)], [float(x1), float(y2)]],
            source_bbox,
            source_bbox,
        )
    return None, None, None


def _merge_adjacent_ruby_nodes(
    rich_doc: Any,
    *,
    target_ruby_texts: Optional[set[str]] = None,
) -> Any:
    """Merge consecutive identical ruby nodes produced when partially editing inside a ruby span."""
    if not isinstance(rich_doc, dict) or not isinstance(rich_doc.get("blocks"), list):
        return rich_doc
    for block in rich_doc["blocks"]:
        if not isinstance(block, dict) or not isinstance(block.get("inlines"), list):
            continue
        merged: list[Any] = []
        for node in block["inlines"]:
            if (
                merged
                and isinstance(node, dict)
                and isinstance(merged[-1], dict)
                and node.get("type") == "ruby"
                and merged[-1].get("type") == "ruby"
            ):
                prev_ruby_str = "".join(
                    str(r.get("text") or "")
                    for r in (merged[-1].get("text") or [])
                    if isinstance(r, dict)
                )
                cur_ruby_str = "".join(
                    str(r.get("text") or "")
                    for r in (node.get("text") or [])
                    if isinstance(r, dict)
                )
                if (
                    cur_ruby_str
                    and cur_ruby_str == prev_ruby_str
                    and (target_ruby_texts is None or cur_ruby_str in target_ruby_texts)
                    and node.get("text") == merged[-1].get("text")
                ):
                    merged[-1]["base"] = list(merged[-1].get("base") or []) + list(node.get("base") or [])
                    continue
            merged.append(node)
        block["inlines"] = merged
    return rich_doc


def _compute_text_diff_ops(pre_text: str, post_text: str) -> Optional[List[List[Any]]]:
    """Build ``sync_region_rich_translation`` ops via SequenceMatcher diff.

    Returns ``None`` when the strings share no unchanged characters (full rewrite),
    signaling that stale rich text styling should be dropped cleanly.
    """
    matcher = difflib.SequenceMatcher(None, pre_text, post_text, autojunk=False)
    opcodes = matcher.get_opcodes()
    if not any(tag == "equal" and i2 > i1 for tag, i1, i2, _, _ in opcodes):
        return None
    ops: list[list[Any]] = []
    shift = 0
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        removed_len = i2 - i1
        inserted = post_text[j1:j2]
        ops.append([i1 + shift, removed_len, inserted])
        shift += len(inserted) - removed_len
    return ops


def _decode_mask_raw(mask_raw_data: Any) -> Optional[np.ndarray]:
    if mask_raw_data is None:
        return None
    if isinstance(mask_raw_data, str):
        return decode_single_channel_mask_b64(mask_raw_data)
    if isinstance(mask_raw_data, np.ndarray):
        arr = mask_raw_data.astype(np.uint8, copy=False)
    elif isinstance(mask_raw_data, list):
        arr = np.asarray(mask_raw_data, dtype=np.uint8)
    else:
        return None
    if arr is None or arr.size == 0:
        return None
    if arr.ndim == 3:
        arr = arr[:, :, 0]
    elif arr.ndim != 2:
        arr = np.squeeze(arr)
        if arr.ndim != 2:
            return None
    return arr.astype(np.uint8, copy=False)


def _decode_rgba_overlay_b64(value: Any) -> Optional[np.ndarray]:
    if not isinstance(value, str) or not value:
        return None
    try:
        buf = np.frombuffer(base64.b64decode(value), dtype=np.uint8)
        bgra = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        if bgra is not None and bgra.ndim == 3 and bgra.shape[2] == 4:
            rgba = cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGBA)
            if np.any(rgba[..., 3]):
                return rgba
    except Exception as exc:
        logger.warning("Failed to decode RGBA overlay from JSON: %s", exc)
    return None


def _load_legacy_paint_overlay(
    image_path: str,
    *,
    path_allowed_fn: Optional[Callable[[str], bool]] = None,
) -> Optional[np.ndarray]:
    overlay_path = find_paint_overlay_path(image_path)
    if not overlay_path:
        return None
    if path_allowed_fn is not None and not path_allowed_fn(overlay_path):
        raise PermissionError(
            f"Access denied for paint_overlay {overlay_path!r}: outside allowed roots"
        )
    try:
        with Image.open(overlay_path) as img:
            img.load()
            rgba_img = img if img.mode == "RGBA" else img.convert("RGBA")
            arr = np.array(rgba_img, dtype=np.uint8, copy=True)
            if rgba_img is not img:
                rgba_img.close()
        if arr.ndim == 3 and arr.shape[2] == 4 and np.any(arr[..., 3]):
            return arr
    except Exception as exc:
        logger.warning("Failed to load legacy paint overlay %s: %s", overlay_path, exc)
    return None


def _compose_overlays_onto_base(
    base_rgb: np.ndarray,
    image_data: Dict[str, Any],
    source_path: str,
    *,
    source_alpha: Optional[np.ndarray] = None,
    path_allowed_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Composite paint, stamp, and paste overlays onto render base in editor order.

    Returns ``(composed_rgb, overlay_alpha)``. When ``source_alpha`` is provided
    (RGBA source image), composites using true RGBA source-over so strokes/patches
    over transparent margins keep their opacity and color without white fringing.
    """
    h, w = base_rgb.shape[:2]
    overlays: list[np.ndarray] = []

    paint_arr = _decode_rgba_overlay_b64(image_data.get("paint_overlay"))
    if paint_arr is None:
        paint_arr = _load_legacy_paint_overlay(source_path, path_allowed_fn=path_allowed_fn)
    if paint_arr is not None:
        overlays.append(paint_arr)

    stamp_arr = _decode_rgba_overlay_b64(image_data.get("stamp_overlay"))
    if stamp_arr is not None:
        overlays.append(stamp_arr)

    paste_raw = image_data.get("paste_overlays")
    if isinstance(paste_raw, list) and paste_raw:
        try:
            _ensure_desktop_qt_ui_on_path()
            from editor.paste_overlay_state import (  # type: ignore[import-not-found]
                compose_paste_overlays,
                parse_page_paste_overlays,
            )

            parsed = parse_page_paste_overlays({"paste_overlays": paste_raw})
            composed_paste = compose_paste_overlays(parsed, (w, h))
            if composed_paste is not None and np.any(composed_paste[..., 3]):
                overlays.append(composed_paste)
        except Exception as exc:
            logger.warning("Failed to compose paste_overlays for %s: %s", source_path, exc)

    if not overlays:
        return base_rgb, None

    if source_alpha is not None:
        alpha_base = np.asarray(source_alpha, dtype=np.float32)
        if alpha_base.ndim == 3:
            alpha_base = alpha_base[..., 0]
        if alpha_base.shape[:2] != (h, w):
            alpha_base = cv2.resize(alpha_base, (w, h), interpolation=cv2.INTER_NEAREST).astype(np.float32)
        composed_rgb = base_rgb.astype(np.float32, copy=True)
        composed_alpha = alpha_base[..., None]
        accumulated_ov_cov = np.zeros((h, w), dtype=np.float32)
        for overlay in overlays:
            if overlay.shape[:2] != (h, w):
                overlay = cv2.resize(overlay, (w, h), interpolation=cv2.INTER_NEAREST)
            ov_a = overlay[..., 3].astype(np.float32) / 255.0
            accumulated_ov_cov = ov_a + accumulated_ov_cov * (1.0 - ov_a)
            overlay_alpha = ov_a[..., None]
            base_cov = composed_alpha / 255.0
            out_alpha = overlay_alpha + base_cov * (1.0 - overlay_alpha)
            safe = np.maximum(out_alpha, 1e-6)
            blended = (
                overlay[..., :3].astype(np.float32) * overlay_alpha
                + composed_rgb * base_cov * (1.0 - overlay_alpha)
            ) / safe
            # Preserve white matte where both base and overlay remain fully transparent (avoid black fringe).
            composed_rgb = np.where(out_alpha > 1e-6, blended, composed_rgb)
            composed_alpha = out_alpha * 255.0
        accumulated_overlay_alpha = np.clip(np.round(accumulated_ov_cov * 255.0), 0, 255).astype(np.uint8)
        return np.clip(composed_rgb, 0, 255).astype(np.uint8), accumulated_overlay_alpha

    composed = base_rgb.astype(np.float32, copy=True)
    for overlay in overlays:
        if overlay.shape[:2] != (h, w):
            overlay = cv2.resize(overlay, (w, h), interpolation=cv2.INTER_NEAREST)
        alpha = overlay[..., 3:4].astype(np.float32) / 255.0
        composed = composed * (1.0 - alpha) + overlay[..., :3].astype(np.float32) * alpha
    return np.clip(composed, 0, 255).astype(np.uint8), None


def _select_page_entry(
    data: Any,
    source_path: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Select the page dict from a ``_translations.json`` payload (cross-machine safe)."""
    if not isinstance(data, dict) or not data:
        return None, None
    abs_source = os.path.abspath(source_path)
    if abs_source in data and isinstance(data[abs_source], dict):
        return abs_source, data[abs_source]
    target_key = _canonical_path_key(abs_source)
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        try:
            if _canonical_path_key(key) == target_key:
                return key, value
        except Exception:
            continue
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(value.get("regions"), list):
            return str(key), value
    first_key = next(iter(data))
    first_val = data[first_key]
    if isinstance(first_val, dict):
        return str(first_key), first_val
    if isinstance(first_val, list):
        # Legacy list-only JSON format: wrap in dict view without mutating caller data.
        return str(first_key), {"regions": first_val}
    return None, None


def _is_detect_only_page(page_data: Dict[str, Any]) -> bool:
    if not bool(page_data.get("detect_only", False)):
        return False
    # Align with ExportService (beta dc722e92): a non-empty refined mask clears detect_only state.
    if page_data.get("mask_raw") is not None:
        decoded_mask = _decode_mask_raw(page_data.get("mask_raw"))
        if decoded_mask is not None and bool(np.any(decoded_mask)):
            return False
    regions = page_data.get("regions") or []
    for region in regions:
        if isinstance(region, dict):
            trans = str(region.get("translation") or "").strip()
            if trans:
                return False
    return True


def _resolve_page_status(page_data: Optional[Dict[str, Any]]) -> str:
    if page_data is None:
        return "unprocessed"
    if _is_detect_only_page(page_data):
        return "detected"
    if bool(page_data.get("skip_translation_pending", False)):
        return "inpainted"
    return "translated"


def _resolve_valid_work_image_path(
    source_path: str,
    page_data: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Return ``editor_base`` work image only when page JSON confirms upscale/colorization."""
    work_image_path = find_work_image_path(source_path)
    if not work_image_path or not isinstance(page_data, dict):
        return None
    has_upscale = bool(page_data.get("upscale_ratio"))
    colorizer = page_data.get("colorizer")
    has_colorizer = bool(colorizer) and str(colorizer).strip().lower() != "none"
    return work_image_path if (has_upscale or has_colorizer) else None


def _resolve_region_coord_size(
    source_path: str,
    page_data: Optional[Dict[str, Any]],
    *,
    work_image_path: Optional[str] = None,
    inpainted_path: Optional[str] = None,
) -> Tuple[int, int]:
    """Resolve the pixel coordinate space ``(width, height)`` of ``page_data['regions']``."""
    if work_image_path and os.path.isfile(work_image_path):
        with open_pil_image(work_image_path, eager=False) as pil_img:
            return pil_img.size

    with open_pil_image(source_path, eager=False) as pil_img:
        src_w, src_h = pil_img.size

    if isinstance(page_data, dict) and page_data.get("upscale_ratio"):
        if inpainted_path and os.path.isfile(inpainted_path):
            with open_pil_image(inpainted_path, eager=False) as inp_img:
                inp_w, inp_h = inp_img.size
            if inp_w > src_w and inp_h > src_h:
                return inp_w, inp_h
        for mask_key in ("mask_raw", "detect_mask_raw"):
            if page_data.get(mask_key) is not None:
                m = _decode_mask_raw(page_data.get(mask_key))
                if m is not None and m.ndim == 2 and m.shape[1] > src_w and m.shape[0] > src_h:
                    return int(m.shape[1]), int(m.shape[0])
    return src_w, src_h


def _composite_pil_over_white(img: Image.Image) -> Image.Image:
    """Flatten RGBA/LA/P+transparency onto a solid white RGB canvas (no black fringe)."""
    if img.mode == "RGB":
        return img.copy()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        try:
            white = Image.new("RGB", rgba.size, (255, 255, 255))
            white.paste(rgba, mask=rgba.split()[3])
            return white
        finally:
            rgba.close()
    return img.convert("RGB")


def encode_image_preview_base64(
    image_path: str,
    *,
    max_side: int = 1280,
    image_format: str = "jpeg",
    jpeg_quality: int = 88,
    upscale_to_max_side: bool = False,
) -> Dict[str, Any]:
    """Encode an image as base64 JPEG (default, compact) or PNG for multimodal MCP preview."""
    fmt = str(image_format or "jpeg").strip().lower()
    if fmt in ("jpg", "jpeg"):
        pil_fmt = "JPEG"
        mime_type = "image/jpeg"
    elif fmt == "png":
        pil_fmt = "PNG"
        mime_type = "image/png"
    else:
        raise ValueError(f"Unsupported preview image_format {image_format!r}; expected 'jpeg' or 'png'")

    with open_pil_image(image_path, eager=True) as img:
        orig_w, orig_h = img.size
        if pil_fmt == "JPEG":
            work = _composite_pil_over_white(img)
        else:
            work = img.convert("RGB") if img.mode not in ("RGB", "RGBA") else img.copy()
    try:
        cur_max = max(work.size)
        if max_side > 0 and cur_max > 0:
            if cur_max > max_side:
                scale = max_side / float(cur_max)
            elif upscale_to_max_side and cur_max < max_side:
                scale = min(4.0, max_side / float(cur_max))
            else:
                scale = 1.0
            if scale != 1.0:
                new_size = (
                    max(1, int(round(work.size[0] * scale))),
                    max(1, int(round(work.size[1] * scale))),
                )
                resized = work.resize(new_size, Image.Resampling.LANCZOS)
                work.close()
                work = resized
        buf = io.BytesIO()
        if pil_fmt == "JPEG":
            work.save(buf, format="JPEG", quality=int(jpeg_quality), optimize=True)
        else:
            work.save(buf, format="PNG", optimize=True)
        return {
            "mime_type": mime_type,
            "data_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "width": work.size[0],
            "height": work.size[1],
            "original_width": orig_w,
            "original_height": orig_h,
        }
    finally:
        work.close()


def _save_zoomed_crop_preview(
    base_image_path: str,
    crop_bbox_coord: Tuple[float, float, float, float],
    output_path: str,
    *,
    coord_size: Optional[Tuple[int, int]] = None,
    target_max_side: int = 1280,
) -> Dict[str, Any]:
    """Crop ``crop_bbox_coord`` from ``base_image_path``, zoom up to ``target_max_side``, and save as JPEG."""
    with open_pil_image(base_image_path, eager=True) as pil_img:
        rgb = _composite_pil_over_white(pil_img)
    try:
        w, h = rgb.size
        scale_x = 1.0
        scale_y = 1.0
        if coord_size is not None and coord_size[0] > 0 and coord_size[1] > 0:
            if (int(coord_size[0]), int(coord_size[1])) != (w, h):
                scale_x = float(w) / float(coord_size[0])
                scale_y = float(h) / float(coord_size[1])

        x1 = max(0, min(w - 1, int(math.floor(crop_bbox_coord[0] * scale_x))))
        y1 = max(0, min(h - 1, int(math.floor(crop_bbox_coord[1] * scale_y))))
        x2 = max(0, min(w, int(math.ceil(crop_bbox_coord[2] * scale_x))))
        y2 = max(0, min(h, int(math.ceil(crop_bbox_coord[3] * scale_y))))
        if x2 - x1 < 2 or y2 - y1 < 2:
            raise ValueError(
                f"Crop region {list(crop_bbox_coord)} lies outside image bounds ({w}x{h})"
            )

        cropped = rgb.crop((x1, y1, x2, y2))
        try:
            cw, ch = cropped.size
            cur_max = max(cw, ch)
            if target_max_side > 0 and cur_max > 0:
                scale = (
                    target_max_side / float(cur_max)
                    if cur_max > target_max_side
                    else min(4.0, target_max_side / float(cur_max))
                )
                if abs(scale - 1.0) > 1e-3:
                    resized = cropped.resize(
                        (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                        Image.Resampling.LANCZOS,
                    )
                    cropped.close()
                    cropped = resized

            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            fd, temp_path = tempfile.mkstemp(
                dir=os.path.dirname(os.path.abspath(output_path)),
                prefix=f".{os.path.basename(output_path)}.",
                suffix=".tmp",
            )
            os.close(fd)
            try:
                cropped.save(temp_path, format="JPEG", quality=90, optimize=True)
                _atomic_replace_file(temp_path, output_path)
            except BaseException:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
                raise
            return {
                "crop_path": os.path.abspath(output_path),
                "crop_bbox_used": [x1, y1, x2, y2],
                "crop_image_size": [cropped.size[0], cropped.size[1]],
            }
        finally:
            cropped.close()
    finally:
        rgb.close()


def _draw_numbered_overlay(
    base_image_path: str,
    indexed_regions: Sequence[Tuple[int, Dict[str, Any]]],
    output_path: str,
    *,
    coord_size: Optional[Tuple[int, int]] = None,
    max_side: Optional[int] = _OVERLAY_PREVIEW_MAX_SIDE,
) -> Dict[str, Any]:
    """Render high-contrast numbered ``#0, #1, ...`` bounding boxes onto ``base_image_path``."""
    with open_pil_image(base_image_path, eager=True) as pil_img:
        # Use load_image so transparent RGBA backgrounds composite onto white instead of black.
        canvas_rgb, _ = load_image(pil_img)
        canvas_rgb = np.array(canvas_rgb, dtype=np.uint8, copy=True)

    orig_h, orig_w = canvas_rgb.shape[:2]
    h, w = orig_h, orig_w
    if max_side is not None and int(max_side) > 0 and max(orig_w, orig_h) > int(max_side):
        resize_ratio = float(max_side) / float(max(orig_w, orig_h))
        w = max(1, int(round(orig_w * resize_ratio)))
        h = max(1, int(round(orig_h * resize_ratio)))
        canvas_rgb = cv2.resize(canvas_rgb, (w, h), interpolation=cv2.INTER_AREA)

    ref_w, ref_h = orig_w, orig_h
    if coord_size is not None and coord_size[0] > 0 and coord_size[1] > 0:
        ref_w, ref_h = int(coord_size[0]), int(coord_size[1])
    scale_x = float(w) / float(ref_w) if ref_w > 0 else 1.0
    scale_y = float(h) / float(ref_h) if ref_h > 0 else 1.0
    canvas_bgr = cv2.cvtColor(canvas_rgb, cv2.COLOR_RGB2BGR)

    scale = max(0.85, min(w, h) / 1100.0)
    border_thick = max(2, int(round(2.5 * scale)))
    halo_thick = border_thick + max(2, int(round(2.5 * scale)))
    font_face = cv2.FONT_HERSHEY_DUPLEX
    font_scale = max(0.55, 0.72 * scale)
    text_thick = max(1, int(round(1.6 * scale)))
    pad_x = max(5, int(round(6 * scale)))
    pad_y = max(4, int(round(5 * scale)))

    placed_badges: list[tuple[int, int, int, int]] = []

    def _overlaps_any(rect: tuple[int, int, int, int]) -> bool:
        ax1, ay1, ax2, ay2 = rect
        for bx1, by1, bx2, by2 in placed_badges:
            if ax1 < bx2 and ax2 > bx1 and ay1 < by2 and ay2 > by1:
                return True
        return False

    drawn_count = 0
    for idx, region in indexed_regions:
        if not isinstance(region, dict):
            continue
        quad_world, display_bbox, _ = _region_world_polygon_and_bboxes(region)
        if quad_world is None or display_bbox is None:
            continue
        if scale_x != 1.0 or scale_y != 1.0:
            quad_world = [[p[0] * scale_x, p[1] * scale_y] for p in quad_world]
            display_bbox = [
                int(round(display_bbox[0] * scale_x)),
                int(round(display_bbox[1] * scale_y)),
                int(round(display_bbox[2] * scale_x)),
                int(round(display_bbox[3] * scale_y)),
            ]

        r, g, b = _OVERLAY_PALETTE_RGB[idx % len(_OVERLAY_PALETTE_RGB)]
        color_bgr = (b, g, r)
        pts = np.round(np.asarray(quad_world, dtype=np.float64)).astype(np.int32).reshape((-1, 1, 2))

        # Dual-stroke outline: white + dark halo + vivid inner line for legibility on dark or light art.
        cv2.polylines(canvas_bgr, [pts], True, (255, 255, 255), halo_thick + 2, lineType=cv2.LINE_AA)
        cv2.polylines(canvas_bgr, [pts], True, (20, 20, 20), halo_thick, lineType=cv2.LINE_AA)
        cv2.polylines(canvas_bgr, [pts], True, color_bgr, border_thick, lineType=cv2.LINE_AA)

        label = f"#{idx}"
        (tw, th), baseline = cv2.getTextSize(label, font_face, font_scale, text_thick)
        badge_w = tw + pad_x * 2
        badge_h = th + baseline + pad_y * 2

        bx1_raw, by1_raw, bx2_raw, by2_raw = display_bbox
        candidates = [
            (bx1_raw, by1_raw - badge_h - 2),
            (bx1_raw, by1_raw + 2),
            (bx2_raw - badge_w, by1_raw - badge_h - 2),
            (bx1_raw, by2_raw + 2),
            (bx2_raw + 2, by1_raw),
            (bx1_raw - badge_w - 2, by1_raw),
        ]
        chosen_rect = None
        for cx1, cy1 in candidates:
            clamped_x1 = max(2, min(w - badge_w - 2, int(cx1)))
            clamped_y1 = max(2, min(h - badge_h - 2, int(cy1)))
            cand_rect = (clamped_x1, clamped_y1, clamped_x1 + badge_w, clamped_y1 + badge_h)
            if not _overlaps_any(cand_rect):
                chosen_rect = cand_rect
                break
        if chosen_rect is None:
            clamped_x1 = max(2, min(w - badge_w - 2, int(bx1_raw)))
            clamped_y1 = max(2, min(h - badge_h - 2, int(by1_raw)))
            for step in range(1, 8):
                ny1 = max(2, min(h - badge_h - 2, clamped_y1 + step * (badge_h + 2)))
                cand_rect = (clamped_x1, ny1, clamped_x1 + badge_w, ny1 + badge_h)
                if not _overlaps_any(cand_rect):
                    chosen_rect = cand_rect
                    break
            if chosen_rect is None:
                chosen_rect = (clamped_x1, clamped_y1, clamped_x1 + badge_w, clamped_y1 + badge_h)

        placed_badges.append(chosen_rect)
        rx1, ry1, rx2, ry2 = chosen_rect
        # Semi-transparent badge fill keeps any tight/missed text behind the badge readable
        # while high-contrast white-on-dark-outline text keeps the #N label crisp.
        badge_roi = canvas_bgr[ry1:ry2, rx1:rx2]
        if badge_roi.size > 0:
            fill_alpha = 0.65
            overlay_color = np.full_like(badge_roi, color_bgr, dtype=np.uint8)
            canvas_bgr[ry1:ry2, rx1:rx2] = cv2.addWeighted(
                overlay_color, fill_alpha, badge_roi, 1.0 - fill_alpha, 0.0
            )
        cv2.rectangle(canvas_bgr, (rx1 - 1, ry1 - 1), (rx2 + 1, ry2 + 1), (255, 255, 255), 1, lineType=cv2.LINE_AA)
        cv2.rectangle(canvas_bgr, (rx1, ry1), (rx2, ry2), (20, 20, 20), 1, lineType=cv2.LINE_AA)
        text_org = (rx1 + pad_x, ry1 + pad_y + th)
        cv2.putText(canvas_bgr, label, (text_org[0] + 1, text_org[1] + 1), font_face, font_scale, (0, 0, 0), text_thick + 2, cv2.LINE_AA)
        cv2.putText(canvas_bgr, label, text_org, font_face, font_scale, (0, 0, 0), text_thick + 2, cv2.LINE_AA)
        cv2.putText(canvas_bgr, label, text_org, font_face, font_scale, (255, 255, 255), text_thick, cv2.LINE_AA)
        drawn_count += 1

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    out_rgb = cv2.cvtColor(canvas_bgr, cv2.COLOR_BGR2RGB)
    out_pil = Image.fromarray(out_rgb)
    fd, temp_path = tempfile.mkstemp(
        dir=os.path.dirname(os.path.abspath(output_path)),
        prefix=f".{os.path.basename(output_path)}.",
        suffix=".tmp",
    )
    os.close(fd)
    out_ext = os.path.splitext(output_path)[1].lower()
    try:
        if out_ext in (".jpg", ".jpeg"):
            out_pil.save(temp_path, format="JPEG", quality=_OVERLAY_JPEG_QUALITY, optimize=True)
        else:
            out_pil.save(temp_path, format="PNG")
        _atomic_replace_file(temp_path, output_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    finally:
        out_pil.close()

    return {
        "overlay_path": os.path.abspath(output_path),
        "drawn_regions": drawn_count,
        "image_size": [w, h],
    }


def _safe_config_section(cls: Any, section_dict: Any, name: str) -> Any:
    """Validate a Pydantic config section with per-field recovery on partial invalid/null entries."""
    if not isinstance(section_dict, dict):
        return cls()
    valid = set(cls.model_fields.keys())
    filtered = {k: v for k, v in section_dict.items() if k in valid and v is not None}
    try:
        return cls(**filtered)
    except Exception as exc:
        kept: Dict[str, Any] = {}
        for k, v in filtered.items():
            try:
                cls(**{**kept, k: v})
                kept[k] = v
            except Exception:
                logger.warning("Ignoring invalid %s.%s config value (%r)", name, k, v)
        logger.warning("Partially recovered %s config after validation error (%s)", name, exc)
        return cls(**kept)


def _build_render_config(
    raw_config: Dict[str, Any],
    *,
    skip_font_scaling: bool,
    path_allowed_fn: Optional[Callable[[str], bool]] = None,
    is_caller_config: bool = False,
) -> Config:
    """Build a ``manga_translator.config.Config`` for headless local Qt rendering."""
    project_root = get_application_dir()
    render_dict = dict(raw_config.get("render") or {})
    if "direction" in render_dict and render_dict["direction"] is not None:
        dir_token = str(getattr(render_dict["direction"], "value", render_dict["direction"])).strip().lower()
        render_dict["direction"] = _DIRECTION_TO_CONFIG.get(dir_token, "auto")

    for font_key in ("font_family", "outside_bubble_font_family"):
        if render_dict.get(font_key) is not None:
            render_dict[font_key] = _sanitize_font_family_value(
                render_dict[font_key],
                field_name=f"render.{font_key}",
                project_root=project_root,
                path_allowed_fn=path_allowed_fn,
                is_caller_config=is_caller_config,
            )

    # Never invoke remote AI image-generation renderers during fast local re-render.
    raw_renderer = render_dict.get("renderer")
    renderer_val = str(getattr(raw_renderer, "value", raw_renderer) or "default").strip().lower()
    if renderer_val in ("openai_renderer", "gemini_renderer"):
        logger.info(
            "Overriding renderer=%s to 'default' for local offscreen rerender_page",
            renderer_val,
        )
        enforced_renderer = Renderer.default
    elif renderer_val == "none":
        enforced_renderer = Renderer.none
    else:
        enforced_renderer = Renderer.default
    render_dict["renderer"] = enforced_renderer

    render_cfg = _safe_config_section(RenderConfig, render_dict, "render")
    render_overrides: Dict[str, Any] = {
        "renderer": enforced_renderer,
        # Preserve per-region text colors rather than overwriting with a global override.
        "font_color": None,
    }
    if skip_font_scaling:
        render_overrides["disable_auto_wrap"] = True
        # Prevent ModelScope network downloads for semantic_linebreak when layout scaling is skipped.
        render_overrides["semantic_linebreak"] = False
    render_cfg = render_cfg.model_copy(update=render_overrides)

    translator_raw = dict(raw_config.get("translator") or {})
    target_lang = translator_raw.get("target_lang") or "CHS"
    translator_cfg = TranslatorConfig(translator="none", target_lang=target_lang)

    cli_dict = dict(raw_config.get("cli") or {})
    cli_dict["replace_translation"] = False
    cli_dict["export_editable_psd"] = False
    cli_dict["verbose"] = False

    return Config(
        render=render_cfg,
        translator=translator_cfg,
        upscale=UpscaleConfig(upscale_ratio=None),
        colorizer=ColorizerConfig(colorizer="none"),
        inpainter=_safe_config_section(InpainterConfig, raw_config.get("inpainter"), "inpainter"),
        cli=_safe_config_section(CliConfig, cli_dict, "cli"),
    )


def _apply_skip_translation_overrides(raw_config: Dict[str, Any]) -> Dict[str, Any]:
    """Return a deep copy of ``raw_config`` configured for local OCR/text-color/mask/inpainting without external translation."""
    patched = copy.deepcopy(raw_config)

    translator_cfg = dict(patched.get("translator") or {})
    translator_cfg["translator"] = "original"
    translator_cfg["enable_post_translation_check"] = False
    translator_cfg["convert_to_traditional"] = False
    translator_cfg["convert_to_simplified"] = False
    translator_cfg["extract_glossary"] = False
    translator_cfg["no_text_lang_skip"] = True
    translator_cfg.pop("high_quality_prompt_path", None)
    patched["translator"] = translator_cfg

    render_cfg = dict(patched.get("render") or {})
    # Guarantee local inpainting runs (bypassing AI renderer bypass) and skip wasted text rendering on OCR placeholders.
    render_cfg["renderer"] = "none"
    render_cfg["semantic_linebreak"] = False
    patched["render"] = render_cfg

    patched.pop("post_dict", None)
    if isinstance(patched.get("cli"), dict):
        cli_cfg = dict(patched["cli"])
        cli_cfg.pop("post_dict", None)
        patched["cli"] = cli_cfg
    return patched


def _extract_configured_fonts(raw_config: Dict[str, Any]) -> Dict[str, str]:
    """Extract configured main and outside-bubble Qt font family names (ignoring filesystem paths)."""
    render_cfg = raw_config.get("render") if isinstance(raw_config.get("render"), dict) else {}
    out: Dict[str, str] = {}
    for key in ("font_family", "outside_bubble_font_family"):
        raw_val = str(render_cfg.get(key) or "").strip()
        if not raw_val:
            out[key] = ""
            continue
        looks_like_path = (
            "/" in raw_val
            or "\\" in raw_val
            or ".." in raw_val
            or os.path.isabs(raw_val)
            or (len(raw_val) >= 2 and raw_val[1] == ":" and raw_val[0].isalpha())
        )
        out[key] = "" if looks_like_path else raw_val
    return out


def _build_skip_translation_render_hints(raw_config: Dict[str, Any]) -> Dict[str, Any]:
    """Summarize user's native layout/wrapping config so external agents match native MTU typesetting."""
    render_cfg = raw_config.get("render") if isinstance(raw_config.get("render"), dict) else {}
    translator_cfg = (
        raw_config.get("translator") if isinstance(raw_config.get("translator"), dict) else {}
    )
    disable_auto_wrap = bool(render_cfg.get("disable_auto_wrap", False))
    layout_mode = str(render_cfg.get("layout_mode") or "smart_scaling")
    page_font_consistency = bool(render_cfg.get("page_font_consistency", False))
    remove_linebreak_punctuation = bool(render_cfg.get("remove_linebreak_punctuation", False))
    target_lang = str(translator_cfg.get("target_lang") or "CHS")
    active_glossary = _resolve_active_glossary_name(raw_config)
    configured_fonts = _extract_configured_fonts(raw_config)
    return {
        "target_lang": target_lang,
        "active_glossary": active_glossary,
        "font_family": configured_fonts["font_family"],
        "outside_bubble_font_family": configured_fonts["outside_bubble_font_family"],
        "disable_auto_wrap": disable_auto_wrap,
        "layout_mode": layout_mode,
        "page_font_consistency": page_font_consistency,
        "remove_linebreak_punctuation": remove_linebreak_punctuation,
        "recommended_edit_rules": (
            "Call manage_glossary(action='list'/'read') before translating to follow the manga's "
            "system_prompt style rules and glossary (and manage_glossary(action='merge') afterward to save new terms). "
            "Only set 'translation' in edit_regions; do NOT override native 'alignment', 'font_size', "
            "or 'font_family' unless a post-render visual inspection shows an actual defect. "
            + (
                "Because disable_auto_wrap=true, insert natural semantic '\\n' line breaks matching each "
                "region's estimated_line_count and bubble shape (avoid splitting words mid-phrase)."
                if disable_auto_wrap
                else "Auto-wrap is enabled; only insert '\\n' where explicit line breaks improve readability."
            )
        ),
        "recommended_rerender_args": {
            "auto_scale_font": True,
            "apply_text_replacements": True,
        },
    }


def _extract_estimated_line_count(region: Dict[str, Any]) -> Optional[int]:
    val = region.get("estimated_line_count")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) >= 1:
        return int(val)
    return None


def _build_full_pipeline_config(
    raw_config: Dict[str, Any],
    *,
    mode: Optional[WorkflowMode] = None,
    path_allowed_fn: Optional[Callable[[str], bool]] = None,
    is_caller_config: bool = False,
) -> Config:
    """Build a full ``manga_translator.config.Config`` matching Desktop UI (``app_logic.py``)."""
    project_root = get_application_dir()
    explicit_keys = {"render", "upscale", "translator", "detector", "colorizer", "inpainter", "ocr", "cli"}
    remaining_config = {
        k: v
        for k, v in raw_config.items()
        if k in Config.model_fields and k not in explicit_keys and v is not None
    }

    render_dict = dict(raw_config.get("render") or {})
    if "direction" in render_dict and render_dict["direction"] is not None:
        dir_token = str(getattr(render_dict["direction"], "value", render_dict["direction"])).strip().lower()
        render_dict["direction"] = _DIRECTION_TO_CONFIG.get(dir_token, "auto")
    for font_key in ("font_family", "outside_bubble_font_family"):
        if render_dict.get(font_key) is not None:
            render_dict[font_key] = _sanitize_font_family_value(
                render_dict[font_key],
                field_name=f"render.{font_key}",
                project_root=project_root,
                path_allowed_fn=path_allowed_fn,
                is_caller_config=is_caller_config,
            )

    translator_dict = dict(raw_config.get("translator") or {})
    # Preserve legacy translator.use_custom_api_params before TranslatorConfig strips unknown fields.
    if (
        "use_custom_api_params" in translator_dict
        and translator_dict["use_custom_api_params"] is not None
        and "use_custom_api_params" not in remaining_config
    ):
        remaining_config["use_custom_api_params"] = bool(translator_dict.pop("use_custom_api_params"))

    if is_caller_config and path_allowed_fn is not None:
        # Prevent untrusted caller config_path from redirecting host .env API keys to another endpoint.
        for secret_key in _CALLER_CONFIG_STRIPPED_TRANSLATOR_KEYS:
            translator_dict.pop(secret_key, None)

    hq_prompt_path = translator_dict.get("high_quality_prompt_path")
    resolved_prompt = _validate_config_auxiliary_file(
        hq_prompt_path,
        field_name="translator.high_quality_prompt_path",
        project_root=project_root,
        path_allowed_fn=path_allowed_fn,
        is_caller_config=is_caller_config,
    )
    if resolved_prompt is not None:
        translator_dict["high_quality_prompt_path"] = resolved_prompt
    if path_allowed_fn is not None and bool(translator_dict.get("extract_glossary", False)):
        if not resolved_prompt or not path_allowed_fn(resolved_prompt):
            # Never allow glossary extraction writes outside allowed_roots.
            translator_dict["extract_glossary"] = False

    upscale_dict = dict(raw_config.get("upscale") or {})
    if "upscale_ratio" in upscale_dict:
        ratio_val = upscale_dict["upscale_ratio"]
        if ratio_val in (None, "", "不使用"):
            upscale_dict["upscale_ratio"] = None
        elif isinstance(ratio_val, str) and ratio_val in ("x2", "x4", "DAT2 x4"):
            upscale_dict["upscale_ratio"] = ratio_val
        else:
            try:
                upscale_dict["upscale_ratio"] = int(ratio_val)
            except (TypeError, ValueError):
                upscale_dict["upscale_ratio"] = None

    cli_dict = dict(raw_config.get("cli") or {})
    if mode is not None:
        apply_workflow_mode_to_cli(cli_dict, mode)
    # Never invoke interactive Photoshop COM automation or write out-of-root verbose debug dumps.
    cli_dict["export_editable_psd"] = False
    cli_dict["verbose"] = False

    return Config(
        render=_safe_config_section(RenderConfig, render_dict, "render"),
        upscale=_safe_config_section(UpscaleConfig, upscale_dict, "upscale"),
        translator=_safe_config_section(TranslatorConfig, translator_dict, "translator"),
        detector=_safe_config_section(DetectorConfig, raw_config.get("detector"), "detector"),
        colorizer=_safe_config_section(ColorizerConfig, raw_config.get("colorizer"), "colorizer"),
        inpainter=_safe_config_section(InpainterConfig, raw_config.get("inpainter"), "inpainter"),
        ocr=_safe_config_section(OcrConfig, raw_config.get("ocr"), "ocr"),
        cli=_safe_config_section(CliConfig, cli_dict, "cli"),
        **remaining_config,
    )


def _build_translator_params(
    raw_config: Dict[str, Any],
    *,
    mode: WorkflowMode,
    use_gpu: Optional[bool] = None,
    path_allowed_fn: Optional[Callable[[str], bool]] = None,
    is_caller_config: bool = False,
) -> Dict[str, Any]:
    """Build ``MangaTranslator(params=...)`` dict aligned with ``app_logic.py`` and ``workflow_stages``."""
    project_root = get_application_dir()
    params: Dict[str, Any] = {
        k: copy.deepcopy(v)
        for k, v in raw_config.items()
        if v is not None and k not in _FORBIDDEN_TRANSLATOR_PARAM_KEYS
    }
    cli_section = raw_config.get("cli")
    cli_copy: Dict[str, Any] = (
        {
            k: copy.deepcopy(v)
            for k, v in cli_section.items()
            if v is not None and k not in _FORBIDDEN_TRANSLATOR_PARAM_KEYS
        }
        if isinstance(cli_section, dict)
        else {}
    )

    # Validate pre_dict / post_dict file references against sandbox boundaries.
    for container in (params, cli_copy):
        for dict_key in ("pre_dict", "post_dict"):
            if dict_key in container:
                resolved_dict = _validate_config_auxiliary_file(
                    container.get(dict_key),
                    field_name=dict_key,
                    project_root=project_root,
                    path_allowed_fn=path_allowed_fn,
                    is_caller_config=is_caller_config,
                )
                if resolved_dict is not None:
                    container[dict_key] = resolved_dict
                else:
                    container.pop(dict_key, None)

    apply_workflow_mode_to_cli(cli_copy, mode)
    cli_copy["save_text"] = True
    cli_copy["export_editable_psd"] = False
    cli_copy["verbose"] = False
    if use_gpu is not None:
        cli_copy["use_gpu"] = bool(use_gpu)

    # Mirror non-None cli keys onto top-level params because MangaTranslator.__init__ reads top-level params.
    params["cli"] = cli_copy
    for key, value in cli_copy.items():
        if value is not None and key not in _FORBIDDEN_TRANSLATOR_PARAM_KEYS:
            params[key] = value
    for flag in WORKFLOW_CLI_FLAGS:
        params[flag] = bool(cli_copy.get(flag, False))

    render_section = raw_config.get("render")
    if isinstance(render_section, dict) and render_section.get("font_family"):
        params["font_family"] = render_section["font_family"]

    params["save_text"] = True
    params["export_editable_psd"] = False
    params["verbose"] = False
    if use_gpu is not None:
        params["use_gpu"] = bool(use_gpu)
    return params


_DOTENV_RELOAD_LOCK = threading.Lock()
_DOTENV_RELOAD_STATE: Dict[str, Any] = {
    "path": None,
    "signature": None,
    "values": {},
    "managed_keys": set(),
}


def _stat_dotenv_signature(env_path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(env_path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _sync_dotenv_file_into_environ(env_path: str) -> bool:
    """Hot-reload ``env_path`` into ``os.environ`` whenever its ``(mtime_ns, size)`` changes.

    Only updates/removes keys that were loaded from ``.env`` (never clobbering keys
    explicitly overridden in the process environment by ``mcp_config.json`` or caller shell).
    Returns ``True`` if ``os.environ`` was updated.
    """
    norm_path = os.path.abspath(os.path.normpath(env_path))
    with _DOTENV_RELOAD_LOCK:
        sig = _stat_dotenv_signature(norm_path)
        same_path = _DOTENV_RELOAD_STATE["path"] == norm_path
        if same_path and _DOTENV_RELOAD_STATE["signature"] == sig:
            return False

        prev_values: Dict[str, str] = dict(_DOTENV_RELOAD_STATE["values"]) if same_path else {}
        managed_keys: set[str] = set(_DOTENV_RELOAD_STATE["managed_keys"]) if same_path else set()

        new_values: Dict[str, str] = {}
        if sig is not None:
            try:
                new_values = read_dotenv_file(norm_path)
            except Exception as exc:
                logger.warning("Failed to reload .env file %s: %s", norm_path, exc)
                return False

        updated = False
        if not same_path:
            # First time observing this .env path: identify keys that are either absent or
            # equal to the .env value (already loaded at package import by manga_translator.__init__)
            # so later edits to .env hot-reload them without overwriting external env overrides.
            for key, value in new_values.items():
                cur = os.environ.get(key)
                if cur is None:
                    os.environ[key] = value
                    managed_keys.add(key)
                    updated = True
                elif cur == value:
                    managed_keys.add(key)
        else:
            # Remove keys deleted from .env if they were file-managed and not externally modified.
            for key, old_val in prev_values.items():
                if key not in new_values and key in managed_keys:
                    if os.environ.get(key) == old_val:
                        os.environ.pop(key, None)
                        updated = True
                    managed_keys.discard(key)

            # Apply added / modified keys from .env unless externally pinned.
            for key, new_val in new_values.items():
                cur = os.environ.get(key)
                if key in managed_keys or cur is None or (key in prev_values and cur == prev_values[key]):
                    managed_keys.add(key)
                    if cur != new_val:
                        os.environ[key] = new_val
                        updated = True

        _DOTENV_RELOAD_STATE["path"] = norm_path
        _DOTENV_RELOAD_STATE["signature"] = sig
        _DOTENV_RELOAD_STATE["values"] = dict(new_values)
        _DOTENV_RELOAD_STATE["managed_keys"] = managed_keys
        return updated


def _reset_dotenv_reload_state() -> None:
    """Reset module-level ``.env`` hot-reload state (for deterministic unit testing)."""
    with _DOTENV_RELOAD_LOCK:
        _DOTENV_RELOAD_STATE["path"] = None
        _DOTENV_RELOAD_STATE["signature"] = None
        _DOTENV_RELOAD_STATE["values"] = {}
        _DOTENV_RELOAD_STATE["managed_keys"] = set()


# Capture initial .env baseline right after import so edits made before the first Phase 2 call
# are detected as modifications and hot-reloaded on the very first run.
try:
    _startup_env_path = os.environ.get(APP_DOTENV_PATH_ENV) or os.path.join(
        get_application_dir(), ".env"
    )
    if os.path.isfile(_startup_env_path):
        _sync_dotenv_file_into_environ(_startup_env_path)
except Exception:
    pass


def _prepare_phase2_runtime_env(raw_config: Dict[str, Any]) -> None:
    """Anchor & hot-reload ``.env`` on ``mtime`` change and apply ``app.use_system_proxy``."""
    default_env_path = os.path.join(get_application_dir(), ".env")
    os.environ.setdefault(APP_DOTENV_PATH_ENV, default_env_path)
    env_path = os.environ.get(APP_DOTENV_PATH_ENV) or default_env_path
    _sync_dotenv_file_into_environ(env_path)
    app_cfg = raw_config.get("app") if isinstance(raw_config.get("app"), dict) else {}
    if "use_system_proxy" in app_cfg and app_cfg["use_system_proxy"] is not None:
        try:
            set_system_proxy_enabled(bool(app_cfg["use_system_proxy"]))
        except Exception as exc:
            logger.warning("Failed to apply use_system_proxy setting: %s", exc)


async def _cleanup_translator_tasks(translator: Any) -> None:
    """Cancel any lingering background cleanup task spawned by ``MangaTranslator``."""
    task = getattr(translator, "_detector_cleanup_task", None)
    if task is None:
        return
    if not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Ignoring error while cancelling translator cleanup task: %s", exc)
    try:
        setattr(translator, "_detector_cleanup_task", None)
    except Exception:
        pass


def _build_inpaint_world_blocks(
    regions_data: Sequence[Dict[str, Any]],
    cfg: Config,
) -> Tuple[List[TextBlock], int]:
    """Build world-space ``TextBlock``s for mask refinement & inpainting.

    Mirrors ``_run_translate_from_boxes_preprocess`` by resolving rotated lines and
    custom editor white frames into world-space polygons via ``resolve_saved_region_world_lines``.
    """
    blocks: list[TextBlock] = []
    skipped = 0
    default_target_lang = getattr(cfg.translator, "target_lang", None) or "CHS"
    for orig_idx, raw_region in enumerate(regions_data):
        if not isinstance(raw_region, dict):
            skipped += 1
            continue
        try:
            world_lines, is_custom_box = resolve_saved_region_world_lines(raw_region)
            if world_lines is None or len(world_lines) == 0:
                skipped += 1
                continue
            font_size_raw = raw_region.get("font_size")
            if isinstance(font_size_raw, (int, float)) and not isinstance(font_size_raw, bool) and float(font_size_raw) > 0:
                font_size = int(round(float(font_size_raw)))
            else:
                box_h = float(np.max(world_lines[:, :, 1]) - np.min(world_lines[:, :, 1]))
                font_size = max(12, min(int(round(box_h * 0.8)), 128))
            src_text = str(raw_region.get("text") or "")
            texts_raw = raw_region.get("texts")
            texts = [str(t) for t in texts_raw] if (isinstance(texts_raw, list) and texts_raw) else [src_text]
            block = TextBlock(
                lines=world_lines.astype(np.float64),
                texts=texts,
                font_size=font_size,
                angle=0.0,
                target_lang=str(raw_region.get("target_lang") or default_target_lang),
            )
            block._is_custom_box = bool(is_custom_box)
            block._agent_region_idx = orig_idx
            blocks.append(block)
        except Exception as exc:
            logger.warning("Failed to resolve world box for inpainting: %s", exc)
            skipped += 1
            continue
    return blocks, skipped


def _clip_mask_to_text_blocks(
    mask: np.ndarray,
    text_blocks: Sequence[TextBlock],
    *,
    pad_px: int = 16,
) -> np.ndarray:
    """Keep only mask pixels inside padded polygons of current ``text_blocks``."""
    h, w = mask.shape[:2]
    keep = np.zeros((h, w), dtype=np.uint8)
    for block in text_blocks:
        lines = getattr(block, "lines", None)
        if lines is None:
            continue
        try:
            arr = np.asarray(lines, dtype=np.float64)
            if arr.ndim == 2 and arr.shape == (4, 2):
                arr = arr.reshape(1, 4, 2)
            for poly in arr:
                pts = np.round(poly).astype(np.int32).reshape((-1, 1, 2))
                cv2.fillPoly(keep, [pts], 255)
        except Exception:
            continue
    if pad_px > 0 and np.any(keep):
        k = pad_px * 2 + 1
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        keep = cv2.dilate(keep, kernel, iterations=1)
    return np.where((mask > 0) & (keep > 0), 255, 0).astype(np.uint8)


def _block_world_polygon_mask(
    block: TextBlock,
    img_shape: Tuple[int, int],
) -> np.ndarray:
    img_h, img_w = int(img_shape[0]), int(img_shape[1])
    poly_mask = np.zeros((img_h, img_w), dtype=np.uint8)
    lines = getattr(block, "lines", None)
    if lines is None or img_h <= 0 or img_w <= 0:
        return poly_mask
    try:
        arr = np.asarray(lines, dtype=np.float64)
        if arr.ndim == 2 and arr.shape == (4, 2):
            arr = arr.reshape(1, 4, 2)
        for poly in arr:
            pts = np.round(poly).astype(np.int32).reshape((-1, 1, 2))
            pts[:, :, 0] = np.clip(pts[:, :, 0], 0, img_w - 1)
            pts[:, :, 1] = np.clip(pts[:, :, 1], 0, img_h - 1)
            cv2.fillPoly(poly_mask, [pts], 255)
    except Exception:
        pass
    return poly_mask


def _partition_refined_mask_blocks(
    preserved_mask: np.ndarray,
    text_blocks: Sequence[TextBlock],
    *,
    min_covered_pixels: int = 16,
) -> Tuple[List[TextBlock], List[TextBlock]]:
    """Split blocks into already-covered vs newly-added/moved/expanded blocks."""
    img_h, img_w = preserved_mask.shape[:2]
    covered: list[TextBlock] = []
    uncovered: list[TextBlock] = []
    for block in text_blocks:
        poly_mask = _block_world_polygon_mask(block, (img_h, img_w))
        if not np.any(poly_mask):
            continue
        existing_in_poly = (preserved_mask > 0) & (poly_mask > 0)
        covered_px = int(np.count_nonzero(existing_in_poly))
        if covered_px < min_covered_pixels:
            uncovered.append(block)
            continue
        if bool(getattr(block, "_is_custom_box", False)):
            ys, xs = np.nonzero(existing_in_poly)
            poly_ys, poly_xs = np.nonzero(poly_mask)
            roi_w = max(int(poly_xs.max() - poly_xs.min()) + 1, 1)
            roi_h = max(int(poly_ys.max() - poly_ys.min()) + 1, 1)
            pad = max(6, int(round(0.08 * min(roi_w, roi_h))))
            mx0 = max(int(xs.min()) - pad, 0)
            my0 = max(int(ys.min()) - pad, 0)
            mx1 = min(int(xs.max()) + 1 + pad, img_w)
            my1 = min(int(ys.max()) + 1 + pad, img_h)
            covered_zone = np.zeros((img_h, img_w), dtype=bool)
            covered_zone[my0:my1, mx0:mx1] = True
            uncovered_wing_px = int(np.count_nonzero((poly_mask > 0) & (~covered_zone)))
            if uncovered_wing_px >= min_covered_pixels:
                uncovered.append(block)
                continue
        covered.append(block)
    return covered, uncovered


def _ensure_refined_mask_covers_blocks(
    refined_mask: np.ndarray,
    text_blocks: Sequence[TextBlock],
    *,
    bubble_mask: Optional[np.ndarray] = None,
    limit_to_bubble: bool = False,
) -> np.ndarray:
    """Guarantee no active world block is silently dropped to 0 pixels by mask refinement."""
    img_h, img_w = refined_mask.shape[:2]
    out = np.where(np.asarray(refined_mask) > 0, np.uint8(255), np.uint8(0))
    missing_blocks: list[TextBlock] = []
    for block in text_blocks:
        poly_mask = _block_world_polygon_mask(block, (img_h, img_w))
        if not np.any(poly_mask):
            continue
        if not np.any((out > 0) & (poly_mask > 0)):
            missing_blocks.append(block)
    if not missing_blocks:
        return out
    fallback_seed = ensure_mask_raw_covers_regions(None, (img_h, img_w), missing_blocks)
    if limit_to_bubble and bubble_mask is not None and bubble_mask.shape[:2] == (img_h, img_w):
        clipped = np.zeros_like(fallback_seed)
        for block in missing_blocks:
            b_seed = ensure_mask_raw_covers_regions(None, (img_h, img_w), [block])
            b_in_bubble = np.where((b_seed > 0) & (bubble_mask > 0), np.uint8(255), np.uint8(0))
            np.maximum(clipped, b_in_bubble if np.any(b_in_bubble) else b_seed, out=clipped)
        fallback_seed = clipped
    return np.maximum(out, fallback_seed)


_MISSING_FONT_LOG_RE = re.compile(
    r"^Qt font family not found:\s*(.+?);\s*using\s+(.+)$"
)


@contextmanager
def _capture_missing_font_fallbacks():
    """Capture unique ``(requested_font, fallback_font)`` pairs emitted by Qt text_render."""
    missing: list[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()

    class _MissingFontHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                msg = record.getMessage()
            except Exception:
                return
            match = _MISSING_FONT_LOG_RE.match(msg.strip())
            if not match:
                return
            pair = (match.group(1).strip(), match.group(2).strip())
            if pair[0] and pair not in seen:
                seen.add(pair)
                missing.append(pair)

    fonts_logger = logging.getLogger("manga_translator.rendering.text_render._fonts")
    handler = _MissingFontHandler(level=logging.WARNING)
    prev_level = fonts_logger.level
    prev_propagate = fonts_logger.propagate
    raised_level = fonts_logger.getEffectiveLevel() > logging.WARNING
    fonts_logger.addHandler(handler)
    if raised_level:
        fonts_logger.setLevel(logging.WARNING)
        fonts_logger.propagate = False
    try:
        yield missing
    finally:
        fonts_logger.removeHandler(handler)
        if raised_level:
            fonts_logger.setLevel(prev_level)
            fonts_logger.propagate = prev_propagate


def _rendered_block_world_polygon(block: TextBlock) -> Optional[np.ndarray]:
    """Return a finite ``(N, 2)`` float32 world polygon for a rendered ``TextBlock``."""
    for attr in ("dst_points", "min_rect"):
        raw = getattr(block, attr, None)
        if raw is None:
            continue
        try:
            pts = np.asarray(raw, dtype=np.float32).reshape(-1, 2)
        except (TypeError, ValueError):
            continue
        if len(pts) >= 3 and np.all(np.isfinite(pts)):
            return pts
    raw_lines = getattr(block, "lines", None)
    if raw_lines is not None:
        try:
            pts = np.asarray(raw_lines, dtype=np.float32).reshape(-1, 2)
        except (TypeError, ValueError):
            return None
        if len(pts) >= 3 and np.all(np.isfinite(pts)):
            return pts
    return None


def _iter_block_text_font_spans(
    block: TextBlock,
    default_font_family: str,
) -> List[Tuple[str, bool, str]]:
    """Return ``(font_family, bold, text)`` spans for a rendered ``TextBlock``."""
    block_font = str(getattr(block, "font_family", "") or "").strip() or str(
        default_font_family or ""
    ).strip()
    rich = getattr(block, "translation_rich", None)
    if isinstance(rich, dict) and isinstance(rich.get("paragraphs"), list):
        spans: list[Tuple[str, bool, str]] = []
        for para in rich["paragraphs"]:
            if not isinstance(para, dict):
                continue
            for run in para.get("runs") or []:
                if not isinstance(run, dict):
                    continue
                run_text = str(run.get("text") or "")
                run_style = run.get("style") if isinstance(run.get("style"), dict) else {}
                run_font = str(run_style.get("font_family") or "").strip() or block_font
                run_bold = bool(run_style.get("bold", False))
                if run_text:
                    spans.append((run_font, run_bold, run_text))
                ruby = str(run.get("ruby") or "")
                if ruby:
                    spans.append((run_font, run_bold, ruby))
        if spans:
            return spans
    raw_text = str(getattr(block, "translation", "") or "")
    cleaned = re.sub(r"\[BR\]|【BR】|<br\s*/?>", "", raw_text, flags=re.IGNORECASE)
    return [(block_font, False, cleaned)] if cleaned else []


def _is_checkable_glyph_char(ch: str) -> bool:
    if not ch or ch.isspace():
        return False
    cp = ord(ch)
    if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return False
    cat = unicodedata.category(ch)
    if cat.startswith("C") or cat in ("Mn", "Me"):
        return False
    return True


def _check_rendered_missing_glyphs(
    text_blocks: Sequence[TextBlock],
    default_font_family: str,
) -> List[Dict[str, Any]]:
    """Detect characters that have no renderable Qt glyph (would render as '?' / tofu)."""
    if not text_blocks:
        return []
    try:
        from manga_translator.rendering.text_render._fonts import (
            DEFAULT_FONT_FAMILY,
            _set_family,
            _state,
            set_font,
        )
        from manga_translator.rendering.text_render._glyphs import _glyph_spec_via_layout
    except Exception:
        return []

    state = _state()
    prev_family = state.font_family
    prev_style = state.font_style
    prev_bold = bool(state.bold)

    glyph_ok_cache: Dict[Tuple[str, bool, str], bool] = {}
    findings: list[Dict[str, Any]] = []
    fonts_logger = logging.getLogger("manga_translator.rendering.text_render._fonts")
    prev_log_disabled = fonts_logger.disabled
    fonts_logger.disabled = True
    try:
        active_key: Optional[Tuple[str, bool]] = None
        probe_size = 24
        for block in text_blocks:
            reg_idx = getattr(block, "_agent_region_idx", None)
            if reg_idx is None:
                continue
            region_missing: Dict[str, list[str]] = {}
            for font_name, is_bold, text in _iter_block_text_font_spans(block, default_font_family):
                effective_font = font_name or DEFAULT_FONT_FAMILY
                seen_chars: set[str] = set()
                for ch in text:
                    if ch in seen_chars or not _is_checkable_glyph_char(ch):
                        continue
                    seen_chars.add(ch)
                    cache_key = (effective_font, is_bold, ch)
                    ok = glyph_ok_cache.get(cache_key)
                    if ok is None:
                        if active_key != (effective_font, is_bold):
                            set_font(effective_font)
                            state.bold = is_bold
                            active_key = (effective_font, is_bold)
                        ok = _glyph_spec_via_layout(ch, probe_size) is not None
                        glyph_ok_cache[cache_key] = ok
                    if not ok:
                        bucket = region_missing.setdefault(effective_font, [])
                        if ch not in bucket:
                            bucket.append(ch)
            for font_label, chars in region_missing.items():
                findings.append(
                    {
                        "region_id": int(reg_idx),
                        "font": font_label,
                        "chars": chars,
                    }
                )
    except Exception as exc:
        logger.debug("Skipping missing_glyphs diagnostic: %s", exc)
        return []
    finally:
        fonts_logger.disabled = prev_log_disabled
        try:
            _set_family(state, prev_family or DEFAULT_FONT_FAMILY, prev_style)
            state.bold = prev_bold
        except Exception:
            pass
    return findings


def _check_rendered_region_overlaps(
    text_blocks: Sequence[TextBlock],
    *,
    min_overlap_ratio: float = 0.15,
    min_inter_area: float = 64.0,
) -> List[Dict[str, Any]]:
    """Detect pairs of rendered text regions whose world polygons significantly overlap."""
    entries: list[Tuple[int, np.ndarray, Tuple[float, float, float, float], float]] = []
    for block in text_blocks:
        reg_idx = getattr(block, "_agent_region_idx", None)
        if reg_idx is None:
            continue
        pts = _rendered_block_world_polygon(block)
        if pts is None:
            continue
        hull = cv2.convexHull(pts.reshape(-1, 1, 2))
        if hull is None or len(hull) < 3:
            continue
        area = float(cv2.contourArea(hull))
        if area < 16.0:
            continue
        xs = hull[:, 0, 0]
        ys = hull[:, 0, 1]
        aabb = (float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max()))
        entries.append((int(reg_idx), hull.astype(np.float32), aabb, area))

    overlaps: list[Dict[str, Any]] = []
    for i in range(len(entries)):
        idx_a, hull_a, (ax1, ay1, ax2, ay2), area_a = entries[i]
        for j in range(i + 1, len(entries)):
            idx_b, hull_b, (bx1, by1, bx2, by2), area_b = entries[j]
            if ax2 <= bx1 or bx2 <= ax1 or ay2 <= by1 or by2 <= ay1:
                continue
            try:
                inter_area, _ = cv2.intersectConvexConvex(hull_a, hull_b)
            except cv2.error:
                continue
            inter_f = float(inter_area)
            if inter_f < min_inter_area:
                continue
            ratio = inter_f / min(area_a, area_b)
            if ratio >= min_overlap_ratio:
                overlaps.append(
                    {
                        "region_ids": [idx_a, idx_b],
                        "overlap_ratio": round(min(1.0, ratio), 2),
                    }
                )
    overlaps.sort(key=lambda item: (-float(item["overlap_ratio"]), item["region_ids"]))
    return overlaps


def _rgb_luminance(rgb: Sequence[float]) -> float:
    return 0.299 * float(rgb[0]) + 0.587 * float(rgb[1]) + 0.114 * float(rgb[2])


def _check_rendered_low_contrast(
    text_blocks: Sequence[TextBlock],
    render_base_rgb: np.ndarray,
) -> List[Dict[str, Any]]:
    """Detect probable color inversions (e.g. white fill on white bubble or invisible text)."""
    if render_base_rgb is None or render_base_rgb.ndim < 3 or render_base_rgb.size == 0:
        return []
    img_h, img_w = render_base_rgb.shape[:2]
    findings: list[Dict[str, Any]] = []

    for block in text_blocks:
        reg_idx = getattr(block, "_agent_region_idx", None)
        if reg_idx is None:
            continue
        pts = _rendered_block_world_polygon(block)
        if pts is None:
            continue
        x1 = max(0, int(math.floor(float(pts[:, 0].min()))))
        y1 = max(0, int(math.floor(float(pts[:, 1].min()))))
        x2 = min(img_w, int(math.ceil(float(pts[:, 0].max()))))
        y2 = min(img_h, int(math.ceil(float(pts[:, 1].max()))))
        bw = x2 - x1
        bh = y2 - y1
        if bw < 4 or bh < 4:
            continue

        poly_local = np.round(pts - np.array([x1, y1], dtype=np.float32)).astype(np.int32)
        mask = np.zeros((bh, bw), dtype=np.uint8)
        cv2.fillPoly(mask, [poly_local], 255)
        erode_px = min(6, int(min(bw, bh) * 0.12))
        if erode_px >= 1:
            ksize = erode_px * 2 + 1
            eroded = cv2.erode(mask, np.ones((ksize, ksize), dtype=np.uint8))
            if int(np.count_nonzero(eroded)) >= 16:
                mask = eroded

        patch = render_base_rgb[y1:y2, x1:x2]
        pixels = patch[mask > 0]
        if len(pixels) < 16:
            continue
        lums = (
            0.299 * pixels[:, 0].astype(np.float32)
            + 0.587 * pixels[:, 1].astype(np.float32)
            + 0.114 * pixels[:, 2].astype(np.float32)
        )
        bg_med = float(np.median(lums))
        bg_std = float(np.std(lums))

        try:
            fg_rgb, stroke_rgb = block.get_font_colors()
        except Exception:
            continue
        if len(fg_rgb) < 3 or len(stroke_rgb) < 3:
            continue
        fg_lum = _rgb_luminance(fg_rgb)
        stroke_lum = _rgb_luminance(stroke_rgb)
        stroke_width = float(getattr(block, "default_stroke_width", 0.0) or 0.0)
        fg_bg_diff = abs(fg_lum - bg_med)

        reason: Optional[str] = None
        if bg_std <= 25.0 and (bg_med >= 210.0 or bg_med <= 45.0) and fg_bg_diff < 45.0:
            reason = "fg_matches_solid_bubble_bg"
        elif fg_bg_diff < 35.0 and (stroke_width <= 0.01 or abs(stroke_lum - bg_med) < 40.0):
            reason = "low_fg_and_stroke_contrast"

        if reason is not None:
            fg_int = [int(max(0, min(255, round(float(c))))) for c in fg_rgb[:3]]
            findings.append(
                {
                    "region_id": int(reg_idx),
                    "fg_color": _rgb_to_hex(fg_int),
                    "fg_luminance": round(fg_lum, 1),
                    "bg_luminance": round(bg_med, 1),
                    "reason": reason,
                }
            )
    return findings


def _predict_batch_output_path(source_path: str, save_info: Dict[str, Any]) -> str:
    """Predict ``MangaTranslator._calculate_output_path`` without creating directories."""
    parent_dir = os.path.normpath(os.path.dirname(os.path.abspath(source_path)))
    save_to_source_dir = bool(save_info.get("save_to_source_dir", False))
    output_folder = str(save_info.get("output_folder") or "")
    output_format = save_info.get("format")
    input_folders = save_info.get("input_folders") or set()

    if save_to_source_dir:
        final_output_dir = os.path.join(parent_dir, WORK_DIR_NAME, "result")
    else:
        final_output_dir = output_folder
        for folder in input_folders:
            norm_folder = os.path.normpath(str(folder))
            if parent_dir.startswith(norm_folder):
                rel = os.path.relpath(parent_dir, norm_folder)
                if rel == ".":
                    final_output_dir = os.path.join(output_folder, os.path.basename(norm_folder))
                else:
                    final_output_dir = os.path.join(output_folder, os.path.basename(norm_folder), rel)
                final_output_dir = os.path.normpath(final_output_dir)
                break

    base_filename, _ = os.path.splitext(os.path.basename(source_path))
    if output_format and str(output_format).strip() and str(output_format).lower() != "none":
        output_filename = f"{base_filename}.{str(output_format).strip()}"
    else:
        output_filename = os.path.basename(source_path)
    return os.path.abspath(os.path.join(final_output_dir, output_filename))


def _regions_to_text_blocks(
    regions_data: Sequence[Dict[str, Any]],
    cfg: Config,
    *,
    skip_font_scaling: bool,
    bubble_mask: Optional[np.ndarray] = None,
) -> Tuple[List[TextBlock], int]:
    """Convert raw JSON region dicts into ``TextBlock`` instances (parity with editor & ``load_text``)."""
    blocks: list[TextBlock] = []
    skipped = 0
    fallback_font_family = cfg.render.font_family or ""
    outside_font_family = (getattr(cfg.render, "outside_bubble_font_family", None) or "").strip()
    default_target_lang = getattr(cfg.translator, "target_lang", None) or "CHS"
    raw_sw = getattr(cfg.render, "stroke_width", None)
    default_stroke_width = float(raw_sw) if raw_sw is not None else 0.07

    for orig_idx, raw_region in enumerate(regions_data):
        if not isinstance(raw_region, dict):
            skipped += 1
            continue
        try:
            region_data = copy.deepcopy(raw_region)
            if "text" in region_data and isinstance(region_data["text"], str):
                region_data["text"] = region_data["text"].replace("\\n", "\n")
            if "translation" in region_data and isinstance(region_data["translation"], str):
                region_data["translation"] = region_data["translation"].replace("\\n", "\n")

            if not region_data.get("target_lang"):
                region_data["target_lang"] = default_target_lang

            # Foreground color: match editor & _summarize_region priority (font_color > fg_colors > fg_color)
            resolved_fg = None
            for fg_key in ("font_color", "fg_colors", "fg_color"):
                val = region_data.pop(fg_key, None)
                if resolved_fg is None and val not in (None, "", []):
                    try:
                        resolved_fg = tuple(_parse_color_rgb(val, field_name=fg_key))
                    except ValueError:
                        pass
            if resolved_fg is not None:
                region_data["fg_color"] = resolved_fg

            # Background/stroke color: handle bg_colors, hex/RGB bg_color, and text_stroke_color
            resolved_bg = None
            for bg_key in ("bg_colors", "bg_color", "text_stroke_color"):
                val = region_data.pop(bg_key, None)
                if resolved_bg is None and val not in (None, "", []):
                    try:
                        resolved_bg = tuple(_parse_color_rgb(val, field_name=bg_key))
                    except ValueError:
                        pass
            if resolved_bg is not None:
                region_data["bg_color"] = resolved_bg

            # Stroke width: inherit config default (0.07) rather than TextBlock's legacy 0.2 when absent/None
            if "stroke_width" in region_data:
                sw_val = region_data.pop("stroke_width")
                region_data["default_stroke_width"] = (
                    float(sw_val) if sw_val is not None else default_stroke_width
                )
            elif region_data.get("default_stroke_width") is None:
                region_data["default_stroke_width"] = default_stroke_width

            if "lines" in region_data:
                lines_arr = np.asarray(region_data["lines"], dtype=np.float64)
                if lines_arr.ndim == 2 and lines_arr.shape == (4, 2):
                    lines_arr = lines_arr.reshape(1, 4, 2)
                elif lines_arr.ndim != 3 or lines_arr.shape[1] != 4 or lines_arr.shape[2] != 2:
                    skipped += 1
                    continue
                region_data["lines"] = lines_arr
            else:
                skipped += 1
                continue

            if region_data.get("font_size") is None:
                region_data["font_size"] = -1
            if region_data.get("angle") is None:
                region_data["angle"] = 0.0

            raw_texts = region_data.get("texts")
            if not isinstance(raw_texts, list) or not raw_texts:
                region_data["texts"] = [str(region_data.get("text") or "")]
            else:
                region_data["texts"] = [str(t or "") for t in raw_texts]

            if skip_font_scaling:
                apply_saved_render_frame_to_region_dict(region_data)

            region_data["adjust_bg_color"] = False
            region_data["_lines_already_unrotated"] = True

            try:
                block = TextBlock(**region_data)
            except Exception as construct_err:
                if "translation_rich" in region_data:
                    degraded = {k: v for k, v in region_data.items() if k != "translation_rich"}
                    block = TextBlock(**degraded)
                    logger.warning(
                        "Discarded invalid translation_rich during rerender: %s",
                        construct_err,
                    )
                else:
                    raise

            if not getattr(block, "font_size", None) or block.font_size <= 0:
                box_h = float(np.max(block.lines[:, :, 1]) - np.min(block.lines[:, :, 1]))
                block.font_size = max(12, min(int(box_h * 0.8), 128))
            if not block.translation and block.text:
                block.translation = block.text
            if not getattr(block, "font_family", ""):
                if (
                    outside_font_family
                    and not skip_font_scaling
                    and bubble_mask is not None
                    and bubble_mask.ndim == 2
                    and bubble_mask.size > 0
                    and calc_region_bubble_overlap_ratio(block, bubble_mask)
                    < _OUTSIDE_BUBBLE_FONT_OVERLAP_THRESHOLD
                ):
                    block.font_family = outside_font_family
                elif fallback_font_family:
                    block.font_family = fallback_font_family

            block._agent_region_idx = orig_idx
            blocks.append(block)
        except Exception as exc:
            logger.warning("Failed to convert region to TextBlock during rerender: %s", exc)
            skipped += 1
            continue

    return blocks, skipped


def _compute_render_box_rect_local_from_block(
    block: TextBlock,
    region: Dict[str, Any],
) -> Optional[List[float]]:
    """Convert ``block.dst_points`` into ``render_box_rect_local`` matching ``TextBlock.to_dict``."""
    dst_points = getattr(block, "dst_points", None)
    if dst_points is None:
        return None
    try:
        pts_world = np.asarray(dst_points, dtype=np.float64).reshape(-1, 2)
        if len(pts_world) < 4 or not np.all(np.isfinite(pts_world[:4])):
            return None
        center = region.get("center")
        if (
            isinstance(center, (list, tuple))
            and len(center) == 2
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in center)
        ):
            center_x, center_y = float(center[0]), float(center[1])
        else:
            lines_arr = np.asarray(region.get("lines") or [], dtype=np.float32).reshape(-1, 2)
            if len(lines_arr) >= 3:
                (center_x, center_y), _, _ = cv2.minAreaRect(lines_arr)
            elif len(lines_arr) > 0:
                center_x = float(np.mean(lines_arr[:, 0]))
                center_y = float(np.mean(lines_arr[:, 1]))
            else:
                return None

        angle = float(region.get("angle") or 0.0)
        angle_rad = math.radians(angle)
        cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
        local_pts = np.array(
            [
                ((wx - center_x) * cos_a + (wy - center_y) * sin_a, -(wx - center_x) * sin_a + (wy - center_y) * cos_a)
                for wx, wy in pts_world[:4]
            ],
            dtype=np.float64,
        )
        cpx = float(np.mean(local_pts[:, 0]))
        cpy = float(np.mean(local_pts[:, 1]))
        width = float(np.hypot(local_pts[1, 0] - local_pts[0, 0], local_pts[1, 1] - local_pts[0, 1]))
        height = float(np.hypot(local_pts[3, 0] - local_pts[0, 0], local_pts[3, 1] - local_pts[0, 1]))
        if width > 0.0 and height > 0.0:
            hw, hh = width / 2.0, height / 2.0
            return [cpx - hw, cpy - hh, cpx + hw, cpy + hh]
    except Exception:
        pass
    return None


# ─── Unified Tool Definitions (shared by MCP & future in-app Agent) ───

AGENT_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "list_pages",
        "description": (
            "Scan a manga book directory and return every page in natural reading order "
            "with its workflow status ('unprocessed', 'detected', or 'translated'), "
            "region counts, mask/inpainted availability, and file paths."
        ),
        "annotations": {
            "title": "List Manga Pages",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Absolute path to the manga source folder (or translated output folder containing translation_map.json).",
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional path to the translated output folder so rendered image paths can be matched.",
                },
                "recursive": {
                    "type": "boolean",
                    "description": "Whether to scan subdirectories recursively (default true). Always ignores manga_translator_work.",
                    "default": True,
                },
            },
            "required": ["folder"],
        },
    },
    {
        "name": "get_book_texts",
        "description": (
            "Export a compact whole-book text view (page index, filename, region_id, source_text, "
            "and plain-newline translation) across all pages in a manga folder. "
            "Optimized for cross-page character name, terminology, and tone consistency proofreading with minimal tokens."
        ),
        "annotations": {
            "title": "Export Book Texts",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Absolute path to the manga source folder (or output folder with translation_map.json).",
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory path.",
                },
                "recursive": {
                    "type": "boolean",
                    "description": "Whether to scan subdirectories recursively (default true).",
                    "default": True,
                },
                "include_empty_pages": {
                    "type": "boolean",
                    "description": "Include pages with zero regions in the returned list (default false).",
                    "default": False,
                },
            },
            "required": ["folder"],
        },
    },
    {
        "name": "inspect_page",
        "description": (
            "Inspect a single manga page in detail: returns all structured regions (region_id, source_text, "
            "translation, bbox, font_size, fg_color, bg_color, stroke_width, direction, alignment, font_family, "
            "angle, spacing) plus paths to the source/rendered/inpainted images, an auto-generated "
            "high-contrast numbered overlay preview (#0, #1, ...), and optional zoomed crop views "
            "(crop_region_id or crop_bbox) to inspect small text or bubble overflow up close."
        ),
        "annotations": {
            "title": "Inspect Page & Regions",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {
                    "type": "string",
                    "description": "Absolute path to the page image (source image or mapped translated output image).",
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory to locate the rendered image.",
                },
                "draw_overlay": {
                    "type": "boolean",
                    "description": "Generate a numbered (#0, #1, ...) high-contrast overlay preview PNG (default true).",
                    "default": True,
                },
                "overlay_on": {
                    "type": "string",
                    "enum": ["auto", "rendered", "source", "inpainted"],
                    "description": "Which base image to draw numbered boxes (or crop zoom) on (default 'auto': 'rendered' if available else 'source').",
                    "default": "auto",
                },
                "crop_region_id": {
                    "type": "integer",
                    "description": "Optional 0-based region_id to crop with surrounding context and zoom up to 1280px for reading tiny text or verifying bubble fit.",
                },
                "crop_bbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional page-pixel bounding box [x1, y1, x2, y2] to crop and zoom up to 1280px (mutually exclusive with crop_region_id).",
                },
                "include_image_data": {
                    "type": "boolean",
                    "description": "For MCP clients without local file reading tools, also attach the crop/overlay/base image inline as a compact base64 JPEG ImageContent (default false).",
                    "default": False,
                },
            },
            "required": ["image_path"],
        },
    },
    {
        "name": "edit_regions",
        "description": (
            "Atomically and losslessly update, delete, or add text regions in a page's _translations.json. "
            "Preserves mask_raw, overlays, detect caches, and rich-text styling (via diff-sync on text edits). "
            "All region_id indices refer to the pre-edit list, so update/delete/add operations can be safely batched in one call. "
            "IMPORTANT for writing translations (especially after run_translate_from_boxes(skip_translation=true)): "
            "only set 'translation' and preserve MTU's native 'alignment' (vertical manga bubbles default to top-aligned 'left'), "
            "'font_size', and 'font_family' so balloon_fill and page_font_consistency match native MTU; only override those fields "
            "if explicitly requested or after visually inspecting a rendered defect. "
            "Call rerender_page afterward to regenerate the rendered image."
        ),
        "annotations": {
            "title": "Edit Text Regions",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {
                    "type": "string",
                    "description": "Absolute path to the page image.",
                },
                "operations": {
                    "type": "array",
                    "description": "Ordered batch of region operations to apply atomically.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["update", "delete", "add"],
                                "description": "Operation type. May be omitted when delete=true or add={...} or region_id is given.",
                            },
                            "region_id": {
                                "type": "integer",
                                "description": "0-based region index (pre-edit) for 'update' or 'delete'.",
                            },
                            "delete": {
                                "type": "boolean",
                                "description": "Shorthand for action='delete' when paired with region_id.",
                            },
                            "add": {
                                "type": "object",
                                "description": "Shorthand payload for action='add' (must contain bbox).",
                            },
                            "translation": {
                                "type": "string",
                                "description": "New translated text (use '\\n' or '[BR]' for line breaks).",
                            },
                            "replace_text": {
                                "type": "object",
                                "description": "Targeted substring/regex replacement inside this region's translation while preserving rich text.",
                                "properties": {
                                    "pattern": {"type": "string"},
                                    "replace": {"type": "string"},
                                    "regex": {"type": "boolean", "default": False},
                                },
                                "required": ["pattern", "replace"],
                            },
                            "clear_rich_text": {
                                "type": "boolean",
                                "description": "When true, remove translation_rich styling from this region.",
                            },
                            "source_text": {
                                "type": "string",
                                "description": "Update original OCR source text.",
                            },
                            "font_size": {
                                "type": "integer",
                                "description": "Font size in pixels (>= 1). Omit during initial translation so rerender_page(auto_scale_font=true) computes native balloon_fill / page_font_consistency sizing.",
                            },
                            "fg_color": {
                                "anyOf": [
                                    {"type": "string"},
                                    {
                                        "type": "array",
                                        "items": {"type": "integer", "minimum": 0, "maximum": 255},
                                        "minItems": 3,
                                        "maxItems": 3,
                                    },
                                ],
                                "description": "Text foreground color as '#RRGGBB' or [r, g, b].",
                            },
                            "bg_color": {
                                "anyOf": [
                                    {"type": "string"},
                                    {
                                        "type": "array",
                                        "items": {"type": "integer", "minimum": 0, "maximum": 255},
                                        "minItems": 3,
                                        "maxItems": 3,
                                    },
                                ],
                                "description": "Text stroke/outline color as '#RRGGBB' or [r, g, b].",
                            },
                            "stroke_width": {
                                "type": "number",
                                "description": "Stroke width ratio relative to font size (>= 0; 0 disables stroke).",
                            },
                            "direction": {
                                "type": "string",
                                "enum": ["h", "v", "auto", "horizontal", "vertical"],
                                "description": "Text orientation ('h', 'v', or 'auto').",
                            },
                            "alignment": {
                                "type": "string",
                                "enum": ["left", "center", "right", "auto"],
                                "description": "Text alignment ('left' means top-aligned in vertical bubbles). Omit during initial translation to preserve MTU's native alignment.",
                            },
                            "font_family": {
                                "type": "string",
                                "description": "Qt font family name (optional '::Style' suffix).",
                            },
                            "angle": {
                                "type": "number",
                                "description": "Rotation angle in degrees.",
                            },
                            "line_spacing": {
                                "type": "number",
                                "description": "Line spacing multiplier (> 0).",
                            },
                            "letter_spacing": {
                                "type": "number",
                                "description": "Letter spacing multiplier (> 0).",
                            },
                            "target_lang": {
                                "type": "string",
                                "description": "Target language code (e.g. 'CHS', 'CHT', 'ENG', 'JPN').",
                            },
                            "bbox": {
                                "type": "array",
                                "items": {"type": "number"},
                                "minItems": 4,
                                "maxItems": 4,
                                "description": "Axis-aligned world-pixel bounding box [x1, y1, x2, y2].",
                            },
                        },
                    },
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory (used only if image_path needs reverse translation_map lookup).",
                },
                "backup": {
                    "type": "boolean",
                    "description": "Create/update a .bak backup alongside the JSON before writing (default true).",
                    "default": True,
                },
            },
            "required": ["image_path", "operations"],
        },
    },
    {
        "name": "rerender_page",
        "description": (
            "Fast local CPU/Qt-offscreen re-render of one manga page ('image_path') or a batch of pages "
            "('image_paths') from existing inpainted base images (plus paint/stamp/paste overlays) and current "
            "_translations.json. Uses 0 GPU VRAM and matches the desktop editor's output pixel-for-pixel. When "
            "auto_scale_font=true or apply_text_replacements=true, persists the finalized font_size, render_box, "
            "text replacements, and rich-text styling back to _translations.json so desktop editor and follow-up "
            "partial re-renders stay in sync. Single-page mode returns full per-page diagnostics "
            "('rewrapped_regions', 'missing_fonts', 'missing_glyphs', 'overlapping_regions', "
            "'low_contrast_regions', 'warnings'). Batch mode ('image_paths') renders sequentially in one call "
            "and returns a compact summary plus only pages with quality alerts or errors ('issue_pages'). "
            "Never overwrites the raw source image."
        ),
        "annotations": {
            "title": "Re-render Page(s) Offscreen",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {
                    "type": "string",
                    "description": "Absolute path to a single page image (mutually exclusive with 'image_paths').",
                },
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": (
                        "Batch mode: list of absolute paths to manga page images to re-render sequentially in "
                        "one call (mutually exclusive with 'image_path'; cannot be combined with 'output_path' "
                        "or 'include_image_data=true')."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory for the rendered image(s).",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional explicit output file path for single-page mode only (overrides output_dir; must differ from source image).",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to a Manga Translator UI config JSON (defaults to app config/config.json).",
                },
                "auto_scale_font": {
                    "type": "boolean",
                    "description": "When true, run automatic font scaling instead of using exact saved region font sizes (default false).",
                    "default": False,
                },
                "apply_text_replacements": {
                    "type": "boolean",
                    "description": (
                        "When true, run text_replacements.yaml and rich_text_rules.yaml (e.g. vertical ellipsis, "
                        "rotated tildes, TCY '！？') during rendering. Set true on the first render after "
                        "skip_translation=true + edit_regions; default false for post-render tweaks."
                    ),
                    "default": False,
                },
                "draw_overlay": {
                    "type": "boolean",
                    "description": "Also regenerate a numbered overlay preview on the newly rendered image(s) (default false).",
                    "default": False,
                },
                "include_image_data": {
                    "type": "boolean",
                    "description": "Single-page mode only: attach the newly rendered image inline as a compact base64 JPEG ImageContent (default false).",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "run_detect",
        "description": (
            "Run the AI text detection stage only (detect_only mode) on one or more manga pages, "
            "saving detected boxes and detector caches to _translations.json without running OCR, translation, "
            "inpainting, or rendering. Auto-generates numbered (#0, #1, ...) overlay previews so the agent can "
            "review boxes, delete SFX/background false positives with edit_regions, and then call run_translate_from_boxes."
        ),
        "annotations": {
            "title": "Run Text Detection",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": (
                        "List of absolute paths to manga page images to detect. "
                        "For large or high-resolution chapters, batch 8-12 pages per call to avoid client timeouts."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory context.",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to a Manga Translator UI config JSON (defaults to app config/config.json).",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Re-detect pages that already have a detected/translated JSON (default true).",
                    "default": True,
                },
                "draw_overlay": {
                    "type": "boolean",
                    "description": "Generate numbered (#0, #1, ...) overlay preview JPEGs after detection (default true).",
                    "default": True,
                },
                "use_gpu": {
                    "type": "boolean",
                    "description": "Optional override for GPU acceleration (defaults to config cli.use_gpu).",
                },
                "unload_after": {
                    "type": "boolean",
                    "description": "Unload cached GPU/CPU AI models immediately after completion to reclaim VRAM (default false).",
                    "default": False,
                },
            },
            "required": ["image_paths"],
        },
    },
    {
        "name": "run_translate_from_boxes",
        "description": (
            "Run OCR, text color estimation, translation, mask refinement, inpainting, and rendering "
            "from existing text boxes saved in _translations.json (translate_from_boxes mode, skipping detection). "
            "Use after run_detect + edit_regions box review. "
            "Set skip_translation=true to run local OCR + text color + mask refinement + inpainting only "
            "(zero external translation API calls; writes no blank output image; marks non-empty pages as "
            "status='inpainted' until translated; preserves detect_bubble_mask and returns render_hints). "
            "Note: run_translate_from_boxes re-sorts region_id indices into reading order, so always read "
            "fresh region_ids via get_book_texts or inspect_page before calling edit_regions. "
            "Follow render_hints: write only 'translation' via edit_regions (respecting disable_auto_wrap and each region's "
            "estimated_line_count; do not overwrite native alignment/font_size), then call "
            "rerender_page(auto_scale_font=true, apply_text_replacements=true)."
        ),
        "annotations": {
            "title": "Translate from Boxes",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": (
                        "List of absolute paths to manga page images that already have _translations.json boxes. "
                        "For large or high-resolution chapters, batch 8-12 pages per call to avoid client timeouts."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory for rendered translated images (must differ from raw source directory).",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to a Manga Translator UI config JSON (defaults to app config/config.json).",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Overwrite existing rendered output images (default true).",
                    "default": True,
                },
                "draw_overlay": {
                    "type": "boolean",
                    "description": "Generate numbered (#0, #1, ...) overlay preview JPEGs (on rendered outputs, or on source images when skip_translation=true; default false).",
                    "default": False,
                },
                "use_gpu": {
                    "type": "boolean",
                    "description": "Optional override for GPU acceleration (defaults to config cli.use_gpu).",
                },
                "unload_after": {
                    "type": "boolean",
                    "description": "Unload cached GPU/CPU AI models immediately after completion to reclaim VRAM (default false).",
                    "default": False,
                },
                "skip_translation": {
                    "type": "boolean",
                    "description": (
                        "When true, skip external translation API calls and placeholder text rendering: "
                        "run local OCR, text color estimation, mask refinement, and inpainting only "
                        "(preserving OCR text and detect_bubble_mask in _translations.json so the external agent can "
                        "translate directly via edit_regions and then call rerender_page with auto_scale_font=true "
                        "and apply_text_replacements=true). Default false."
                    ),
                    "default": False,
                },
            },
            "required": ["image_paths"],
        },
    },
    {
        "name": "re_inpaint_page",
        "description": (
            "Rebuild the refined inpainting mask from a page's current _translations.json regions, "
            "re-run inpainting (LaMa / configured inpainter) to restore deleted-box artwork or erase newly added/moved boxes, "
            "update inpainted base image and mask_raw in JSON, and immediately re-render the output image."
        ),
        "annotations": {
            "title": "Re-inpaint Page",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {
                    "type": "string",
                    "description": "Absolute path to the manga page image.",
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional output directory for the re-rendered image.",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional explicit output file path (must differ from source/inpainted/editor_base images).",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to a Manga Translator UI config JSON (defaults to app config/config.json).",
                },
                "backup": {
                    "type": "boolean",
                    "description": "Create/update a .bak backup of _translations.json before updating mask_raw (default true).",
                    "default": True,
                },
                "use_gpu": {
                    "type": "boolean",
                    "description": "Optional override for GPU acceleration (defaults to config cli.use_gpu).",
                },
                "draw_overlay": {
                    "type": "boolean",
                    "description": "Also regenerate a numbered overlay preview on the newly rendered image (default false).",
                    "default": False,
                },
                "include_image_data": {
                    "type": "boolean",
                    "description": "For MCP clients without local file reading tools, attach the newly rendered image inline as a compact base64 JPEG ImageContent (default false).",
                    "default": False,
                },
                "unload_after": {
                    "type": "boolean",
                    "description": "Unload cached GPU/CPU AI models immediately after completion to reclaim VRAM (default false).",
                    "default": False,
                },
                "force_mask_region_ids": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0},
                    "description": (
                        "Optional 0-based region_ids whose full box polygons should be forcibly included in the "
                        "inpainting mask (bypassing stale stroke seeds and limit_mask_dilation_to_bubble_mask clipping). "
                        "Use when an expanded or manually added box still leaves faint stroke remnants."
                    ),
                },
            },
            "required": ["image_path"],
        },
    },
    {
        "name": "unload_models",
        "description": (
            "Explicitly unload cached AI models (detection, OCR, inpainting, text_color, upscaling, "
            "colorization, translation, bubble detector, linebreak) and clear PyTorch CUDA/ROCm cache to reclaim GPU VRAM."
        ),
        "annotations": {
            "title": "Unload AI Models",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "categories": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "detection",
                            "ocr",
                            "inpainting",
                            "text_color",
                            "upscaling",
                            "colorization",
                            "translation",
                            "bubble",
                            "linebreak",
                        ],
                    },
                    "description": "Optional subset of model categories to unload (omit to unload all loaded models).",
                },
            },
        },
    },
    {
        "name": "manage_glossary",
        "description": (
            "List, read, create, or losslessly merge user prompt/glossary files (.yaml/.yml/.json) inside "
            "the app's dict/ directory (0 GPU VRAM). Use action='list' to discover available manga glossaries "
            "and see which one is currently active in config.json; action='read' to load system_prompt / "
            "translation_rules and existing glossary terms before translating; action='create' to initialize "
            "a new per-manga glossary (inheriting style rules from the active prompt by default); and "
            "action='merge' to atomically add newly discovered character/location/org/item/skill/creature "
            "terms without corrupting YAML/JSON formatting."
        ),
        "annotations": {
            "title": "Manage Prompt Glossaries",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "read", "merge", "create"],
                    "description": "Operation to perform on dict/ glossary files.",
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Glossary filename inside dict/ (e.g. 'ace8.yaml' or 'book_name.json'). "
                        "For 'read'/'merge', defaults to config.json's active high_quality_prompt_path when omitted. "
                        "For 'create', required (defaults to '.yaml' if no extension is given)."
                    ),
                },
                "terms": {
                    "type": "array",
                    "description": (
                        "Terms to add/merge (required for 'merge', optional for 'create'). "
                        "Supports shorthand {original, translation, category} or canonical aliases structure."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "original": {"type": "string", "description": "Canonical source term (e.g. Japanese name)."},
                            "translation": {"type": "string", "description": "Target language translation (shorthand)."},
                            "category": {
                                "type": "string",
                                "enum": ["Person", "Location", "Org", "Item", "Skill", "Creature"],
                                "description": "Glossary category.",
                            },
                            "aliases": {
                                "type": "array",
                                "description": "Optional alias entries ({original, translation} or {original, translations: [{text}]}).",
                                "items": {"type": "object"},
                            },
                        },
                        "required": ["original", "category"],
                    },
                },
                "system_prompt": {
                    "type": "string",
                    "description": "For 'create': explicit translation style rules text (omit to inherit from copy_rules_from or active glossary).",
                },
                "copy_rules_from": {
                    "type": "string",
                    "description": "For 'create': existing dict/ filename whose system_prompt/translation_rules should be copied (defaults to active glossary).",
                },
                "update_existing": {
                    "type": "boolean",
                    "description": "For 'merge': when true, also update/append aliases on existing entries whose overwrite flag is false (default false, protecting manual edits).",
                    "default": False,
                },
                "overwrite_file": {
                    "type": "boolean",
                    "description": "For 'create': allow replacing an existing glossary file (default false).",
                    "default": False,
                },
                "backup": {
                    "type": "boolean",
                    "description": "For 'merge': create/update a .bak backup before writing (default true).",
                    "default": True,
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional Manga Translator UI config JSON path used to identify the active glossary.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "list_fonts",
        "description": (
            "Search or list font files installed in the project's fonts/ directory (excluding OS system fonts), "
            "mapping each filename to its exact Qt 'font_family' value usable in edit_regions, along with "
            "the user's configured_fonts (main + outside-bubble). "
            "PREFER passing 'query' first (e.g. '黑体' or 'Bold') whenever the user mentions a font or style "
            "keyword so only matching entries are returned; omit 'query' only when the user asks to browse all "
            "project fonts. DO NOT call proactively during normal translation or QA—stick to configured_fonts "
            "by default, and ONLY call list_fonts when the user explicitly asks to browse available fonts or "
            "switch specific text to another project font."
        ),
        "annotations": {
            "title": "List Project Fonts",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Optional case-insensitive filter matched against filename and Qt font_family "
                        "(space-separated keywords all must match)."
                    ),
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional Manga Translator UI config JSON path used to report configured_fonts.",
                },
            },
            "required": [],
        },
    },
]


def get_openai_tool_definitions() -> List[Dict[str, Any]]:
    """Return ``AGENT_TOOL_DEFINITIONS`` formatted for OpenAI/compatible function calling."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": copy.deepcopy(tool["inputSchema"]),
            },
        }
        for tool in AGENT_TOOL_DEFINITIONS
    ]


class AgentPageService:
    """Headless manga page service shared by MCP Server and in-app Agents."""

    def __init__(
        self,
        *,
        allowed_roots: Optional[Sequence[str]] = None,
        default_config_path: Optional[str] = None,
        default_output_dir: Optional[str] = None,
    ) -> None:
        self._allowed_roots: Tuple[str, ...] = self._normalize_allowed_roots(allowed_roots)
        self._default_config_path = (
            os.path.abspath(default_config_path) if default_config_path else None
        )
        self._default_output_dir = (
            os.path.abspath(default_output_dir) if default_output_dir else None
        )
        # Operator-configured default_output_dir is trusted even when outside explicit allowed_roots.
        if self._allowed_roots and self._default_output_dir:
            out_root_key = _real_path_key(self._default_output_dir)
            if out_root_key not in self._allowed_roots:
                self._allowed_roots = (*self._allowed_roots, out_root_key)
        self._allow_unc_roots: bool = any(
            root.startswith("\\\\") for root in self._allowed_roots
        )
        self._render_lock = threading.Lock()
        self._pipeline_lock = threading.Lock()
        self._json_io_lock = threading.RLock()
        self._render_lock_owner: Optional[int] = None
        self._pipeline_lock_owner: Optional[int] = None
        self._async_render_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
            weakref.WeakKeyDictionary()
        )
        self._async_pipeline_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
            weakref.WeakKeyDictionary()
        )
        self._async_locks_guard = threading.Lock()
        self._handlers: Dict[str, Callable[..., Dict[str, Any]]] = {
            "list_pages": self.list_pages,
            "get_book_texts": self.get_book_texts,
            "inspect_page": self.inspect_page,
            "edit_regions": self.edit_regions,
            "rerender_page": self.rerender_page,
            "run_detect": self.run_detect,
            "run_translate_from_boxes": self.run_translate_from_boxes,
            "re_inpaint_page": self.re_inpaint_page,
            "unload_models": self.unload_models,
            "manage_glossary": self.manage_glossary,
            "list_fonts": self.list_fonts,
        }

    @staticmethod
    def _normalize_allowed_roots(roots: Optional[Sequence[str]]) -> Tuple[str, ...]:
        if roots is None:
            return ()
        normalized: list[str] = []
        for root in roots:
            text = str(root or "").strip()
            if not text:
                continue
            normalized.append(_real_path_key(text))
        if not normalized:
            raise ValueError(
                "allowed_roots was provided but contained no valid directory paths"
            )
        return tuple(dict.fromkeys(normalized))

    @classmethod
    def from_env(
        cls,
        *,
        allowed_roots: Optional[Sequence[str]] = None,
        default_config_path: Optional[str] = None,
        default_output_dir: Optional[str] = None,
    ) -> "AgentPageService":
        roots_arg: Optional[Sequence[str]] = allowed_roots
        if roots_arg is None and "MTU_MCP_ALLOWED_ROOTS" in os.environ:
            env_roots_raw = os.environ["MTU_MCP_ALLOWED_ROOTS"]
            # Fail closed when MTU_MCP_ALLOWED_ROOTS is explicitly set but empty/whitespace.
            roots_arg = env_roots_raw.split(os.pathsep) if env_roots_raw.strip() else [""]
        cfg_path = default_config_path or os.environ.get("MTU_MCP_CONFIG_PATH") or None
        out_dir = default_output_dir or os.environ.get("MTU_MCP_OUTPUT_DIR") or None
        return cls(
            allowed_roots=roots_arg,
            default_config_path=cfg_path,
            default_output_dir=out_dir,
        )

    def _get_async_render_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._async_locks_guard:
            lock = self._async_render_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_render_locks[loop] = lock
            return lock

    def _get_async_pipeline_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._async_locks_guard:
            lock = self._async_pipeline_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_pipeline_locks[loop] = lock
            return lock

    @asynccontextmanager
    async def _acquire_cross_thread_async_lock(
        self,
        async_lock: asyncio.Lock,
        thread_lock: threading.Lock,
        ctx_var: contextvars.ContextVar[bool],
    ):
        """Serialize both intra-loop coroutines and cross-thread callers without blocking the event loop."""
        if ctx_var.get():
            yield
            return
        async with async_lock:
            _raise_if_cancelled()
            acquired = thread_lock.acquire(blocking=False)
            if not acquired:
                state_lock = threading.Lock()
                cancelled = False
                handed_off = False
                cancel_ev = _CANCEL_EVENT.get()

                def _acquire_cancellable() -> bool:
                    nonlocal handed_off
                    while True:
                        with state_lock:
                            if cancelled:
                                return False
                        if cancel_ev is not None and cancel_ev.is_set():
                            return False
                        if thread_lock.acquire(timeout=0.05):
                            with state_lock:
                                if cancelled or (cancel_ev is not None and cancel_ev.is_set()):
                                    thread_lock.release()
                                    return False
                                handed_off = True
                                return True

                try:
                    acquired = await asyncio.to_thread(_acquire_cancellable)
                except BaseException:
                    with state_lock:
                        cancelled = True
                        if handed_off:
                            thread_lock.release()
                            handed_off = False
                    raise
                if not acquired:
                    raise asyncio.CancelledError()
            token = ctx_var.set(True)
            try:
                yield
            finally:
                ctx_var.reset(token)
                thread_lock.release()

    def _acquire_pipeline_lock(self):
        return self._acquire_cross_thread_async_lock(
            self._get_async_pipeline_lock(),
            self._pipeline_lock,
            _IN_PIPELINE_LOCK,
        )

    def _acquire_render_lock(self):
        return self._acquire_cross_thread_async_lock(
            self._get_async_render_lock(),
            self._render_lock,
            _IN_RENDER_LOCK,
        )

    def _run_async_coro(self, coro_factory: Callable[[], Any]) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro_factory())
        cur_tid = threading.get_ident()
        if (
            _IN_PIPELINE_LOCK.get()
            or _IN_RENDER_LOCK.get()
            or self._pipeline_lock_owner == cur_tid
            or self._render_lock_owner == cur_tid
        ):
            raise RuntimeError(
                "Cannot invoke a synchronous AgentPageService wrapper from an active event loop "
                "task that already owns a pipeline/render lock; await the *_async method instead."
            )
        ctx_copy = contextvars.copy_context()
        return _get_sync_render_executor().submit(
            lambda: ctx_copy.run(asyncio.run, coro_factory())
        ).result()

    def tool_definitions(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(AGENT_TOOL_DEFINITIONS)

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if name not in self._handlers:
            raise KeyError(f"Unknown tool: {name!r}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValueError(f"Tool arguments must be a JSON object, got {type(arguments).__name__}")
        return self._handlers[name](**arguments)

    # ─── Path & Sandbox Helpers ───

    def _is_path_allowed(self, path: str) -> bool:
        if not isinstance(path, str) or not path.strip():
            return False
        if not self._allowed_roots:
            return True
        cleaned = path.strip()
        # Block Windows UNC / device paths BEFORE os.path.realpath() to avoid outbound SMB/NTLM probes.
        if os.name == "nt" and _is_unc_or_device_path(cleaned) and not self._allow_unc_roots:
            return False
        real_target = _real_path_key(cleaned)
        for root in self._allowed_roots:
            try:
                if os.path.commonpath([real_target, root]) == root:
                    return True
            except ValueError:
                continue
        return False

    def _assert_path_allowed(self, path: str, *, label: str = "path") -> str:
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"{label} must be a non-empty path string")
        cleaned = path.strip()
        if not self._is_path_allowed(cleaned):
            raise PermissionError(
                f"Access denied for {label} {cleaned!r}: outside allowed roots"
            )
        return os.path.abspath(os.path.normpath(cleaned))

    def _load_translation_map(self, folder_path: str) -> Dict[str, str]:
        """Return ``{canonical_translated_path: abs_source_path}`` from ``translation_map.json``."""
        map_path = os.path.join(folder_path, "translation_map.json")
        if not self._is_path_allowed(map_path) or not os.path.isfile(map_path):
            return {}
        try:
            with open(map_path, "r", encoding="utf-8") as handle:
                raw_map = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(raw_map, dict):
            return {}
        result: Dict[str, str] = {}
        for translated, source in raw_map.items():
            if isinstance(translated, str) and isinstance(source, str):
                result[_canonical_path_key(translated)] = os.path.abspath(os.path.normpath(source))
        return result

    def _build_reverse_translation_map(self, output_dir: Optional[str]) -> Dict[str, str]:
        """Return ``{canonical_source_path: abs_translated_path}`` restricted to allowed roots."""
        if not output_dir or not self._is_path_allowed(output_dir) or not os.path.isdir(output_dir):
            return {}
        map_path = os.path.join(output_dir, "translation_map.json")
        if not self._is_path_allowed(map_path) or not os.path.isfile(map_path):
            return {}
        try:
            with open(map_path, "r", encoding="utf-8") as handle:
                raw_map = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(raw_map, dict):
            return {}
        reverse: Dict[str, str] = {}
        for translated, source in raw_map.items():
            if isinstance(translated, str) and isinstance(source, str):
                abs_translated = os.path.abspath(os.path.normpath(translated))
                if self._is_path_allowed(abs_translated) and os.path.isfile(abs_translated):
                    reverse[_canonical_path_key(source)] = abs_translated
        return reverse

    def _update_translation_map_entry(self, output_path: str, source_path: str) -> None:
        """Atomically record ``output_path -> source_path`` in ``translation_map.json``."""
        out_dir = os.path.dirname(os.path.abspath(output_path))
        src_dir = os.path.dirname(os.path.abspath(source_path))
        if not out_dir or _real_path_key(out_dir) == _real_path_key(src_dir):
            return
        if not self._is_path_allowed(out_dir):
            return
        map_path = os.path.join(out_dir, "translation_map.json")
        if not self._is_path_allowed(map_path) or (self._allowed_roots and os.path.islink(map_path)):
            return
        existing: Dict[str, str] = {}
        if os.path.isfile(map_path):
            try:
                with open(map_path, "r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                if isinstance(parsed, dict):
                    existing = {
                        str(k): str(v)
                        for k, v in parsed.items()
                        if isinstance(k, str) and isinstance(v, str)
                    }
            except (OSError, ValueError):
                existing = {}

        norm_out = os.path.normpath(os.path.abspath(output_path))
        norm_src = os.path.normpath(os.path.abspath(source_path))
        out_key = _canonical_path_key(norm_out)
        # Replace any case-variant duplicate key cleanly
        matched_key = next((k for k in existing if _canonical_path_key(k) == out_key), None)
        if matched_key is not None and existing[matched_key] == norm_src and matched_key == norm_out:
            return
        if matched_key is not None and matched_key != norm_out:
            existing.pop(matched_key, None)
        existing[norm_out] = norm_src
        try:
            _atomic_write_json(map_path, existing, indent=2, backup=False)
        except OSError as exc:
            logger.warning("Failed to update translation_map.json %s: %s", map_path, exc)

    def _update_last_export_dir_metadata(
        self,
        json_path: Optional[str],
        source_path: str,
        out_dir: Optional[str],
        *,
        clear_skip_translation_pending: bool = False,
    ) -> None:
        """Update ``last_export_dir`` (and optionally clear ``skip_translation_pending``) without touching regions."""
        if not json_path or not self._is_path_allowed(json_path) or not os.path.isfile(json_path):
            return
        norm_out_dir: Optional[str] = None
        if out_dir:
            candidate_out = os.path.normpath(os.path.abspath(out_dir))
            if _real_path_key(candidate_out) != _real_path_key(
                os.path.dirname(os.path.abspath(source_path))
            ):
                norm_out_dir = candidate_out
        if norm_out_dir is None and not clear_skip_translation_pending:
            return
        helpers = _get_desktop_helpers()
        with self._json_io_lock:
            try:
                full_doc, indent = helpers.batch_edit_engine.read_json_document(json_path)
                image_key, page_data = _select_page_entry(full_doc, source_path)
                if image_key is None or not isinstance(full_doc.get(image_key), dict) or page_data is None:
                    return
                changed = False
                if norm_out_dir is not None and page_data.get("last_export_dir") != norm_out_dir:
                    full_doc[image_key]["last_export_dir"] = norm_out_dir
                    changed = True
                if clear_skip_translation_pending and "skip_translation_pending" in full_doc[image_key]:
                    full_doc[image_key].pop("skip_translation_pending", None)
                    changed = True
                if not changed:
                    return
                _atomic_write_json(json_path, full_doc, indent=indent, backup=False)
            except (OSError, ValueError) as exc:
                logger.warning("Failed to update last_export_dir in %s: %s", json_path, exc)

    def _resolve_source_image(
        self,
        image_path: str,
        *,
        output_dir: Optional[str] = None,
    ) -> Tuple[str, Optional[str]]:
        """Resolve ``image_path`` to ``(source_path, mapped_rendered_path)``."""
        checked = self._assert_path_allowed(image_path, label="image_path")
        if not os.path.isfile(checked):
            raise FileNotFoundError(f"Image file not found: {checked}")

        # Case 1: Caller passed a translated output image located next to translation_map.json
        tmap = self._load_translation_map(os.path.dirname(checked))
        mapped_source = tmap.get(_canonical_path_key(checked))
        if mapped_source:
            self._assert_path_allowed(mapped_source, label="mapped source image")
            if os.path.isfile(mapped_source):
                return mapped_source, checked

        # Case 2: Caller passed editor_base work image or regular source image
        source_path = os.path.abspath(os.path.normpath(resolve_original_image_path(checked)))
        if source_path != checked:
            self._assert_path_allowed(source_path, label="resolved source image")
            if not os.path.isfile(source_path):
                source_path = checked

        rendered_hint = None
        if output_dir:
            checked_out = self._assert_path_allowed(output_dir, label="output_dir")
            reverse = self._build_reverse_translation_map(checked_out)
            rendered_hint = reverse.get(_canonical_path_key(source_path))
        return source_path, rendered_hint

    def _load_raw_config_dict(self, config_path: Optional[str] = None) -> Dict[str, Any]:
        candidates: list[str] = []
        if config_path:
            checked = self._assert_path_allowed(config_path, label="config_path")
            if not os.path.isfile(checked):
                raise FileNotFoundError(f"Config file not found: {checked}")
            candidates.append(checked)
        elif self._default_config_path:
            if not os.path.isfile(self._default_config_path):
                raise FileNotFoundError(
                    f"Configured default config file not found: {self._default_config_path}"
                )
            candidates.append(self._default_config_path)
        else:
            for name in ("config.json", "config-example.json"):
                candidate = get_config_path(name)
                if os.path.isfile(candidate):
                    candidates.append(candidate)

        merged: Dict[str, Any] = {}
        # Load default example first, then user config on top if both exist
        for path in reversed(candidates):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                if isinstance(parsed, dict):
                    for key, value in parsed.items():
                        if isinstance(value, dict) and isinstance(merged.get(key), dict):
                            merged[key] = {**merged[key], **value}
                        else:
                            merged[key] = value
            except (OSError, ValueError) as exc:
                logger.warning("Failed to load config %s: %s", path, exc)
                if config_path or self._default_config_path:
                    raise ValueError(f"Invalid config JSON {path}: {exc}") from exc
        return merged

    def _find_existing_rendered_path(
        self,
        source_path: str,
        *,
        page_data: Optional[Dict[str, Any]] = None,
        output_dir: Optional[str] = None,
        rendered_hint: Optional[str] = None,
        reverse_map: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        if (
            rendered_hint
            and self._is_path_allowed(rendered_hint)
            and os.path.isfile(rendered_hint)
            and not _paths_refer_to_same_file(rendered_hint, source_path)
        ):
            return os.path.abspath(rendered_hint)
        if reverse_map:
            mapped = reverse_map.get(_canonical_path_key(source_path))
            if (
                mapped
                and self._is_path_allowed(mapped)
                and os.path.isfile(mapped)
                and not _paths_refer_to_same_file(mapped, source_path)
            ):
                return os.path.abspath(mapped)

        stem, src_ext = os.path.splitext(os.path.basename(source_path))
        source_dir = os.path.dirname(source_path)
        book_dir_name = os.path.basename(source_dir)

        candidate_dirs: list[str] = []
        if output_dir:
            candidate_dirs.append(os.path.abspath(output_dir))
            if book_dir_name:
                candidate_dirs.append(os.path.abspath(os.path.join(output_dir, book_dir_name)))
        if isinstance(page_data, dict):
            last_dir = page_data.get("last_export_dir")
            if isinstance(last_dir, str) and last_dir.strip():
                candidate_dirs.append(os.path.abspath(last_dir.strip()))
        if self._default_output_dir:
            candidate_dirs.append(self._default_output_dir)
            if book_dir_name:
                candidate_dirs.append(os.path.abspath(os.path.join(self._default_output_dir, book_dir_name)))
        candidate_dirs.append(os.path.join(get_work_dir(source_path), "result"))

        exts_to_try = [src_ext.lower()] + [
            ext for ext in (".png", ".jpg", ".jpeg", ".webp", ".avif") if ext != src_ext.lower()
        ]
        seen_dirs: set[str] = set()
        for directory in candidate_dirs:
            if not self._is_path_allowed(directory):
                continue
            dir_key = _real_path_key(directory)
            if dir_key in seen_dirs or not os.path.isdir(directory):
                continue
            seen_dirs.add(dir_key)
            for ext in exts_to_try:
                candidate = os.path.join(directory, f"{stem}{ext}")
                if (
                    self._is_path_allowed(candidate)
                    and os.path.isfile(candidate)
                    and not _paths_refer_to_same_file(candidate, source_path)
                ):
                    return os.path.abspath(candidate)
        return None

    def _assert_not_protected_project_image(
        self,
        candidate_output: str,
        source_path: str,
    ) -> None:
        protected = [
            ("raw source image", source_path),
            ("inpainted base image", find_inpainted_path(source_path)),
            ("inpainted base image", get_inpainted_path(source_path, create_dir=False)),
            ("editor work image", find_work_image_path(source_path)),
            ("editor work image", get_work_image_path(source_path, create_dir=False)),
        ]
        for label, target in protected:
            if target and _paths_refer_to_same_file(candidate_output, target):
                raise ValueError(
                    f"Refusing to overwrite the {label}; specify a different output_path or output_dir"
                )

    def _resolve_rerender_output_path(
        self,
        source_path: str,
        *,
        page_data: Optional[Dict[str, Any]],
        raw_config: Dict[str, Any],
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        rendered_hint: Optional[str] = None,
    ) -> str:
        stem, src_ext = os.path.splitext(os.path.basename(source_path))
        cli_cfg = raw_config.get("cli") if isinstance(raw_config.get("cli"), dict) else {}
        app_cfg = raw_config.get("app") if isinstance(raw_config.get("app"), dict) else {}

        if output_path:
            resolved_out = self._assert_path_allowed(output_path, label="output_path")
            self._assert_not_protected_project_image(resolved_out, source_path)
            return resolved_out

        # Determine target format extension (strict allowlist prevents path traversal via cli.format)
        sanitized_fmt = _sanitize_output_format(cli_cfg.get("format"))
        ext = sanitized_fmt or (src_ext.lower().lstrip(".") or "png")

        target_dir: Optional[str] = None
        if output_dir:
            target_dir = self._assert_path_allowed(output_dir, label="output_dir")
        elif (
            rendered_hint
            and self._is_path_allowed(rendered_hint)
            and not _paths_refer_to_same_file(rendered_hint, source_path)
        ):
            self._assert_not_protected_project_image(rendered_hint, source_path)
            return self._assert_path_allowed(rendered_hint, label="output_path")
        elif (
            isinstance(page_data, dict)
            and isinstance(page_data.get("last_export_dir"), str)
            and page_data["last_export_dir"].strip()
        ):
            candidate_dir = os.path.abspath(page_data["last_export_dir"].strip())
            if self._is_path_allowed(candidate_dir):
                target_dir = candidate_dir
        if not target_dir and self._default_output_dir and self._is_path_allowed(self._default_output_dir):
            target_dir = self._default_output_dir
        if not target_dir and cli_cfg.get("save_to_source_dir", False):
            target_dir = os.path.join(get_work_dir(source_path), "result")
        if not target_dir:
            configured = app_cfg.get("last_output_path")
            if isinstance(configured, str) and configured.strip():
                candidate_dir = os.path.abspath(configured.strip())
                if self._is_path_allowed(candidate_dir) and os.path.isdir(candidate_dir):
                    book_name = os.path.basename(os.path.normpath(os.path.dirname(source_path)))
                    if (
                        book_name
                        and os.path.basename(os.path.normpath(candidate_dir)).casefold()
                        != book_name.casefold()
                    ):
                        book_subdir = os.path.join(candidate_dir, book_name)
                        if self._is_path_allowed(book_subdir):
                            candidate_dir = book_subdir
                    target_dir = candidate_dir
        if not target_dir:
            target_dir = os.path.join(get_work_dir(source_path), "result")

        candidate_file = os.path.join(target_dir, f"{stem}.{ext}")
        # Hard safety guard: NEVER overwrite the raw source / inpainted / editor_base image.
        try:
            self._assert_not_protected_project_image(candidate_file, source_path)
        except ValueError:
            safe_dir = os.path.join(get_work_dir(source_path), "result")
            candidate_file = os.path.join(safe_dir, f"{stem}.{ext}")
            self._assert_not_protected_project_image(candidate_file, source_path)
        return self._assert_path_allowed(candidate_file, label="output_path")

    def _scan_folder_images(
        self,
        folder: str,
        *,
        recursive: bool = True,
    ) -> List[str]:
        checked_folder = self._assert_path_allowed(folder, label="folder")
        if not os.path.isdir(checked_folder):
            raise FileNotFoundError(f"Folder not found: {checked_folder}")

        work_dir_cf = WORK_DIR_NAME.casefold()
        image_files: list[str] = []
        if recursive:
            for root, dirs, files in os.walk(checked_folder):
                if not self._is_path_allowed(root):
                    dirs[:] = []
                    continue
                dirs[:] = [
                    d
                    for d in dirs
                    if d.casefold() != work_dir_cf
                    and self._is_path_allowed(os.path.join(root, d))
                ]
                dirs.sort(key=_natural_sort_key)
                current: list[str] = []
                for fname in files:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext in _SUPPORTED_EXTS:
                        fpath = os.path.join(root, fname)
                        if os.path.isfile(fpath) and self._is_path_allowed(fpath):
                            current.append(os.path.abspath(fpath))
                current.sort(key=_natural_sort_key)
                image_files.extend(current)
        else:
            current = []
            for fname in os.listdir(checked_folder):
                ext = os.path.splitext(fname)[1].lower()
                if ext in _SUPPORTED_EXTS:
                    fpath = os.path.join(checked_folder, fname)
                    if os.path.isfile(fpath) and self._is_path_allowed(fpath):
                        current.append(os.path.abspath(fpath))
            current.sort(key=_natural_sort_key)
            image_files.extend(current)
        return image_files

    def _read_page_json_safe(
        self,
        source_path: str,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str], Optional[Dict[str, Any]], int]:
        """Read ``_translations.json`` for ``source_path``.

        Returns ``(json_path, full_doc, image_key, page_data, indent)``.
        """
        helpers = _get_desktop_helpers()
        json_path = find_json_path(source_path)
        if not json_path:
            return None, None, None, None, 4
        self._assert_path_allowed(json_path, label="json_path")
        data, indent = helpers.batch_edit_engine.read_json_document(json_path)
        image_key, page_data = _select_page_entry(data, source_path)
        return json_path, data, image_key, page_data, indent

    def _summarize_region(self, index: int, region: Dict[str, Any]) -> Dict[str, Any]:
        helpers = _get_desktop_helpers()
        visible = helpers.batch_edit_engine.region_visible_text(region)
        source_text = region.get("text")
        if source_text is None:
            texts = region.get("texts")
            source_text = " ".join(str(t) for t in texts) if isinstance(texts, list) else ""
        else:
            source_text = str(source_text)

        raw_trans = helpers.storage_text_to_editor_text(region.get("translation_raw", ""))
        _, display_bbox, source_bbox = _region_world_polygon_and_bboxes(region)

        direction = region.get("direction", "auto")
        try:
            direction_norm = _normalize_direction(direction)
        except ValueError:
            direction_norm = str(direction or "auto")

        fg_hex = _extract_region_color_hex(region, keys=("font_color", "fg_colors", "fg_color"))
        bg_hex = _extract_region_color_hex(region, keys=("bg_colors", "bg_color", "text_stroke_color"))

        has_rich_text = False
        if region.get("translation_rich") is not None:
            try:
                has_rich_text = document_has_styling(
                    ensure_rich_text_document(region.get("translation_rich"))
                )
            except (TypeError, ValueError):
                has_rich_text = False

        stroke_width = region.get("stroke_width")
        if stroke_width is None:
            stroke_width = region.get("default_stroke_width")

        summary: Dict[str, Any] = {
            "region_id": index,
            "source_text": source_text,
            "translation": visible,
            "direction": direction_norm,
            "alignment": str(region.get("alignment", "auto") or "auto"),
            "font_size": region.get("font_size"),
            "fg_color": fg_hex,
            "bg_color": bg_hex,
            "stroke_width": stroke_width,
            "font_family": str(region.get("font_family") or ""),
            "angle": region.get("angle", 0),
            "line_spacing": region.get("line_spacing", 1.0),
            "letter_spacing": region.get("letter_spacing", 1.0),
            "target_lang": str(region.get("target_lang") or ""),
            "bbox": display_bbox,
            "has_rich_text": has_rich_text,
        }
        if raw_trans and raw_trans != visible:
            summary["translation_raw"] = raw_trans
        if source_bbox is not None and source_bbox != display_bbox:
            summary["source_bbox"] = source_bbox
        if region.get("has_custom_white_frame"):
            summary["has_custom_white_frame"] = True
        if region.get("is_block_box"):
            summary["is_block_box"] = True
        est_lines = _extract_estimated_line_count(region)
        if est_lines is not None:
            summary["estimated_line_count"] = est_lines
        return summary

    # ─── Tool 1: list_pages ───

    def list_pages(
        self,
        folder: str,
        output_dir: Optional[str] = None,
        recursive: bool = True,
    ) -> Dict[str, Any]:
        checked_folder = self._assert_path_allowed(folder, label="folder")
        checked_output = (
            self._assert_path_allowed(output_dir, label="output_dir")
            if output_dir
            else None
        )
        recursive_flag = _parse_bool_arg(recursive, field_name="recursive", default=True)
        helpers = _get_desktop_helpers()

        images = self._scan_folder_images(checked_folder, recursive=recursive_flag)
        reverse_map = self._build_reverse_translation_map(checked_output)
        folder_tmaps: Dict[str, Dict[str, str]] = {}

        pages: list[Dict[str, Any]] = []
        counts = {"translated": 0, "inpainted": 0, "detected": 0, "unprocessed": 0}

        for page_index, img_path in enumerate(images):
            parent = os.path.dirname(img_path)
            if parent not in folder_tmaps:
                folder_tmaps[parent] = self._load_translation_map(parent)
            mapped_source = folder_tmaps[parent].get(_canonical_path_key(img_path))
            if (
                mapped_source
                and os.path.isfile(mapped_source)
                and self._is_path_allowed(mapped_source)
            ):
                source_path = mapped_source
                rendered_hint: Optional[str] = img_path
            else:
                resolved_orig = os.path.abspath(resolve_original_image_path(img_path))
                source_path = (
                    resolved_orig
                    if self._is_path_allowed(resolved_orig) and os.path.isfile(resolved_orig)
                    else img_path
                )
                rendered_hint = None

            json_path = find_json_path(source_path)
            if json_path and not self._is_path_allowed(json_path):
                json_path = None
            inpainted_path = find_inpainted_path(source_path)
            if inpainted_path and not self._is_path_allowed(inpainted_path):
                inpainted_path = None

            page_data: Optional[Dict[str, Any]] = None
            status = "unprocessed"
            region_count = 0
            translated_region_count = 0
            has_mask = False
            json_error = None

            if json_path:
                try:
                    data, _ = helpers.batch_edit_engine.read_json_document(json_path)
                    _, page_data = _select_page_entry(data, source_path)
                except (OSError, ValueError) as exc:
                    json_error = str(exc)
                    page_data = None

            if page_data is not None:
                regions = page_data.get("regions") or []
                region_count = len(regions)
                status = _resolve_page_status(page_data)
                if status == "inpainted":
                    translated_region_count = 0
                else:
                    translated_region_count = sum(
                        1
                        for r in regions
                        if isinstance(r, dict) and helpers.batch_edit_engine.region_visible_text(r).strip()
                    )
                has_mask = bool(page_data.get("mask_raw"))

            rendered_path = self._find_existing_rendered_path(
                source_path,
                page_data=page_data,
                output_dir=checked_output,
                rendered_hint=rendered_hint,
                reverse_map=reverse_map,
            )
            counts[status] += 1

            entry: Dict[str, Any] = {
                "page_index": page_index,
                "name": os.path.basename(source_path),
                "status": status,
                "region_count": region_count,
                "translated_region_count": translated_region_count,
                "has_mask": has_mask,
                "has_inpainted": bool(inpainted_path),
                "source_path": source_path,
                "json_path": json_path,
                "inpainted_path": inpainted_path,
                "rendered_path": rendered_path,
            }
            if json_error:
                entry["json_error"] = json_error
            pages.append(entry)

        return {
            "folder": checked_folder,
            "page_count": len(pages),
            "summary": counts,
            "pages": pages,
        }

    # ─── Tool 2: get_book_texts ───

    def get_book_texts(
        self,
        folder: str,
        output_dir: Optional[str] = None,
        recursive: bool = True,
        include_empty_pages: bool = False,
    ) -> Dict[str, Any]:
        recursive_flag = _parse_bool_arg(recursive, field_name="recursive", default=True)
        include_empty = _parse_bool_arg(
            include_empty_pages, field_name="include_empty_pages", default=False
        )
        listing = self.list_pages(folder=folder, output_dir=output_dir, recursive=recursive_flag)
        helpers = _get_desktop_helpers()

        compact_pages: list[Dict[str, Any]] = []
        pages_with_regions = 0
        total_regions = 0

        for page_info in listing["pages"]:
            json_path = page_info.get("json_path")
            regions_out: list[Dict[str, Any]] = []
            if json_path:
                try:
                    data, _ = helpers.batch_edit_engine.read_json_document(json_path)
                    _, page_data = _select_page_entry(data, page_info["source_path"])
                except (OSError, ValueError):
                    page_data = None
                if page_data is not None:
                    for idx, region in enumerate(page_data.get("regions") or []):
                        if not isinstance(region, dict):
                            continue
                        src = region.get("text")
                        if src is None:
                            texts = region.get("texts")
                            src = " ".join(str(t) for t in texts) if isinstance(texts, list) else ""
                        else:
                            src = str(src)
                        direction_raw = region.get("direction", "auto")
                        try:
                            direction_norm = _normalize_direction(direction_raw)
                        except ValueError:
                            direction_norm = str(direction_raw or "auto")
                        has_rich = False
                        if region.get("translation_rich") is not None:
                            try:
                                has_rich = document_has_styling(
                                    ensure_rich_text_document(region.get("translation_rich"))
                                )
                            except (TypeError, ValueError):
                                has_rich = False
                        region_entry: Dict[str, Any] = {
                            "region_id": idx,
                            "source_text": src,
                            "translation": helpers.batch_edit_engine.region_visible_text(region),
                            "direction": direction_norm,
                            "font_size": region.get("font_size"),
                            "has_rich_text": has_rich,
                        }
                        est_lines = _extract_estimated_line_count(region)
                        if est_lines is not None:
                            region_entry["estimated_line_count"] = est_lines
                        regions_out.append(region_entry)

            if regions_out:
                pages_with_regions += 1
                total_regions += len(regions_out)
            elif not include_empty:
                continue

            compact_pages.append(
                {
                    "page_index": page_info["page_index"],
                    "name": page_info["name"],
                    "source_path": page_info["source_path"],
                    "status": page_info["status"],
                    "regions": regions_out,
                }
            )

        return {
            "folder": listing["folder"],
            "page_count": listing["page_count"],
            "pages_with_regions": pages_with_regions,
            "total_regions": total_regions,
            "pages": compact_pages,
        }

    # ─── Tool 3: inspect_page ───

    def inspect_page(
        self,
        image_path: str,
        output_dir: Optional[str] = None,
        draw_overlay: bool = True,
        overlay_on: str = "auto",
        crop_region_id: Optional[int] = None,
        crop_bbox: Optional[Sequence[float]] = None,
        include_image_data: bool = False,
    ) -> Dict[str, Any]:
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=True)
        include_img_flag = _parse_bool_arg(
            include_image_data, field_name="include_image_data", default=False
        )
        if crop_region_id is not None and crop_bbox is not None:
            raise ValueError("Specify at most one of 'crop_region_id' or 'crop_bbox'")
        if crop_region_id is not None and (isinstance(crop_region_id, bool) or not isinstance(crop_region_id, int)):
            raise ValueError(f"crop_region_id must be an integer, got {crop_region_id!r}")
        parsed_crop_bbox = (
            _parse_bbox(crop_bbox, field_name="crop_bbox") if crop_bbox is not None else None
        )

        source_path, rendered_hint = self._resolve_source_image(
            image_path, output_dir=output_dir
        )
        checked_output = (
            self._assert_path_allowed(output_dir, label="output_dir")
            if output_dir
            else None
        )
        overlay_mode = str(overlay_on or "auto").strip().lower()
        if overlay_mode not in ("auto", "rendered", "source", "inpainted"):
            raise ValueError(
                f"Invalid overlay_on: {overlay_on!r} (expected 'auto', 'rendered', 'source', or 'inpainted')"
            )

        json_path, _, _, page_data, _ = self._read_page_json_safe(source_path)
        work_image_path = _resolve_valid_work_image_path(source_path, page_data)
        if work_image_path and not self._is_path_allowed(work_image_path):
            work_image_path = None
        inpainted_path = find_inpainted_path(source_path)
        if inpainted_path and not self._is_path_allowed(inpainted_path):
            inpainted_path = None
        reverse_map = self._build_reverse_translation_map(checked_output)
        rendered_path = self._find_existing_rendered_path(
            source_path,
            page_data=page_data,
            output_dir=checked_output,
            rendered_hint=rendered_hint,
            reverse_map=reverse_map,
        )

        display_source_path = work_image_path or source_path
        img_w, img_h = _resolve_region_coord_size(
            source_path,
            page_data,
            work_image_path=work_image_path,
            inpainted_path=inpainted_path,
        )

        indexed_regions: list[Tuple[int, Dict[str, Any]]] = []
        status = "unprocessed"
        has_mask = False
        has_overlays = False
        if page_data is not None:
            # Preserve exact indices from page_data["regions"] so region_id aligns with edit_regions.
            for idx, item in enumerate(page_data.get("regions") or []):
                if isinstance(item, dict):
                    indexed_regions.append((idx, item))
            status = _resolve_page_status(page_data)
            has_mask = bool(page_data.get("mask_raw"))
            has_overlays = bool(
                page_data.get("paint_overlay")
                or page_data.get("stamp_overlay")
                or page_data.get("paste_overlays")
                or find_paint_overlay_path(source_path)
            )

        regions_summary = [
            self._summarize_region(idx, region)
            for idx, region in indexed_regions
        ]

        # Select clean view base shared by numbered overlay and optional crop zoom.
        note: Optional[str] = None
        if overlay_mode == "auto":
            if rendered_path and status not in ("detected", "inpainted"):
                view_base_path = rendered_path
                view_base_used = "rendered"
            else:
                view_base_path = display_source_path
                view_base_used = "source"
        elif overlay_mode == "rendered":
            if rendered_path:
                view_base_path = rendered_path
                view_base_used = "rendered"
            else:
                view_base_path = display_source_path
                view_base_used = "source"
                note = "Rendered image not found; used source image instead."
        elif overlay_mode == "inpainted":
            if inpainted_path:
                view_base_path = inpainted_path
                view_base_used = "inpainted"
            else:
                view_base_path = display_source_path
                view_base_used = "source"
                note = "Inpainted image not found; used source image instead."
        else:
            view_base_path = display_source_path
            view_base_used = "source"

        stem = os.path.splitext(os.path.basename(source_path))[0]
        preview_dir = os.path.join(get_work_dir(source_path), MCP_PREVIEWS_SUBDIR)

        overlay_path: Optional[str] = None
        overlay_base_used: Optional[str] = None
        if draw_overlay_flag:
            overlay_base_used = view_base_used
            target_overlay_path = os.path.join(
                preview_dir, f"{stem}_{overlay_base_used}_overlay.jpg"
            )
            self._assert_path_allowed(target_overlay_path, label="overlay_path")
            overlay_meta = _draw_numbered_overlay(
                view_base_path,
                indexed_regions,
                target_overlay_path,
                coord_size=(img_w, img_h),
            )
            overlay_path = overlay_meta["overlay_path"]

        crop_path: Optional[str] = None
        crop_bbox_used: Optional[List[int]] = None
        if crop_region_id is not None or parsed_crop_bbox is not None:
            if crop_region_id is not None:
                matched_region = next(
                    (reg for r_idx, reg in indexed_regions if r_idx == crop_region_id),
                    None,
                )
                if matched_region is None:
                    raise ValueError(
                        f"crop_region_id={crop_region_id} not found on page (region_count={len(indexed_regions)})"
                    )
                _, disp_box, src_box = _region_world_polygon_and_bboxes(matched_region)
                raw_box = (src_box or disp_box) if view_base_used == "source" else (disp_box or src_box)
                if raw_box is None:
                    raise ValueError(f"Region #{crop_region_id} has no valid bounding box to crop")
                bw = max(1, raw_box[2] - raw_box[0])
                bh = max(1, raw_box[3] - raw_box[1])
                pad = max(36, int(round(0.35 * max(bw, bh))))
                crop_coord = (
                    float(max(0, raw_box[0] - pad)),
                    float(max(0, raw_box[1] - pad)),
                    float(min(img_w, raw_box[2] + pad)),
                    float(min(img_h, raw_box[3] + pad)),
                )
                crop_filename = f"{stem}_{view_base_used}_crop_r{crop_region_id}.jpg"
            else:
                assert parsed_crop_bbox is not None
                crop_coord = parsed_crop_bbox
                bx1, by1, bx2, by2 = (int(round(v)) for v in parsed_crop_bbox)
                crop_filename = f"{stem}_{view_base_used}_crop_{bx1}_{by1}_{bx2}_{by2}.jpg"

            target_crop_path = os.path.join(preview_dir, crop_filename)
            self._assert_path_allowed(target_crop_path, label="crop_path")
            crop_meta = _save_zoomed_crop_preview(
                view_base_path,
                crop_coord,
                target_crop_path,
                coord_size=(img_w, img_h),
                target_max_side=1280,
            )
            crop_path = crop_meta["crop_path"]
            crop_bbox_used = crop_meta["crop_bbox_used"]

        result: Dict[str, Any] = {
            "name": os.path.basename(source_path),
            "status": status,
            "image_size": [img_w, img_h],
            "region_count": len(regions_summary),
            "has_mask": has_mask,
            "has_inpainted": bool(inpainted_path),
            "has_overlays": has_overlays,
            "source_path": source_path,
            "work_image_path": work_image_path,
            "json_path": json_path,
            "inpainted_path": inpainted_path,
            "rendered_path": rendered_path,
            "overlay_path": overlay_path,
            "overlay_base_used": overlay_base_used,
            "regions": regions_summary,
        }
        if crop_path is not None:
            result["crop_path"] = crop_path
            result["crop_bbox_used"] = crop_bbox_used
            result["crop_base_used"] = view_base_used
        if note:
            result["note"] = note
        if include_img_flag:
            preview_target = crop_path or overlay_path or rendered_path or display_source_path
            result["_mcp_image_paths"] = [preview_target]
        return result

    # ─── Tool 4: edit_regions ───

    def _apply_translation_update(
        self,
        region: Dict[str, Any],
        new_text: str,
        *,
        clear_rich_text: bool = False,
    ) -> None:
        helpers = _get_desktop_helpers()
        post_plain = helpers.storage_text_to_editor_text(str(new_text))
        storage_text = helpers.plain_text_to_storage_text(post_plain)

        has_styled_rich = False
        if not clear_rich_text and region.get("translation_rich") is not None:
            try:
                has_styled_rich = document_has_styling(
                    ensure_rich_text_document(region.get("translation_rich"))
                )
            except (TypeError, ValueError):
                has_styled_rich = False

        if has_styled_rich:
            doc = helpers.document_from_region(region)
            raw_old_plain = helpers.visible_text_from_document(doc)
            pre_collapsed = _COLLAPSE_BREAKS_RE.sub("\n", raw_old_plain)
            post_collapsed = _COLLAPSE_BREAKS_RE.sub("\n", post_plain)

            # No-op text echo: keep existing translation_rich and translation_raw untouched.
            if pre_collapsed == post_collapsed:
                if region.get("translation") != storage_text:
                    region["translation"] = storage_text
                    region["translation_raw"] = storage_text
                elif "translation_raw" not in region:
                    region["translation_raw"] = storage_text
                return

            ops = _compute_text_diff_ops(pre_collapsed, post_collapsed)
            if ops is not None:
                try:
                    raw_index = helpers.batch_edit_engine._collapsed_index_map(raw_old_plain)
                    carried: list[tuple] = []
                    carried_ruby_texts: set[str] = set()
                    matcher = difflib.SequenceMatcher(None, pre_collapsed, post_collapsed, autojunk=False)
                    shift = 0
                    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                        if tag == "equal":
                            continue
                        inserted = post_collapsed[j1:j2]
                        # Carry style ONLY for replacements, never pure insertions before a styled/ruby node.
                        if tag == "replace" and inserted and i1 < len(raw_index):
                            style, node_type, ruby_text = helpers.batch_edit_engine._style_at(
                                doc, raw_index[i1]
                            )
                            if style or node_type:
                                carried.append(
                                    (i1 + shift, i1 + shift + len(inserted), style, node_type, ruby_text)
                                )
                                if node_type == "ruby" and ruby_text:
                                    carried_ruby_texts.add(ruby_text)
                        shift += (j2 - j1) - (i2 - i1)

                    direction_norm = helpers.batch_edit_engine._region_direction(region)
                    rich = sync_region_rich_translation(
                        region.get("translation_rich"),
                        {"ops": ops, "pre_text": pre_collapsed, "post_text": post_collapsed},
                        raw_mode=False,
                        new_translation=storage_text,
                        direction_value=direction_norm,
                        old_translation=str(region.get("translation", "") or ""),
                    )
                    text_changed = region.get("translation") != storage_text
                    region["translation"] = storage_text
                    if text_changed or "translation_raw" not in region:
                        region["translation_raw"] = storage_text
                    if rich is not None:
                        region["translation_rich"] = rich
                    else:
                        region.pop("translation_rich", None)
                    # Always restore carried styles even when replacing the sole styled span made rich=None.
                    if carried:
                        helpers.batch_edit_engine._restore_replaced_styles(region, carried)
                        if carried_ruby_texts and isinstance(region.get("translation_rich"), dict):
                            _merge_adjacent_ruby_nodes(
                                region["translation_rich"],
                                target_ruby_texts=carried_ruby_texts,
                            )
                    if region.get("translation_rich") is not None:
                        try:
                            if is_redundant_plain_document(region.get("translation_rich"), storage_text):
                                region.pop("translation_rich", None)
                        except (TypeError, ValueError):
                            pass
                    return
                except Exception as exc:
                    logger.warning("Rich-text diff sync failed; falling back to plain text: %s", exc)

        text_changed = region.get("translation") != storage_text
        region["translation"] = storage_text
        if text_changed or "translation_raw" not in region:
            region["translation_raw"] = storage_text
        region.pop("translation_rich", None)

    def _build_new_region(
        self,
        spec: Dict[str, Any],
        *,
        default_target_lang: str,
        include_white_frame: bool,
    ) -> Dict[str, Any]:
        unknown_keys = sorted(set(spec.keys()) - _ALLOWED_ADD_KEYS)
        if unknown_keys:
            raise ValueError(f"Unknown field(s) in add operation: {unknown_keys}")
        if "bbox" not in spec:
            raise ValueError("add operation requires 'bbox': [x1, y1, x2, y2]")
        x1, y1, x2, y2 = _parse_bbox(spec["bbox"], field_name="add.bbox")
        w = x2 - x1
        h = y2 - y1
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0

        direction = (
            _normalize_direction(spec["direction"])
            if spec.get("direction") is not None
            else ("v" if h > w * 1.1 else "h")
        )
        alignment = (
            _normalize_alignment(spec["alignment"])
            if spec.get("alignment") is not None
            else "auto"
        )

        raw_translation = str(spec.get("translation", "") or "")
        if spec.get("font_size") is not None:
            font_size = _parse_font_size(spec["font_size"], field_name="add.font_size")
        else:
            font_size = _estimate_new_region_font_size(
                w,
                h,
                direction=direction,
                translation=raw_translation,
            )

        fg_in = spec.get("fg_color", spec.get("font_color", spec.get("fg_colors")))
        fg_rgb = (
            _parse_color_rgb(fg_in, field_name="fg_color")
            if fg_in is not None
            else [0, 0, 0]
        )
        bg_in = spec.get("bg_color", spec.get("bg_colors"))
        bg_rgb = (
            _parse_color_rgb(bg_in, field_name="bg_color")
            if bg_in is not None
            else [255, 255, 255]
        )

        stroke_width = (
            _parse_finite_float(spec["stroke_width"], field_name="stroke_width", min_value=0.0)
            if spec.get("stroke_width") is not None
            else 0.07
        )
        angle = (
            _parse_finite_float(spec["angle"], field_name="angle")
            if spec.get("angle") is not None
            else 0.0
        )
        line_spacing = (
            _parse_finite_float(spec["line_spacing"], field_name="line_spacing", strictly_positive=True)
            if spec.get("line_spacing") is not None
            else 1.0
        )
        letter_spacing = (
            _parse_finite_float(spec["letter_spacing"], field_name="letter_spacing", strictly_positive=True)
            if spec.get("letter_spacing") is not None
            else 1.0
        )

        source_text = str(spec.get("source_text", spec.get("text", "")) or "")
        helpers = _get_desktop_helpers()
        storage_translation = helpers.plain_text_to_storage_text(
            helpers.storage_text_to_editor_text(raw_translation)
        )

        region: Dict[str, Any] = {
            "lines": [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]],
            "center": [cx, cy],
            "minX": x1,
            "minY": y1,
            "texts": [source_text],
            "text": source_text,
            "translation": storage_translation,
            "translation_raw": storage_translation,
            "angle": angle,
            "font_size": font_size,
            "fg_colors": fg_rgb,
            "font_color": _rgb_to_hex(fg_rgb),
            "bg_colors": bg_rgb,
            "direction": direction,
            "alignment": alignment,
            "target_lang": str(spec.get("target_lang") or default_target_lang or "CHS"),
            "line_spacing": line_spacing,
            "letter_spacing": letter_spacing,
            "stroke_width": stroke_width,
            "font_family": _sanitize_font_family_value(
                spec.get("font_family") or "",
                field_name="add.font_family",
                project_root=get_application_dir(),
                path_allowed_fn=self._is_path_allowed if self._allowed_roots else None,
                is_caller_config=bool(self._allowed_roots),
                strict_name_only=True,
            ),
            "is_block_box": True,
            "prob": 1.0,
        }
        if include_white_frame:
            hw, hh = w / 2.0, h / 2.0
            region["white_frame_rect_local"] = [-hw, -hh, hw, hh]
            region["render_box_rect_local"] = [-hw, -hh, hw, hh]
            region["has_custom_white_frame"] = True
        return region

    def _apply_region_patch(
        self,
        region: Dict[str, Any],
        op: Dict[str, Any],
        *,
        is_detect_only: bool,
    ) -> List[str]:
        unknown_keys = sorted(set(op.keys()) - _ALLOWED_UPDATE_KEYS)
        if unknown_keys:
            raise ValueError(f"Unknown field(s) in update operation: {unknown_keys}")

        helpers = _get_desktop_helpers()
        changed_fields: list[str] = []

        clear_rich_flag = _parse_bool_arg(
            op.get("clear_rich_text"), field_name="clear_rich_text", default=False
        )
        if clear_rich_flag and "translation_rich" in region:
            region.pop("translation_rich", None)
            changed_fields.append("translation_rich")

        src_val = op.get("source_text")
        if src_val is None and op.get("text") is not None:
            src_val = op.get("text")
        if src_val is not None:
            new_src = str(src_val)
            if region.get("text") != new_src:
                region["text"] = new_src
                region["texts"] = [new_src]
                changed_fields.append("source_text")

        if op.get("translation") is not None:
            before_trans = region.get("translation")
            before_rich = copy.deepcopy(region.get("translation_rich"))
            self._apply_translation_update(
                region,
                str(op["translation"]),
                clear_rich_text=clear_rich_flag,
            )
            if region.get("translation") != before_trans or region.get("translation_rich") != before_rich:
                changed_fields.append("translation")

        if op.get("replace_text") is not None:
            rt = op["replace_text"]
            if not isinstance(rt, dict) or "pattern" not in rt or "replace" not in rt:
                raise ValueError("replace_text must be an object with 'pattern' and 'replace'")
            pattern_str = str(rt.get("pattern") or "")
            if not pattern_str:
                raise ValueError("replace_text.pattern must be non-empty")
            is_regex = _parse_bool_arg(rt.get("regex"), field_name="replace_text.regex", default=False)
            if is_regex:
                try:
                    re.compile(pattern_str)
                except re.error as exc:
                    raise ValueError(f"Invalid replace_text regex {pattern_str!r}: {exc}") from exc
            raw_replace = str(rt.get("replace") or "")
            # Normalize explicit line-break markers to '\n' so paragraph breaks render properly
            # instead of emitting literal '[BR]' or stray '\r' into translation_rich / translation.
            normalized_replace = re.sub(
                r"\r\n|\r|\[BR\]|【BR】|<br\s*/?>",
                "\n",
                raw_replace,
                flags=re.IGNORECASE,
            )
            before_trans = region.get("translation")
            before_rich = copy.deepcopy(region.get("translation_rich"))
            helpers.batch_edit_engine._apply_replace_text(
                region,
                {
                    "pattern": pattern_str,
                    "replace": normalized_replace,
                    "regex": is_regex,
                },
            )
            if region.get("translation") != before_trans or region.get("translation_rich") != before_rich:
                changed_fields.append("replace_text")

        if op.get("font_size") is not None:
            new_fs = _parse_font_size(op["font_size"], field_name="font_size")
            if region.get("font_size") != new_fs:
                region["font_size"] = new_fs
                changed_fields.append("font_size")

        fg_in = op.get("fg_color", op.get("font_color", op.get("fg_colors")))
        if fg_in is not None:
            fg_rgb = _parse_color_rgb(fg_in, field_name="fg_color")
            fg_hex = _rgb_to_hex(fg_rgb)
            if region.get("fg_colors") != fg_rgb or region.get("font_color") != fg_hex or "fg_color" in region:
                region["fg_colors"] = fg_rgb
                region["font_color"] = fg_hex
                region.pop("fg_color", None)
                changed_fields.append("fg_color")

        bg_in = op.get("bg_color", op.get("bg_colors"))
        if bg_in is not None:
            bg_rgb = _parse_color_rgb(bg_in, field_name="bg_color")
            if region.get("bg_colors") != bg_rgb or "bg_color" in region or "text_stroke_color" in region:
                region["bg_colors"] = bg_rgb
                region.pop("bg_color", None)
                region.pop("text_stroke_color", None)
                changed_fields.append("bg_color")

        if op.get("stroke_width") is not None:
            new_sw = _parse_finite_float(op["stroke_width"], field_name="stroke_width", min_value=0.0)
            if region.get("stroke_width") != new_sw:
                region["stroke_width"] = new_sw
                changed_fields.append("stroke_width")

        if op.get("direction") is not None:
            new_dir = _normalize_direction(op["direction"])
            had_detected_dir = "detected_direction" in region
            if str(region.get("direction", "")).lower() != new_dir or had_detected_dir:
                region["direction"] = new_dir
                region.pop("detected_direction", None)
                changed_fields.append("direction")

        if op.get("alignment") is not None:
            new_align = _normalize_alignment(op["alignment"])
            if str(region.get("alignment", "")).lower() != new_align:
                region["alignment"] = new_align
                changed_fields.append("alignment")

        if op.get("font_family") is not None:
            new_ff = _sanitize_font_family_value(
                op["font_family"],
                field_name="font_family",
                project_root=get_application_dir(),
                path_allowed_fn=self._is_path_allowed if self._allowed_roots else None,
                is_caller_config=bool(self._allowed_roots),
                strict_name_only=True,
            )
            if region.get("font_family") != new_ff:
                region["font_family"] = new_ff
                changed_fields.append("font_family")

        if op.get("angle") is not None:
            new_ang = _parse_finite_float(op["angle"], field_name="angle")
            if region.get("angle") != new_ang:
                region["angle"] = new_ang
                changed_fields.append("angle")

        if op.get("line_spacing") is not None:
            new_ls = _parse_finite_float(
                op["line_spacing"], field_name="line_spacing", strictly_positive=True
            )
            if region.get("line_spacing") != new_ls:
                region["line_spacing"] = new_ls
                changed_fields.append("line_spacing")

        if op.get("letter_spacing") is not None:
            new_lt = _parse_finite_float(
                op["letter_spacing"], field_name="letter_spacing", strictly_positive=True
            )
            if region.get("letter_spacing") != new_lt:
                region["letter_spacing"] = new_lt
                changed_fields.append("letter_spacing")

        if op.get("target_lang") is not None:
            new_lang = str(op["target_lang"]).strip()
            if not new_lang:
                raise ValueError("target_lang must be non-empty")
            if region.get("target_lang") != new_lang:
                region["target_lang"] = new_lang
                changed_fields.append("target_lang")

        if op.get("bbox") is not None:
            x1, y1, x2, y2 = _parse_bbox(op["bbox"], field_name="bbox")
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0
            hw = (x2 - x1) / 2.0
            hh = (y2 - y1) / 2.0
            region["lines"] = [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]]
            region["center"] = [cx, cy]
            region["minX"] = x1
            region["minY"] = y1
            for stale_key in (
                "white_frame_quad_local",
                "render_box_quad_local",
                "perspective_quad",
                "sub_lines",
                "detected_direction",
            ):
                region.pop(stale_key, None)
            if is_detect_only:
                region.pop("estimated_line_count", None)
            if op.get("angle") is None:
                region["angle"] = 0.0
            if is_detect_only and not str(region.get("translation") or "").strip():
                for frame_key in ("white_frame_rect_local", "render_box_rect_local", "has_custom_white_frame"):
                    region.pop(frame_key, None)
            else:
                region["white_frame_rect_local"] = [-hw, -hh, hw, hh]
                region["render_box_rect_local"] = [-hw, -hh, hw, hh]
                region["has_custom_white_frame"] = True
            changed_fields.append("bbox")
        elif (
            any(
                f in {
                    "alignment",
                    "font_family",
                    "font_size",
                    "direction",
                    "line_spacing",
                    "letter_spacing",
                }
                for f in changed_fields
            )
            and not region.get("has_custom_white_frame")
            and region.get("perspective_quad") is None
        ):
            region.pop("render_box_rect_local", None)
            region.pop("render_box_quad_local", None)

        return changed_fields

    def edit_regions(
        self,
        image_path: str,
        operations: Sequence[Dict[str, Any]],
        output_dir: Optional[str] = None,
        backup: bool = True,
    ) -> Dict[str, Any]:
        with self._json_io_lock:
            return self._edit_regions_unlocked(
                image_path=image_path,
                operations=operations,
                output_dir=output_dir,
                backup=backup,
            )

    def _edit_regions_unlocked(
        self,
        image_path: str,
        operations: Sequence[Dict[str, Any]],
        output_dir: Optional[str] = None,
        backup: bool = True,
    ) -> Dict[str, Any]:
        backup_flag = _parse_bool_arg(backup, field_name="backup", default=True)
        source_path, _ = self._resolve_source_image(image_path, output_dir=output_dir)
        if not isinstance(operations, list):
            raise ValueError("operations must be a list of operation objects")

        json_path, full_doc, image_key, page_data, indent = self._read_page_json_safe(source_path)

        if not operations:
            region_count = len(page_data.get("regions") or []) if page_data else 0
            return {
                "source_path": source_path,
                "json_path": json_path,
                "changed": False,
                "region_count_before": region_count,
                "region_count_after": region_count,
                "updated": [],
                "deleted": [],
                "added": [],
                "backup_path": None,
            }

        # Normalize actions first and check whether JSON creation is needed
        normalized_ops: list[Tuple[str, Dict[str, Any]]] = []
        for idx, raw_op in enumerate(operations):
            if not isinstance(raw_op, dict):
                raise ValueError(f"operations[{idx}] must be an object")
            action = raw_op.get("action")
            if action is None:
                delete_shorthand = _parse_bool_arg(
                    raw_op.get("delete"), field_name=f"operations[{idx}].delete", default=False
                )
                if delete_shorthand:
                    action = "delete"
                elif isinstance(raw_op.get("add"), dict):
                    action = "add"
                elif "region_id" in raw_op:
                    action = "update"
                elif "bbox" in raw_op:
                    action = "add"
                else:
                    raise ValueError(
                        f"operations[{idx}] must specify 'action' ('update'/'delete'/'add') or 'region_id'/'add'"
                    )
            action = str(action).strip().lower()
            if action not in ("update", "delete", "add"):
                raise ValueError(f"operations[{idx}] has unsupported action: {action!r}")
            if action == "delete":
                unknown_del = sorted(set(raw_op.keys()) - _ALLOWED_DELETE_KEYS)
                if unknown_del:
                    raise ValueError(f"Unknown field(s) in delete operation[{idx}]: {unknown_del}")
            normalized_ops.append((action, raw_op))

        creating_new_json = False
        if page_data is None:
            if not all(action == "add" for action, _ in normalized_ops):
                raise FileNotFoundError(
                    f"Translation JSON not found for {source_path}; only 'add' operations can initialize a new JSON."
                )
            with open_pil_image(source_path, eager=False) as pil_img:
                img_w, img_h = pil_img.size
            # Never create directories before validation succeeds (_atomic_write_json creates them).
            json_path = self._assert_path_allowed(
                get_json_path(source_path, create_dir=False),
                label="json_path",
            )
            image_key = os.path.abspath(source_path)
            full_doc = {
                image_key: {
                    "regions": [],
                    "original_width": img_w,
                    "original_height": img_h,
                    "detect_only": True,
                }
            }
            page_data = full_doc[image_key]
            indent = 4
            creating_new_json = True

        # Work on a deep copy so any validation failure leaves disk & memory untouched.
        working_doc = copy.deepcopy(full_doc)
        assert image_key is not None
        if isinstance(working_doc.get(image_key), list):
            # Upgrade legacy list-only JSON entry in-place cleanly when edited
            working_doc[image_key] = {"regions": working_doc[image_key]}
        working_page = working_doc[image_key]
        regions = working_page.setdefault("regions", [])
        if not isinstance(regions, list):
            raise ValueError(f"Invalid 'regions' field in {json_path}")

        region_count_before = len(regions)
        is_detect_only = _is_detect_only_page(working_page)

        # Upfront index & conflict validation
        delete_ids: set[int] = set()
        update_ids: set[int] = set()
        for op_idx, (action, op) in enumerate(normalized_ops):
            if action in ("update", "delete"):
                rid = op.get("region_id")
                if isinstance(rid, bool) or not isinstance(rid, int):
                    raise ValueError(f"operations[{op_idx}].region_id must be an integer")
                if not (0 <= rid < region_count_before):
                    raise ValueError(
                        f"operations[{op_idx}].region_id={rid} out of range (0..{region_count_before - 1})"
                    )
                if action == "delete":
                    if rid in delete_ids:
                        raise ValueError(f"Duplicate delete for region_id={rid}")
                    delete_ids.add(rid)
                else:
                    update_ids.add(rid)

        conflict_ids = sorted(delete_ids & update_ids)
        if conflict_ids:
            raise ValueError(
                f"Cannot both update and delete the same region_id(s) in one batch: {conflict_ids}"
            )

        # Infer default target_lang from existing regions or app config
        default_target_lang = "CHS"
        for existing in regions:
            if isinstance(existing, dict) and existing.get("target_lang"):
                default_target_lang = str(existing["target_lang"])
                break
        else:
            try:
                raw_cfg = self._load_raw_config_dict()
            except (OSError, ValueError):
                raw_cfg = {}
            t_cfg = raw_cfg.get("translator") if isinstance(raw_cfg.get("translator"), dict) else {}
            if t_cfg.get("target_lang"):
                default_target_lang = str(t_cfg["target_lang"])

        updated_summary: list[Dict[str, Any]] = []
        added_regions: list[Dict[str, Any]] = []

        # 1. Apply updates onto pre-edit indices
        for action, op in normalized_ops:
            if action != "update":
                continue
            rid = int(op["region_id"])
            region = regions[rid]
            if not isinstance(region, dict):
                raise ValueError(f"Region #{rid} is not a dictionary object")
            changed_fields = self._apply_region_patch(
                region, op, is_detect_only=is_detect_only
            )
            if changed_fields:
                updated_summary.append({"region_id": rid, "fields": changed_fields})

        # 2. Validate & prepare additions
        for action, op in normalized_ops:
            if action != "add":
                continue
            if isinstance(op.get("add"), dict):
                outer_unknown = sorted(set(op.keys()) - {"action", "add"})
                if outer_unknown:
                    raise ValueError(f"Unknown field(s) alongside 'add': {outer_unknown}")
                payload = op["add"]
            else:
                payload = op
            include_frame = (not is_detect_only) or bool(str(payload.get("translation") or "").strip())
            new_region = self._build_new_region(
                payload,
                default_target_lang=default_target_lang,
                include_white_frame=include_frame,
            )
            added_regions.append(new_region)

        # 3. Apply deletions in descending index order so indices never shift
        deleted_sorted = sorted(delete_ids, reverse=True)
        for rid in deleted_sorted:
            regions.pop(rid)

        # 4. Append new regions and record their resulting region_ids
        added_summary: list[Dict[str, Any]] = []
        for new_region in added_regions:
            new_id = len(regions)
            regions.append(new_region)
            _, world_bbox, src_bbox = _region_world_polygon_and_bboxes(new_region)
            added_summary.append(
                {
                    "region_id": new_id,
                    "bbox": world_bbox or src_bbox or _source_bbox_from_lines(new_region["lines"]),
                }
            )

        # Clear detect_only flag (removing the key, aligned with ExportService / backend) when translations are introduced.
        if working_page.get("detect_only"):
            has_any_translation = any(
                isinstance(r, dict) and str(r.get("translation") or "").strip()
                for r in regions
            )
            if has_any_translation:
                working_page.pop("detect_only", None)

        # Clear skip_translation_pending once the agent writes any translation (or removes all regions).
        cleared_skip_pending = False
        if working_page.get("skip_translation_pending"):
            explicit_translation_edit = any(
                (
                    act == "update"
                    and (op.get("translation") is not None or op.get("replace_text") is not None)
                )
                or (
                    act == "add"
                    and bool(
                        str(
                            (op["add"] if isinstance(op.get("add"), dict) else op).get("translation")
                            or ""
                        ).strip()
                    )
                )
                for act, op in normalized_ops
            )
            if explicit_translation_edit or not regions:
                working_page.pop("skip_translation_pending", None)
                cleared_skip_pending = True

        changed = bool(
            updated_summary or delete_ids or added_summary or creating_new_json or cleared_skip_pending
        )
        backup_path = None
        if changed:
            assert json_path is not None
            self._assert_path_allowed(json_path, label="json_path")
            if backup_flag:
                self._assert_path_allowed(json_path + ".bak", label="backup_path")
            backup_path = _atomic_write_json(
                json_path, working_doc, indent=indent, backup=backup_flag
            )

        return {
            "source_path": source_path,
            "json_path": json_path,
            "changed": changed,
            "region_count_before": region_count_before,
            "region_count_after": len(regions),
            "updated": updated_summary,
            "deleted": sorted(delete_ids),
            "added": added_summary,
            "backup_path": backup_path,
        }

    # ─── Tool 5: rerender_page ───

    async def rerender_page_async(
        self,
        image_path: Optional[str] = None,
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        auto_scale_font: bool = False,
        apply_text_replacements: bool = False,
        draw_overlay: bool = False,
        include_image_data: bool = False,
        image_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        has_single = isinstance(image_path, str) and bool(image_path.strip())
        if image_path is not None and not isinstance(image_path, str):
            raise ValueError("image_path must be a non-empty path string")
        has_batch = image_paths is not None
        if has_single and has_batch:
            raise ValueError(
                "Provide either 'image_path' (single page) or 'image_paths' (batch), not both."
            )
        if not has_single and not has_batch:
            raise ValueError(
                "Provide either 'image_path' (single page) or 'image_paths' (batch)."
            )

        if has_batch:
            return await self._rerender_pages_batch_async(
                image_paths=image_paths,
                output_dir=output_dir,
                output_path=output_path,
                config_path=config_path,
                auto_scale_font=auto_scale_font,
                apply_text_replacements=apply_text_replacements,
                draw_overlay=draw_overlay,
                include_image_data=include_image_data,
            )

        assert image_path is not None
        _raise_if_cancelled("rerender_page cancelled")
        async with self._acquire_render_lock():
            _raise_if_cancelled("rerender_page cancelled")
            return await self._rerender_page_locked(
                image_path=image_path,
                output_dir=output_dir,
                output_path=output_path,
                config_path=config_path,
                auto_scale_font=auto_scale_font,
                apply_text_replacements=apply_text_replacements,
                draw_overlay=draw_overlay,
                include_image_data=include_image_data,
            )

    async def _rerender_pages_batch_async(
        self,
        image_paths: Sequence[str],
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        auto_scale_font: bool = False,
        apply_text_replacements: bool = False,
        draw_overlay: bool = False,
        include_image_data: bool = False,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        auto_scale_flag = _parse_bool_arg(auto_scale_font, field_name="auto_scale_font", default=False)
        apply_repl_flag = _parse_bool_arg(
            apply_text_replacements, field_name="apply_text_replacements", default=False
        )
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=False)
        include_img_flag = _parse_bool_arg(
            include_image_data, field_name="include_image_data", default=False
        )

        if output_path is not None and str(output_path).strip():
            raise ValueError(
                "Cannot combine 'output_path' with batch 'image_paths'; use 'output_dir' instead."
            )
        if include_img_flag:
            raise ValueError(
                "Cannot combine 'include_image_data=true' with batch 'image_paths'; "
                "inspect individual issue pages with inspect_page instead."
            )
        if output_dir:
            self._assert_path_allowed(output_dir, label="output_dir")
        raw_config = self._load_raw_config_dict(config_path)

        source_paths = self._resolve_batch_image_paths(image_paths, output_dir=output_dir)
        basenames = [os.path.basename(p) for p in source_paths]
        use_basename_labels = len(set(basenames)) == len(basenames)

        source_dir_keys = {_real_path_key(os.path.dirname(p)) for p in source_paths}
        per_page_output_dirs: Dict[str, Optional[str]] = {src: output_dir for src in source_paths}
        if len(source_dir_keys) > 1:
            if output_dir:
                batch_save_info = self._build_batch_save_info(
                    source_paths, raw_config, output_dir=output_dir, overwrite=True
                )
                for src in source_paths:
                    pred_out = _predict_batch_output_path(src, batch_save_info)
                    per_page_output_dirs[src] = os.path.dirname(pred_out)
            else:
                batch_save_info = self._build_batch_save_info(
                    source_paths, raw_config, output_dir=None, overwrite=True
                )
                if not batch_save_info.get("save_to_source_dir", False):
                    for src in source_paths:
                        _, _, _, pre_page_data, _ = self._read_page_json_safe(src)
                        has_last_dir = bool(
                            isinstance(pre_page_data, dict)
                            and isinstance(pre_page_data.get("last_export_dir"), str)
                            and pre_page_data["last_export_dir"].strip()
                        )
                        if not has_last_dir:
                            pred_out = _predict_batch_output_path(src, batch_save_info)
                            per_page_output_dirs[src] = os.path.dirname(pred_out)

        # Fail fast if two distinct source images would overwrite the exact same output file
        # (e.g. 01.png and 01.jpg with forced cli.format="png").
        seen_output_sources: Dict[str, str] = {}
        for src in source_paths:
            _, _, _, pre_page_data, _ = self._read_page_json_safe(src)
            pred_out = self._resolve_rerender_output_path(
                src,
                page_data=pre_page_data,
                raw_config=raw_config,
                output_dir=per_page_output_dirs[src],
                output_path=None,
                rendered_hint=None,
            )
            out_key = _real_path_key(pred_out)
            if out_key in seen_output_sources:
                raise ValueError(
                    f"Output path collision in batch rerender_page: {seen_output_sources[out_key]!r} "
                    f"and {src!r} both map to {pred_out!r}; separate inputs or adjust output format/dir."
                )
            seen_output_sources[out_key] = src

        total = len(source_paths)
        succeeded = 0
        failed = 0
        clean_pages: list[str] = []
        issue_pages: list[Dict[str, Any]] = []
        output_dirs: list[str] = []
        seen_out_dir_keys: set[str] = set()
        seen_missing_fonts: set[Tuple[str, str]] = set()
        aggregated_missing_fonts: list[Dict[str, str]] = []
        overlays_map: Dict[str, str] = {}

        _raise_if_cancelled("rerender_page cancelled")
        async with self._acquire_render_lock():
            _raise_if_cancelled("rerender_page cancelled")
            _emit_progress(0, total, f"rerender_page: starting {total} page(s)")
            for idx, src in enumerate(source_paths, start=1):
                _raise_if_cancelled(f"rerender_page cancelled before page {idx}/{total}")
                page_label = os.path.basename(src) if use_basename_labels else src
                try:
                    page_res = await self._rerender_page_locked(
                        image_path=src,
                        output_dir=per_page_output_dirs[src],
                        output_path=None,
                        config_path=config_path,
                        auto_scale_font=auto_scale_flag,
                        apply_text_replacements=apply_repl_flag,
                        draw_overlay=draw_overlay_flag,
                        include_image_data=False,
                    )
                except (asyncio.CancelledError, PermissionError):
                    raise
                except Exception as exc:
                    failed += 1
                    issue_pages.append(
                        {
                            "name": os.path.basename(src),
                            "source_path": src,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    _emit_progress(
                        idx,
                        total,
                        f"rerender_page: {idx}/{total} ({os.path.basename(src)}: failed)",
                    )
                    continue

                succeeded += 1
                out_p = page_res.get("output_path")
                if isinstance(out_p, str) and out_p:
                    out_d = os.path.dirname(os.path.abspath(out_p))
                    out_d_key = _real_path_key(out_d)
                    if out_d_key not in seen_out_dir_keys:
                        seen_out_dir_keys.add(out_d_key)
                        output_dirs.append(out_d)
                if draw_overlay_flag and isinstance(page_res.get("overlay_path"), str):
                    overlays_map[page_label] = page_res["overlay_path"]

                for mf in page_res.get("missing_fonts") or []:
                    if isinstance(mf, dict):
                        pair = (str(mf.get("requested") or ""), str(mf.get("fallback") or ""))
                        if pair not in seen_missing_fonts:
                            seen_missing_fonts.add(pair)
                            aggregated_missing_fonts.append(
                                {"requested": pair[0], "fallback": pair[1]}
                            )

                issue_entry: Dict[str, Any] = {}
                for diag_key in (
                    "missing_fonts",
                    "missing_glyphs",
                    "overlapping_regions",
                    "low_contrast_regions",
                    "rewrapped_regions",
                    "warnings",
                ):
                    val = page_res.get(diag_key)
                    if val:
                        issue_entry[diag_key] = val

                if issue_entry:
                    entry: Dict[str, Any] = {
                        "name": os.path.basename(src),
                        "source_path": src,
                        "output_path": out_p,
                    }
                    if draw_overlay_flag and isinstance(page_res.get("overlay_path"), str):
                        entry["overlay_path"] = page_res["overlay_path"]
                    entry.update(issue_entry)
                    issue_pages.append(entry)
                else:
                    clean_pages.append(page_label)

                _emit_progress(
                    idx,
                    total,
                    f"rerender_page: {idx}/{total} ({os.path.basename(src)})",
                )

        result: Dict[str, Any] = {
            "batch": True,
            "total": total,
            "succeeded": succeeded,
            "failed": failed,
            "clean_count": len(clean_pages),
            "issue_count": len(issue_pages),
            "output_dir": output_dirs[0] if len(output_dirs) == 1 else None,
            "output_dirs": output_dirs,
            "clean_pages": clean_pages,
            "issue_pages": issue_pages,
            "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
        }
        if aggregated_missing_fonts:
            result["missing_fonts"] = aggregated_missing_fonts
        if draw_overlay_flag and overlays_map:
            result["overlays"] = overlays_map
        return result

    async def _rerender_page_locked(
        self,
        image_path: str,
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        auto_scale_font: bool = False,
        apply_text_replacements: bool = False,
        draw_overlay: bool = False,
        include_image_data: bool = False,
    ) -> Dict[str, Any]:
        auto_scale_flag = _parse_bool_arg(auto_scale_font, field_name="auto_scale_font", default=False)
        apply_repl_flag = _parse_bool_arg(
            apply_text_replacements, field_name="apply_text_replacements", default=False
        )
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=False)
        include_img_flag = _parse_bool_arg(
            include_image_data, field_name="include_image_data", default=False
        )

        started = time.perf_counter()
        source_path, rendered_hint = self._resolve_source_image(
            image_path, output_dir=output_dir
        )
        with self._json_io_lock:
            json_path, _, _, page_data, _ = self._read_page_json_safe(source_path)
        if page_data is None:
            raise FileNotFoundError(
                f"Translation JSON not found for {source_path}; run detection/translation or edit_regions first."
            )

        raw_config = self._load_raw_config_dict(config_path)
        skip_font_scaling = not auto_scale_flag
        skip_text_replacements = not apply_repl_flag
        path_guard = self._is_path_allowed if self._allowed_roots else None
        cfg = _build_render_config(
            raw_config,
            skip_font_scaling=skip_font_scaling,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )

        resolved_output = self._resolve_rerender_output_path(
            source_path,
            page_data=page_data,
            raw_config=raw_config,
            output_dir=output_dir,
            output_path=output_path,
            rendered_hint=rendered_hint,
        )

        valid_work_image = _resolve_valid_work_image_path(source_path, page_data)
        if valid_work_image and not self._is_path_allowed(valid_work_image):
            valid_work_image = None
        display_source_path = valid_work_image or source_path
        inpainted_path = find_inpainted_path(source_path)
        if inpainted_path and not self._is_path_allowed(inpainted_path):
            inpainted_path = None

        source_pil = open_pil_image(display_source_path, eager=True)
        rendered_pil: Optional[Image.Image] = None
        temp_out: Optional[str] = None
        try:
            source_rgb, source_alpha = load_image(source_pil)
            img_h, img_w = source_rgb.shape[:2]

            used_inpainted_base = False
            warning_msg: Optional[str] = None
            if inpainted_path:
                with open_pil_image(inpainted_path, eager=True) as inp_pil:
                    inpainted_rgb, _ = load_image(inp_pil)
                if inpainted_rgb.shape[:2] != (img_h, img_w):
                    inp_h, inp_w = inpainted_rgb.shape[:2]
                    # On upscaled projects where editor_base is missing, regions/inpainted live in upscaled space:
                    # upscale source_rgb/source_alpha to match inpainted instead of shrinking inpainted.
                    if valid_work_image is None and page_data.get("upscale_ratio") and inp_h > img_h and inp_w > img_w:
                        logger.info(
                            "Adopting upscaled inpainted canvas %s for %s (editor_base missing)",
                            (inp_h, inp_w),
                            source_path,
                        )
                        source_rgb = cv2.resize(
                            source_rgb, (inp_w, inp_h), interpolation=cv2.INTER_LINEAR
                        )
                        if source_alpha is not None:
                            source_alpha = cv2.resize(
                                source_alpha, (inp_w, inp_h), interpolation=cv2.INTER_LINEAR
                            )
                        img_h, img_w = inp_h, inp_w
                    else:
                        logger.warning(
                            "Resizing inpainted base %s from %s to %s",
                            inpainted_path,
                            (inp_h, inp_w),
                            (img_h, img_w),
                        )
                        inpainted_rgb = cv2.resize(
                            inpainted_rgb, (img_w, img_h), interpolation=cv2.INTER_LINEAR
                        )
                render_base_rgb = np.array(inpainted_rgb, dtype=np.uint8, copy=True)
                used_inpainted_base = True
            else:
                render_base_rgb = np.array(source_rgb, dtype=np.uint8, copy=True)

            # Composite paint/stamp/paste overlays onto render base (never modifies saved inpainted file)
            render_base_rgb, overlay_alpha = _compose_overlays_onto_base(
                render_base_rgb,
                page_data,
                source_path,
                source_alpha=source_alpha,
                path_allowed_fn=self._is_path_allowed if self._allowed_roots else None,
            )

            mask_arr = _decode_mask_raw(page_data.get("mask_raw"))
            if mask_arr is not None and mask_arr.shape[:2] != (img_h, img_w):
                mask_arr = cv2.resize(
                    mask_arr, (img_w, img_h), interpolation=cv2.INTER_NEAREST
                )

            bubble_mask_arr = None
            if not skip_font_scaling and page_data.get("detect_bubble_mask") is not None:
                bubble_mask_arr = _decode_mask_raw(page_data.get("detect_bubble_mask"))
                if bubble_mask_arr is not None and bubble_mask_arr.shape[:2] != (img_h, img_w):
                    bubble_mask_arr = cv2.resize(
                        bubble_mask_arr, (img_w, img_h), interpolation=cv2.INTER_NEAREST
                    )

            raw_regions = page_data.get("regions") or []
            text_blocks, skipped_regions = _regions_to_text_blocks(
                raw_regions,
                cfg,
                skip_font_scaling=skip_font_scaling,
                bubble_mask=bubble_mask_arr,
            )

            render_alpha: Optional[np.ndarray] = None
            if source_alpha is not None:
                render_alpha = (
                    overlay_alpha.copy()
                    if overlay_alpha is not None
                    else np.zeros((img_h, img_w), dtype=np.uint8)
                )

            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

            helpers = _get_desktop_helpers()
            pre_render_storage_trans: Dict[int, str] = {}
            for block in text_blocks:
                reg_idx = getattr(block, "_agent_region_idx", None)
                if reg_idx is not None and 0 <= reg_idx < len(raw_regions):
                    pre_render_storage_trans[reg_idx] = helpers.plain_text_to_storage_text(
                        helpers.storage_text_to_editor_text(
                            str(getattr(block, "translation", "") or "")
                        )
                    )

            missing_fonts: list[Tuple[str, str]] = []
            missing_glyphs: list[Dict[str, Any]] = []
            overlapping_regions: list[Dict[str, Any]] = []
            low_contrast_regions: list[Dict[str, Any]] = []
            rewrapped_regions: list[int] = []
            if text_blocks and cfg.render.renderer != Renderer.none:
                from manga_translator.rendering import dispatch as dispatch_rendering

                with _capture_missing_font_fallbacks() as captured_missing_fonts:
                    rendered_rgb = await dispatch_rendering(
                        render_base_rgb,
                        text_blocks,
                        cfg,
                        original_img=source_rgb,
                        return_debug_img=False,
                        skip_font_scaling=skip_font_scaling,
                        skip_text_replacements=skip_text_replacements,
                        render_alpha=render_alpha,
                        bubble_mask=bubble_mask_arr,
                    )
                missing_fonts = list(captured_missing_fonts)
                missing_glyphs = _check_rendered_missing_glyphs(
                    text_blocks, cfg.render.font_family or ""
                )
                overlapping_regions = _check_rendered_region_overlaps(text_blocks)
                low_contrast_regions = _check_rendered_low_contrast(
                    text_blocks, render_base_rgb
                )
                if not skip_font_scaling:
                    for block in text_blocks:
                        reg_idx = getattr(block, "_agent_region_idx", None)
                        if reg_idx is None or reg_idx not in pre_render_storage_trans:
                            continue
                        block_trans = getattr(block, "translation", None)
                        if not isinstance(block_trans, str):
                            continue
                        pre_t = pre_render_storage_trans[reg_idx]
                        post_t = helpers.plain_text_to_storage_text(
                            helpers.storage_text_to_editor_text(block_trans)
                        )
                        if post_t != pre_t and (
                            post_t.count("[BR]") != pre_t.count("[BR]")
                            or (
                                "[BR]" in post_t
                                and post_t.replace("[BR]", "") == pre_t.replace("[BR]", "")
                            )
                        ):
                            rewrapped_regions.append(reg_idx)
            else:
                rendered_rgb = render_base_rgb
            if not used_inpainted_base and text_blocks:
                warning_msg = (
                    "No inpainted base image found; rendered directly on the source image."
                )

            effective_render_alpha = (
                render_alpha
                if (render_alpha is not None and np.any(render_alpha))
                else None
            )
            rendered_pil = dump_image(
                source_pil,
                rendered_rgb,
                source_alpha,
                mask=mask_arr,
                render_alpha=effective_render_alpha,
            )

            out_dir = os.path.dirname(os.path.abspath(resolved_output))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            save_quality_val = getattr(cfg.cli, "save_quality", None)
            save_quality = int(save_quality_val) if save_quality_val is not None else 95
            image_format = resolve_pil_image_format(resolved_output)
            fd, temp_out = tempfile.mkstemp(
                dir=out_dir or ".",
                prefix=f".{os.path.basename(resolved_output)}.",
                suffix=".tmp",
            )
            os.close(fd)
            save_pil_image(
                rendered_pil,
                temp_out,
                source_image=source_pil,
                quality=save_quality,
                format=image_format,
            )
            _atomic_replace_file(temp_out, resolved_output)
            temp_out = None

            # Keep translation_map.json and _translations.json in sync with the desktop app.
            # When auto_scale_font or apply_text_replacements ran, persist finalized font sizes,
            # bubble render boxes, text replacements, and rich-text rules losslessly back to JSON
            # so desktop editor and subsequent partial rerenders stay pixel-consistent.
            self._update_translation_map_entry(resolved_output, source_path)
            synced_to_json = False
            should_sync_layout = (
                (not skip_font_scaling or not skip_text_replacements)
                and bool(text_blocks)
                and cfg.render.renderer != Renderer.none
            )
            if should_sync_layout and json_path and self._is_path_allowed(json_path) and os.path.isfile(json_path):
                synced_to_json = self._sync_rendered_blocks_to_json(
                    json_path,
                    source_path,
                    text_blocks,
                    expected_region_count=len(raw_regions),
                    sync_layout=not skip_font_scaling,
                    sync_replacements=not skip_text_replacements,
                    out_dir=out_dir or None,
                )
                if synced_to_json:
                    with self._json_io_lock:
                        _, _, _, refreshed_page, _ = self._read_page_json_safe(source_path)
                    if isinstance(refreshed_page, dict) and isinstance(refreshed_page.get("regions"), list):
                        raw_regions = refreshed_page["regions"]
            elif out_dir or page_data.get("skip_translation_pending"):
                self._update_last_export_dir_metadata(
                    json_path,
                    source_path,
                    out_dir or None,
                    clear_skip_translation_pending=True,
                )

            overlay_path: Optional[str] = None
            if draw_overlay_flag:
                stem = os.path.splitext(os.path.basename(source_path))[0]
                preview_dir = os.path.join(get_work_dir(source_path), MCP_PREVIEWS_SUBDIR)
                overlay_target = os.path.join(preview_dir, f"{stem}_rendered_overlay.jpg")
                self._assert_path_allowed(overlay_target, label="overlay_path")
                indexed = [
                    (idx, item)
                    for idx, item in enumerate(raw_regions)
                    if isinstance(item, dict)
                ]
                overlay_meta = _draw_numbered_overlay(
                    resolved_output,
                    indexed,
                    overlay_target,
                    coord_size=(img_w, img_h),
                )
                overlay_path = overlay_meta["overlay_path"]

            elapsed_ms = int(round((time.perf_counter() - started) * 1000))
            result: Dict[str, Any] = {
                "source_path": source_path,
                "json_path": json_path,
                "output_path": resolved_output,
                "used_inpainted_base": used_inpainted_base,
                "rendered_regions": len(text_blocks),
                "skipped_regions": skipped_regions,
                "synced_to_json": synced_to_json,
                "image_size": [img_w, img_h],
                "elapsed_ms": elapsed_ms,
            }
            warnings_list: list[str] = []
            if warning_msg:
                warnings_list.append(warning_msg)
            if missing_fonts:
                fonts_dir = os.path.abspath(os.path.join(get_application_dir(), "fonts"))
                result["missing_fonts"] = [
                    {"requested": req, "fallback": fb} for req, fb in missing_fonts
                ]
                for req, fb in missing_fonts:
                    warnings_list.append(
                        f"Font '{req}' was not found in {fonts_dir} (or system fonts) and fell back to '{fb}'."
                    )
            if missing_glyphs:
                result["missing_glyphs"] = missing_glyphs
                for item in missing_glyphs:
                    warnings_list.append(
                        f"Region #{item['region_id']} has unrenderable glyph(s) {''.join(item['chars'])!r} "
                        f"in font '{item['font']}' (may render as tofu/placeholder)."
                    )
            if overlapping_regions:
                result["overlapping_regions"] = overlapping_regions
                for item in overlapping_regions:
                    r_a, r_b = item["region_ids"]
                    warnings_list.append(
                        f"Rendered regions #{r_a} and #{r_b} overlap "
                        f"({int(round(item['overlap_ratio'] * 100))}% of smaller box)."
                    )
            if low_contrast_regions:
                result["low_contrast_regions"] = low_contrast_regions
                for item in low_contrast_regions:
                    warnings_list.append(
                        f"Region #{item['region_id']} has low text-to-background contrast "
                        f"(fg {item['fg_color']} lum={item['fg_luminance']} on bg lum={item['bg_luminance']}; "
                        f"possible color inversion)."
                    )
            if warnings_list:
                result["warnings"] = warnings_list
                result["warning"] = "; ".join(warnings_list)
            if rewrapped_regions:
                result["rewrapped_regions"] = rewrapped_regions
            if overlay_path:
                result["overlay_path"] = overlay_path
            if include_img_flag:
                result["_mcp_image_paths"] = [overlay_path or resolved_output]
            return result
        finally:
            if temp_out and os.path.exists(temp_out):
                try:
                    os.unlink(temp_out)
                except OSError:
                    pass
            if rendered_pil is not None and rendered_pil is not source_pil:
                try:
                    rendered_pil.close()
                except Exception:
                    pass
            try:
                source_pil.close()
            except Exception:
                pass

    def _sync_rendered_blocks_to_json(
        self,
        json_path: str,
        source_path: str,
        text_blocks: Sequence[TextBlock],
        *,
        expected_region_count: int,
        sync_layout: bool,
        sync_replacements: bool,
        out_dir: Optional[str] = None,
    ) -> bool:
        """Persist finalized font sizing, render boxes, and text/rich-text replacements back to JSON."""
        helpers = _get_desktop_helpers()
        with self._json_io_lock:
            try:
                full_doc, indent = helpers.batch_edit_engine.read_json_document(json_path)
                image_key, page_data = _select_page_entry(full_doc, source_path)
                if image_key is None or page_data is None:
                    return False
                working_doc = copy.deepcopy(full_doc)
                if isinstance(working_doc.get(image_key), list):
                    working_doc[image_key] = {"regions": working_doc[image_key]}
                working_page = working_doc[image_key]
                regions = working_page.get("regions")
                if not isinstance(regions, list) or len(regions) != expected_region_count:
                    return False

                changed = False
                for block in text_blocks:
                    reg_idx = getattr(block, "_agent_region_idx", None)
                    if reg_idx is None or not (0 <= reg_idx < len(regions)):
                        continue
                    region = regions[reg_idx]
                    if not isinstance(region, dict):
                        continue

                    if sync_layout:
                        final_fs = getattr(block, "font_size", None)
                        if isinstance(final_fs, (int, float)) and not isinstance(final_fs, bool) and int(round(final_fs)) > 0:
                            fs_int = int(round(final_fs))
                            if region.get("font_size") != fs_int:
                                region["font_size"] = fs_int
                                changed = True
                        final_ff = str(getattr(block, "font_family", "") or "").strip()
                        if final_ff and not str(region.get("font_family") or "").strip():
                            region["font_family"] = final_ff
                            changed = True
                        if (
                            not region.get("has_custom_white_frame")
                            and region.get("perspective_quad") is None
                        ):
                            render_box = _compute_render_box_rect_local_from_block(block, region)
                            if render_box is not None and region.get("render_box_rect_local") != render_box:
                                region["render_box_rect_local"] = render_box
                                changed = True

                    if sync_layout or sync_replacements:
                        block_trans = getattr(block, "translation", None)
                        if isinstance(block_trans, str):
                            storage_trans = helpers.plain_text_to_storage_text(
                                helpers.storage_text_to_editor_text(block_trans)
                            )
                            if region.get("translation") != storage_trans:
                                region["translation"] = storage_trans
                                changed = True
                        else:
                            storage_trans = str(region.get("translation") or "")

                        block_raw = getattr(block, "translation_raw", None)
                        if isinstance(block_raw, str) and block_raw:
                            storage_raw = helpers.plain_text_to_storage_text(
                                helpers.storage_text_to_editor_text(block_raw)
                            )
                            existing_raw = region.get("translation_raw")
                            existing_raw_str = (
                                helpers.plain_text_to_storage_text(
                                    helpers.storage_text_to_editor_text(existing_raw)
                                )
                                if isinstance(existing_raw, str) and existing_raw
                                else ""
                            )
                            is_layout_only_br_mutation = bool(
                                existing_raw_str
                                and sync_layout
                                and storage_raw != existing_raw_str
                                and storage_raw.replace("[BR]", "")
                                == existing_raw_str.replace("[BR]", "")
                            )
                            if not is_layout_only_br_mutation and region.get("translation_raw") != storage_raw:
                                region["translation_raw"] = storage_raw
                                changed = True

                        if sync_replacements:
                            block_rich = getattr(block, "translation_rich", None)
                            if block_rich is not None:
                                try:
                                    is_redundant = is_redundant_plain_document(block_rich, storage_trans)
                                except (TypeError, ValueError):
                                    is_redundant = True
                                if not is_redundant:
                                    copied_rich = copy.deepcopy(block_rich)
                                    if region.get("translation_rich") != copied_rich:
                                        region["translation_rich"] = copied_rich
                                        changed = True

                if sync_layout and working_page.get("skip_font_scaling") is not True:
                    working_page["skip_font_scaling"] = True
                    changed = True
                if sync_replacements and working_page.get("skip_text_replacements") is not True:
                    working_page["skip_text_replacements"] = True
                    changed = True
                if working_page.get("detect_only") and any(
                    isinstance(r, dict) and str(r.get("translation") or "").strip()
                    for r in regions
                ):
                    working_page.pop("detect_only", None)
                    changed = True
                if working_page.pop("skip_translation_pending", None) is not None:
                    changed = True
                if out_dir:
                    norm_out_dir = os.path.normpath(os.path.abspath(out_dir))
                    if _real_path_key(norm_out_dir) != _real_path_key(
                        os.path.dirname(os.path.abspath(source_path))
                    ) and working_page.get("last_export_dir") != norm_out_dir:
                        working_page["last_export_dir"] = norm_out_dir
                        changed = True

                if changed:
                    _atomic_write_json(json_path, working_doc, indent=indent, backup=False)
                return changed
            except (OSError, ValueError) as exc:
                logger.warning("Failed to sync rendered layout to JSON %s: %s", json_path, exc)
                return False

    def rerender_page(
        self,
        image_path: Optional[str] = None,
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        auto_scale_font: bool = False,
        apply_text_replacements: bool = False,
        draw_overlay: bool = False,
        include_image_data: bool = False,
        image_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        return self._run_async_coro(
            lambda: self.rerender_page_async(
                image_path=image_path,
                output_dir=output_dir,
                output_path=output_path,
                config_path=config_path,
                auto_scale_font=auto_scale_font,
                apply_text_replacements=apply_text_replacements,
                draw_overlay=draw_overlay,
                include_image_data=include_image_data,
                image_paths=image_paths,
            )
        )

    # ─── Phase 2 Helpers & Tools (AI Pipeline & VRAM Management) ───

    def _resolve_batch_image_paths(
        self,
        image_paths: Any,
        *,
        output_dir: Optional[str] = None,
    ) -> List[str]:
        if not isinstance(image_paths, list) or not image_paths:
            raise ValueError("image_paths must be a non-empty list of image file paths")
        resolved: list[str] = []
        seen: set[str] = set()
        for idx, raw_path in enumerate(image_paths):
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValueError(f"image_paths[{idx}] must be a non-empty path string")
            src, _ = self._resolve_source_image(raw_path, output_dir=output_dir)
            key = _real_path_key(src)
            if key not in seen:
                seen.add(key)
                resolved.append(src)
        return resolved

    def _build_batch_save_info(
        self,
        source_paths: Sequence[str],
        raw_config: Dict[str, Any],
        *,
        output_dir: Optional[str] = None,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        cli_cfg = raw_config.get("cli") if isinstance(raw_config.get("cli"), dict) else {}
        app_cfg = raw_config.get("app") if isinstance(raw_config.get("app"), dict) else {}

        output_format = _sanitize_output_format(cli_cfg.get("format"))

        source_dir_keys = {_real_path_key(os.path.dirname(p)) for p in source_paths}
        resolved_dir: Optional[str] = None
        save_to_source_dir = False
        explicit_output_dir = bool(output_dir)

        if output_dir:
            checked_out = self._assert_path_allowed(output_dir, label="output_dir")
            if _real_path_key(checked_out) in source_dir_keys:
                raise ValueError(
                    "Refusing to write translated outputs directly into the raw source directory; "
                    "choose a separate output_dir"
                )
            resolved_dir = checked_out
        elif self._default_output_dir and self._is_path_allowed(self._default_output_dir):
            if _real_path_key(self._default_output_dir) not in source_dir_keys:
                resolved_dir = self._default_output_dir
        elif cli_cfg.get("save_to_source_dir", False):
            save_to_source_dir = True
        else:
            configured = app_cfg.get("last_output_path")
            if isinstance(configured, str) and configured.strip() and os.path.isdir(configured.strip()):
                candidate_dir = os.path.abspath(configured.strip())
                if len(source_dir_keys) == 1:
                    book_name = os.path.basename(os.path.normpath(os.path.dirname(source_paths[0])))
                    if (
                        book_name
                        and os.path.basename(os.path.normpath(candidate_dir)).casefold()
                        != book_name.casefold()
                    ):
                        book_subdir = os.path.join(candidate_dir, book_name)
                        if self._is_path_allowed(book_subdir):
                            candidate_dir = book_subdir
                if self._is_path_allowed(candidate_dir) and _real_path_key(candidate_dir) not in source_dir_keys:
                    resolved_dir = candidate_dir

        if resolved_dir is None:
            save_to_source_dir = True
            resolved_dir = os.path.join(get_work_dir(source_paths[0]), "result")

        # Preserve subfolder structure when translating pages from multiple directories into one output_dir,
        # preventing filename collisions (e.g. ch1/01.png and ch2/01.png) and avoiding non-deterministic
        # set iteration when directories are nested or share string prefixes.
        input_folders: set[str] = set()
        if not save_to_source_dir and len(source_dir_keys) > 1:
            unique_dirs = sorted({os.path.normpath(os.path.dirname(p)) for p in source_paths})
            basenames = [os.path.basename(d).casefold() for d in unique_dirs]
            has_duplicate_basenames = len(set(basenames)) != len(unique_dirs)
            has_nested_or_prefix = False
            for i, d_a in enumerate(unique_dirs):
                for d_b in unique_dirs[i + 1 :]:
                    if d_b.startswith(d_a) or d_a.startswith(d_b):
                        has_nested_or_prefix = True
                        break
                    try:
                        k_a, k_b = _real_path_key(d_a), _real_path_key(d_b)
                        if os.path.commonpath([k_a, k_b]) in (k_a, k_b):
                            has_nested_or_prefix = True
                            break
                    except ValueError:
                        pass
                if has_nested_or_prefix:
                    break
            if not has_duplicate_basenames and not has_nested_or_prefix:
                input_folders = set(unique_dirs)
            else:
                try:
                    input_folders = {os.path.normpath(os.path.commonpath(unique_dirs))}
                except ValueError:
                    input_folders = set(unique_dirs)

        save_info: Dict[str, Any] = {
            "output_folder": resolved_dir,
            "format": output_format,
            "overwrite": bool(overwrite),
            "input_folders": input_folders,
            "save_to_source_dir": save_to_source_dir,
        }

        def _validate_all_predicted_outputs(info: Dict[str, Any]) -> None:
            for src in source_paths:
                pred_out = _predict_batch_output_path(src, info)
                self._assert_path_allowed(pred_out, label="output_path")
                if self._allowed_roots and os.path.islink(pred_out):
                    raise PermissionError(f"Refusing to write through symlink output_path: {pred_out!r}")
                self._assert_not_protected_project_image(pred_out, src)
                map_path = os.path.join(os.path.dirname(pred_out), "translation_map.json")
                self._assert_path_allowed(map_path, label="translation_map")
                if self._allowed_roots and os.path.islink(map_path):
                    raise PermissionError(f"Refusing to write through symlink translation_map: {map_path!r}")

        try:
            _validate_all_predicted_outputs(save_info)
        except (ValueError, PermissionError):
            if explicit_output_dir or save_to_source_dir:
                raise
            # Implicit default/last output path collided with a protected image or left allowed_roots:
            # fall back safely to per-source manga_translator_work/result.
            save_info = {
                "output_folder": os.path.join(get_work_dir(source_paths[0]), "result"),
                "format": output_format,
                "overwrite": bool(overwrite),
                "input_folders": set(),
                "save_to_source_dir": True,
            }
            _validate_all_predicted_outputs(save_info)

        return save_info

    def _draw_page_overlay_safe(
        self,
        source_path: str,
        *,
        base_image_path: str,
        overlay_suffix: str,
        page_data: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        if page_data is None:
            return None
        indexed = [
            (idx, item)
            for idx, item in enumerate(page_data.get("regions") or [])
            if isinstance(item, dict)
        ]
        work_img = _resolve_valid_work_image_path(source_path, page_data)
        if work_img and not self._is_path_allowed(work_img):
            work_img = None
        inp_img = find_inpainted_path(source_path)
        if inp_img and not self._is_path_allowed(inp_img):
            inp_img = None
        coord_size = _resolve_region_coord_size(
            source_path,
            page_data,
            work_image_path=work_img,
            inpainted_path=inp_img,
        )
        stem = os.path.splitext(os.path.basename(source_path))[0]
        preview_dir = os.path.join(get_work_dir(source_path), MCP_PREVIEWS_SUBDIR)
        target_overlay = os.path.join(preview_dir, f"{stem}_{overlay_suffix}_overlay.jpg")
        self._assert_path_allowed(target_overlay, label="overlay_path")
        meta = _draw_numbered_overlay(
            base_image_path, indexed, target_overlay, coord_size=coord_size
        )
        return meta["overlay_path"]

    # ─── Tool 6: run_detect ───

    async def run_detect_async(
        self,
        image_paths: Sequence[str],
        output_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        overwrite: bool = True,
        draw_overlay: bool = True,
        use_gpu: Optional[bool] = None,
        unload_after: bool = False,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        overwrite_flag = _parse_bool_arg(overwrite, field_name="overwrite", default=True)
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=True)
        use_gpu_opt = (
            _parse_bool_arg(use_gpu, field_name="use_gpu", default=True)
            if use_gpu is not None
            else None
        )
        unload_flag = _parse_bool_arg(unload_after, field_name="unload_after", default=False)

        if output_dir:
            self._assert_path_allowed(output_dir, label="output_dir")
        source_paths = self._resolve_batch_image_paths(image_paths, output_dir=output_dir)
        for src in source_paths:
            self._assert_path_allowed(get_json_path(src, create_dir=False), label="json_path")
            self._assert_path_allowed(get_work_image_path(src, create_dir=False), label="work_image_path")
            yolo_path = find_yolo_label_path(src)
            if yolo_path:
                self._assert_path_allowed(yolo_path, label="yolo_label_path")

        raw_config = self._load_raw_config_dict(config_path)
        _prepare_phase2_runtime_env(raw_config)
        path_guard = self._is_path_allowed if self._allowed_roots else None
        cfg = _build_full_pipeline_config(
            raw_config,
            mode=WorkflowMode.DETECT_ONLY,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )
        translator_params = _build_translator_params(
            raw_config,
            mode=WorkflowMode.DETECT_ONLY,
            use_gpu=use_gpu_opt,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )
        # detect_only does not write rendered output images, so output_dir == source_dir must not error.
        save_info = {
            "output_folder": os.path.join(get_work_dir(source_paths[0]), "result"),
            "format": None,
            "overwrite": overwrite_flag,
            "input_folders": set(),
            "save_to_source_dir": True,
        }

        from manga_translator.manga_translator import MangaTranslator

        async with self._acquire_pipeline_lock():
            _raise_if_cancelled("run_detect cancelled")
            translator = None
            unloaded = None
            total_pages = len(source_paths)
            _emit_progress(0, total_pages, f"run_detect: starting {total_pages} page(s)")
            try:
                translator = MangaTranslator(params=translator_params)
                _attach_translator_cancel_hook(translator)
                prog_state = _attach_translator_progress_hooks(
                    translator, tool_name="run_detect", total_pages=total_pages
                )
                contexts = await translator.translate_batch(
                    [(p, cfg) for p in source_paths],
                    save_info=save_info,
                )

                ctx_by_key = {
                    _real_path_key(getattr(c, "image_name", "") or ""): c
                    for c in (contexts or [])
                    if c is not None and getattr(c, "image_name", None)
                }

                pages_out: list[Dict[str, Any]] = []
                succeeded = 0
                skipped = 0
                failed = 0

                for src in source_paths:
                    _raise_if_cancelled("run_detect cancelled")
                    ctx = ctx_by_key.get(_real_path_key(src))
                    ctx_skipped = bool(getattr(ctx, "skipped", False)) if ctx is not None else False
                    ctx_error = (
                        getattr(ctx, "translation_error", None)
                        or getattr(ctx, "error", None)
                    ) if ctx is not None else "Pipeline returned no result context for this page"
                    ctx_ok = bool(getattr(ctx, "success", False)) if ctx is not None else False

                    json_path, _, _, page_data, _ = self._read_page_json_safe(src)
                    region_count = len(page_data.get("regions") or []) if page_data else 0
                    status = _resolve_page_status(page_data)

                    if ctx_skipped:
                        skipped += 1
                    elif ctx is None or ctx_error or (not ctx_ok and page_data is None):
                        failed += 1
                    else:
                        succeeded += 1

                    overlay_path = None
                    if draw_overlay_flag and page_data is not None and not ctx_error:
                        work_img = _resolve_valid_work_image_path(src, page_data)
                        if work_img and not self._is_path_allowed(work_img):
                            work_img = None
                        base_for_overlay = work_img or src
                        overlay_path = self._draw_page_overlay_safe(
                            src,
                            base_image_path=base_for_overlay,
                            overlay_suffix="source",
                            page_data=page_data,
                        )

                    pages_out.append(
                        {
                            "source_path": src,
                            "json_path": json_path,
                            "status": status,
                            "region_count": region_count,
                            "overlay_path": overlay_path,
                            "skipped": ctx_skipped,
                            "skip_reason": getattr(ctx, "skip_reason", None) if ctx_skipped else None,
                            "error": str(ctx_error) if ctx_error else None,
                        }
                    )
                if prog_state["last_progress"] < float(total_pages):
                    _emit_progress(
                        total_pages,
                        total_pages,
                        f"run_detect: completed ({succeeded} ok, {skipped} skipped, {failed} failed)",
                    )
            finally:
                if translator is not None:
                    await _cleanup_translator_tasks(translator)
                if unload_flag:
                    unloaded = await self._unload_models_unlocked(None)

        result: Dict[str, Any] = {
            "total": len(source_paths),
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
            "pages": pages_out,
        }
        if unloaded is not None:
            result["unloaded_models"] = unloaded["unloaded"]
        return result

    def run_detect(
        self,
        image_paths: Sequence[str],
        output_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        overwrite: bool = True,
        draw_overlay: bool = True,
        use_gpu: Optional[bool] = None,
        unload_after: bool = False,
    ) -> Dict[str, Any]:
        return self._run_async_coro(
            lambda: self.run_detect_async(
                image_paths=image_paths,
                output_dir=output_dir,
                config_path=config_path,
                overwrite=overwrite,
                draw_overlay=draw_overlay,
                use_gpu=use_gpu,
                unload_after=unload_after,
            )
        )

    # ─── Tool 7: run_translate_from_boxes ───

    async def run_translate_from_boxes_async(
        self,
        image_paths: Sequence[str],
        output_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        overwrite: bool = True,
        draw_overlay: bool = False,
        use_gpu: Optional[bool] = None,
        unload_after: bool = False,
        skip_translation: bool = False,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        overwrite_flag = _parse_bool_arg(overwrite, field_name="overwrite", default=True)
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=False)
        use_gpu_opt = (
            _parse_bool_arg(use_gpu, field_name="use_gpu", default=True)
            if use_gpu is not None
            else None
        )
        unload_flag = _parse_bool_arg(unload_after, field_name="unload_after", default=False)
        skip_translation_flag = _parse_bool_arg(
            skip_translation, field_name="skip_translation", default=False
        )

        source_paths = self._resolve_batch_image_paths(image_paths, output_dir=output_dir)
        missing_json = [p for p in source_paths if not find_json_path(p)]
        if missing_json:
            raise FileNotFoundError(
                f"Missing _translations.json for {len(missing_json)} page(s): {missing_json}. "
                "Run run_detect or edit_regions(add) first."
            )
        for src in source_paths:
            existing_json = find_json_path(src)
            if existing_json:
                self._assert_path_allowed(existing_json, label="json_path")
            self._assert_path_allowed(get_json_path(src, create_dir=False), label="json_path")
            self._assert_path_allowed(get_inpainted_path(src, create_dir=False), label="inpainted_path")
            self._assert_path_allowed(get_work_image_path(src, create_dir=False), label="work_image_path")

        raw_config = self._load_raw_config_dict(config_path)
        _prepare_phase2_runtime_env(raw_config)
        effective_raw_config = (
            _apply_skip_translation_overrides(raw_config)
            if skip_translation_flag
            else raw_config
        )
        path_guard = self._is_path_allowed if self._allowed_roots else None
        cfg = _build_full_pipeline_config(
            effective_raw_config,
            mode=WorkflowMode.TRANSLATE_FROM_BOXES,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )
        translator_params = _build_translator_params(
            effective_raw_config,
            mode=WorkflowMode.TRANSLATE_FROM_BOXES,
            use_gpu=use_gpu_opt,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )
        if skip_translation_flag:
            if output_dir:
                self._assert_path_allowed(output_dir, label="output_dir")
            # Do not write a blank textless inpainted image into output_dir or pollute translation_map.json.
            save_info = None
        else:
            save_info = self._build_batch_save_info(
                source_paths, effective_raw_config, output_dir=output_dir, overwrite=overwrite_flag
            )

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from manga_translator.manga_translator import MangaTranslator

        async with self._acquire_pipeline_lock():
            async with self._acquire_render_lock():
                _raise_if_cancelled("run_translate_from_boxes cancelled")
                translator = None
                unloaded = None
                total_pages = len(source_paths)
                tool_label = (
                    "run_translate_from_boxes(skip_translation)"
                    if skip_translation_flag
                    else "run_translate_from_boxes"
                )
                _emit_progress(0, total_pages, f"{tool_label}: starting {total_pages} page(s)")
                preserved_bubble_masks: Dict[str, Any] = {}
                captured_bubble_masks: Dict[str, str] = {}
                completed_skip_contexts: Dict[str, Any] = {}
                finalized_skip_keys: set[str] = set()

                def _finalize_skip_translation_page_json(
                    src_path: str,
                    ctx_obj: Any,
                    json_p: Optional[str],
                    doc: Optional[Dict[str, Any]],
                    img_key: Optional[str],
                    p_data: Optional[Dict[str, Any]],
                    json_indent: int,
                ) -> Optional[Dict[str, Any]]:
                    if (
                        not json_p
                        or doc is None
                        or img_key is None
                        or not isinstance(p_data, dict)
                    ):
                        return p_data
                    s_key = _real_path_key(src_path)
                    ctx_bubble = getattr(ctx_obj, "bubble_mask", None) if ctx_obj is not None else None
                    bubble_b64 = (
                        captured_bubble_masks.get(s_key)
                        or (
                            encode_single_channel_mask_b64(ctx_bubble)
                            if ctx_bubble is not None
                            else None
                        )
                        or preserved_bubble_masks.get(s_key)
                    )
                    needs_bubble_write = bool(bubble_b64 and not p_data.get("detect_bubble_mask"))
                    needs_flag_fix = (
                        p_data.get("skip_text_replacements") is not False
                        or p_data.get("skip_font_scaling") is not False
                    )
                    desired_pending = bool(p_data.get("regions"))
                    needs_pending_fix = (
                        bool(p_data.get("skip_translation_pending", False)) != desired_pending
                    )
                    if not (needs_bubble_write or needs_flag_fix or needs_pending_fix):
                        return p_data
                    with self._json_io_lock:
                        working_doc = copy.deepcopy(doc)
                        if isinstance(working_doc.get(img_key), dict):
                            if needs_bubble_write:
                                working_doc[img_key]["detect_bubble_mask"] = bubble_b64
                            working_doc[img_key]["skip_text_replacements"] = False
                            working_doc[img_key]["skip_font_scaling"] = False
                            if desired_pending:
                                working_doc[img_key]["skip_translation_pending"] = True
                            else:
                                working_doc[img_key].pop("skip_translation_pending", None)
                            _atomic_write_json(
                                json_p, working_doc, indent=json_indent, backup=False
                            )
                            return working_doc[img_key]
                    return p_data

                def _flush_unfinalized_skip_pages() -> None:
                    if not (skip_translation_flag and completed_skip_contexts):
                        return
                    for done_src in source_paths:
                        done_key = _real_path_key(done_src)
                        if done_key in completed_skip_contexts and done_key not in finalized_skip_keys:
                            try:
                                j_p, f_doc, i_key, p_dat, j_ind = self._read_page_json_safe(done_src)
                                _finalize_skip_translation_page_json(
                                    done_src,
                                    completed_skip_contexts[done_key],
                                    j_p,
                                    f_doc,
                                    i_key,
                                    p_dat,
                                    j_ind,
                                )
                                finalized_skip_keys.add(done_key)
                            except Exception as fin_exc:
                                logger.debug(
                                    "Ignoring post-cancel skip_translation JSON cleanup error for %s: %s",
                                    done_src,
                                    fin_exc,
                                )

                if skip_translation_flag:
                    for src in source_paths:
                        _, _, _, pre_page_data, _ = self._read_page_json_safe(src)
                        if isinstance(pre_page_data, dict) and pre_page_data.get("detect_bubble_mask"):
                            preserved_bubble_masks[_real_path_key(src)] = pre_page_data["detect_bubble_mask"]
                try:
                    translator = MangaTranslator(params=translator_params)
                    _attach_translator_cancel_hook(translator)
                    prog_state = _attach_translator_progress_hooks(
                        translator, tool_name=tool_label, total_pages=total_pages
                    )
                    if skip_translation_flag:
                        add_file_hook = getattr(translator, "add_file_completed_hook", None)
                        if callable(add_file_hook):
                            def _track_completed_skip_page(done_ctx: Any) -> None:
                                img_name = getattr(done_ctx, "image_name", None)
                                if img_name and not (
                                    getattr(done_ctx, "translation_error", None)
                                    or getattr(done_ctx, "error", None)
                                ):
                                    completed_skip_contexts[_real_path_key(str(img_name))] = done_ctx

                            add_file_hook(_track_completed_skip_page)
                    # Snapshot ctx.bubble_mask before _run_text_rendering clears it to None, so even
                    # pages created without run_detect (e.g. edit_regions(add) / YOLO) retain bubble geometry.
                    if skip_translation_flag and callable(getattr(translator, "_run_text_rendering", None)):
                        orig_run_text_rendering = translator._run_text_rendering

                        async def _capture_bubble_before_render(run_cfg, run_ctx, *args, **kwargs):
                            bm = getattr(run_ctx, "bubble_mask", None)
                            img_name = getattr(run_ctx, "image_name", None)
                            if bm is not None and img_name:
                                encoded_bm = encode_single_channel_mask_b64(bm)
                                if encoded_bm:
                                    captured_bubble_masks[_real_path_key(img_name)] = encoded_bm
                            return await orig_run_text_rendering(run_cfg, run_ctx, *args, **kwargs)

                        translator._run_text_rendering = _capture_bubble_before_render

                    contexts = await translator.translate_batch(
                        [(p, cfg) for p in source_paths],
                        save_info=save_info,
                    )

                    ctx_by_key = {
                        _real_path_key(getattr(c, "image_name", "") or ""): c
                        for c in (contexts or [])
                        if c is not None and getattr(c, "image_name", None)
                    }
                    if skip_translation_flag:
                        for c_key, c_obj in ctx_by_key.items():
                            if not (
                                getattr(c_obj, "translation_error", None)
                                or getattr(c_obj, "error", None)
                            ):
                                completed_skip_contexts.setdefault(c_key, c_obj)

                    pages_out: list[Dict[str, Any]] = []
                    succeeded = 0
                    skipped = 0
                    failed = 0

                    for src in source_paths:
                        _raise_if_cancelled("run_translate_from_boxes cancelled")
                        src_key = _real_path_key(src)
                        ctx = ctx_by_key.get(src_key)
                        ctx_skipped = bool(getattr(ctx, "skipped", False)) if ctx is not None else False
                        ctx_error = (
                            getattr(ctx, "translation_error", None)
                            or getattr(ctx, "error", None)
                        ) if ctx is not None else "Pipeline returned no result context for this page"

                        json_path, full_doc, image_key, page_data, indent = self._read_page_json_safe(src)
                        # In skip_translation mode, save_info=None skips _save_and_cleanup_context (so ctx.success
                        # may remain unset even though inpainting + _save_text_to_file succeeded).
                        ctx_ok = bool(getattr(ctx, "success", False)) if ctx is not None else False
                        if skip_translation_flag and ctx is not None and not ctx_error:
                            ctx_ok = ctx_ok or bool(getattr(ctx, "json_path", None) or page_data is not None)

                        # Post-process skip_translation JSON:
                        # 1) Restore/persist detect_bubble_mask for deferred balloon_fill rerender.
                        # 2) Clear false skip_text_replacements=True stamped by _save_text_to_file on Renderer.none
                        #    and keep skip_font_scaling=False until the final translated render runs.
                        if skip_translation_flag and not ctx_error:
                            page_data = _finalize_skip_translation_page_json(
                                src, ctx, json_path, full_doc, image_key, page_data, indent
                            )
                            finalized_skip_keys.add(src_key)

                        out_path = None
                        if not skip_translation_flag and not ctx_error and ctx is not None:
                            candidate_out = getattr(ctx, "output_path", None)
                            if candidate_out and self._is_path_allowed(candidate_out) and os.path.isfile(candidate_out):
                                out_path = candidate_out
                            if out_path is None:
                                out_path = self._find_existing_rendered_path(
                                    src,
                                    page_data=page_data,
                                    output_dir=save_info.get("output_folder")
                                    if (save_info and not save_info.get("save_to_source_dir"))
                                    else None,
                                )

                        region_count = len(page_data.get("regions") or []) if page_data else 0
                        status = _resolve_page_status(page_data)

                        if ctx_skipped:
                            skipped += 1
                        elif ctx is None or ctx_error or not ctx_ok:
                            failed += 1
                        else:
                            succeeded += 1

                        overlay_path = None
                        if draw_overlay_flag and not ctx_error and page_data is not None:
                            if skip_translation_flag:
                                work_img = _resolve_valid_work_image_path(src, page_data)
                                if work_img and not self._is_path_allowed(work_img):
                                    work_img = None
                                overlay_path = self._draw_page_overlay_safe(
                                    src,
                                    base_image_path=work_img or src,
                                    overlay_suffix="source",
                                    page_data=page_data,
                                )
                            elif out_path and os.path.isfile(out_path):
                                overlay_path = self._draw_page_overlay_safe(
                                    src,
                                    base_image_path=out_path,
                                    overlay_suffix="rendered",
                                    page_data=page_data,
                                )

                        pages_out.append(
                            {
                                "source_path": src,
                                "json_path": json_path,
                                "output_path": out_path,
                                "status": status,
                                "region_count": region_count,
                                "overlay_path": overlay_path,
                                "skipped": ctx_skipped,
                                "skip_reason": getattr(ctx, "skip_reason", None) if ctx_skipped else None,
                                "error": str(ctx_error) if ctx_error else None,
                            }
                        )
                    if prog_state["last_progress"] < float(total_pages):
                        _emit_progress(
                            total_pages,
                            total_pages,
                            f"{tool_label}: completed ({succeeded} ok, {skipped} skipped, {failed} failed)",
                        )
                finally:
                    _flush_unfinalized_skip_pages()
                    if translator is not None:
                        await _cleanup_translator_tasks(translator)
                    if unload_flag:
                        unloaded = await self._unload_models_unlocked(None)

        result: Dict[str, Any] = {
            "total": len(source_paths),
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
            "configured_fonts": _extract_configured_fonts(raw_config),
            "pages": pages_out,
        }
        if skip_translation_flag:
            result["skip_translation"] = True
            result["render_hints"] = _build_skip_translation_render_hints(raw_config)
        if unloaded is not None:
            result["unloaded_models"] = unloaded["unloaded"]
        return result

    def run_translate_from_boxes(
        self,
        image_paths: Sequence[str],
        output_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        overwrite: bool = True,
        draw_overlay: bool = False,
        use_gpu: Optional[bool] = None,
        unload_after: bool = False,
        skip_translation: bool = False,
    ) -> Dict[str, Any]:
        return self._run_async_coro(
            lambda: self.run_translate_from_boxes_async(
                image_paths=image_paths,
                output_dir=output_dir,
                config_path=config_path,
                overwrite=overwrite,
                draw_overlay=draw_overlay,
                use_gpu=use_gpu,
                unload_after=unload_after,
                skip_translation=skip_translation,
            )
        )

    # ─── Tool 8: re_inpaint_page ───

    async def re_inpaint_page_async(
        self,
        image_path: str,
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        backup: bool = True,
        use_gpu: Optional[bool] = None,
        draw_overlay: bool = False,
        include_image_data: bool = False,
        unload_after: bool = False,
        force_mask_region_ids: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        backup_flag = _parse_bool_arg(backup, field_name="backup", default=True)
        use_gpu_opt = (
            _parse_bool_arg(use_gpu, field_name="use_gpu", default=True)
            if use_gpu is not None
            else None
        )
        draw_overlay_flag = _parse_bool_arg(draw_overlay, field_name="draw_overlay", default=False)
        include_img_flag = _parse_bool_arg(
            include_image_data, field_name="include_image_data", default=False
        )
        unload_flag = _parse_bool_arg(unload_after, field_name="unload_after", default=False)

        source_path, rendered_hint = self._resolve_source_image(image_path, output_dir=output_dir)
        target_inpainted_path = self._assert_path_allowed(
            get_inpainted_path(source_path, create_dir=False),
            label="inpainted_path",
        )

        raw_config = self._load_raw_config_dict(config_path)
        _prepare_phase2_runtime_env(raw_config)
        path_guard = self._is_path_allowed if self._allowed_roots else None
        cfg = _build_full_pipeline_config(
            raw_config,
            mode=WorkflowMode.INPAINT_ONLY,
            path_allowed_fn=path_guard,
            is_caller_config=bool(config_path),
        )

        async with self._acquire_pipeline_lock():
            async with self._acquire_render_lock():
                translator = None
                unloaded = None
                try:
                    with self._json_io_lock:
                        json_path, full_doc, image_key, page_data, indent = self._read_page_json_safe(source_path)
                    if page_data is None or json_path is None or full_doc is None or image_key is None:
                        raise FileNotFoundError(
                            f"Translation JSON not found for {source_path}; run detection/translation or edit_regions first."
                        )
                    if _is_detect_only_page(page_data):
                        raise ValueError(
                            f"{source_path} is a detect_only draft; call run_translate_from_boxes instead of re_inpaint_page."
                        )

                    self._assert_path_allowed(json_path, label="json_path")
                    if backup_flag:
                        self._assert_path_allowed(json_path + ".bak", label="backup_path")

                    # Validate and lock in target output path upfront (preserving mapped rendered_hint).
                    resolved_output = self._resolve_rerender_output_path(
                        source_path,
                        page_data=page_data,
                        raw_config=raw_config,
                        output_dir=output_dir,
                        output_path=output_path,
                        rendered_hint=rendered_hint,
                    )

                    valid_work_image = _resolve_valid_work_image_path(source_path, page_data)
                    if valid_work_image and not self._is_path_allowed(valid_work_image):
                        valid_work_image = None
                    display_source_path = valid_work_image or source_path

                    raw_regions = page_data.get("regions") or []
                    forced_region_ids = _parse_region_id_list(
                        force_mask_region_ids,
                        field_name="force_mask_region_ids",
                        region_count=len(raw_regions),
                    )
                    forced_id_set = set(forced_region_ids)
                    # Resolve world-space rotated / custom-white-frame polygons for accurate mask & inpainting.
                    inpaint_blocks, skipped_regions = _build_inpaint_world_blocks(raw_regions, cfg)

                    inpainted_path: Optional[str] = None
                    mask_pixels = 0
                    backup_path: Optional[str] = None

                    _raise_if_cancelled("re_inpaint_page cancelled")
                    _emit_progress(0, 3, f"re_inpaint_page: refining mask ({os.path.basename(source_path)})")
                    if not inpaint_blocks:
                        # All boxes removed: delete stale inpainted base & clear mask so clean artwork is restored.
                        existing_inp = find_inpainted_path(source_path)
                        if existing_inp and self._is_path_allowed(existing_inp):
                            try:
                                os.remove(existing_inp)
                            except FileNotFoundError:
                                pass
                        with self._json_io_lock:
                            fresh_path, fresh_doc, fresh_key, _, fresh_indent = self._read_page_json_safe(source_path)
                            if fresh_path and fresh_doc is not None and fresh_key is not None:
                                working_doc = copy.deepcopy(fresh_doc)
                                if isinstance(working_doc.get(fresh_key), list):
                                    working_doc[fresh_key] = {"regions": working_doc[fresh_key]}
                                working_page = working_doc[fresh_key]
                                working_page.pop("mask_raw", None)
                                working_page.pop("mask_is_refined", None)
                                backup_path = _atomic_write_json(
                                    fresh_path, working_doc, indent=fresh_indent, backup=backup_flag
                                )
                    else:
                        source_pil = open_pil_image(display_source_path, eager=True)
                        temp_inp: Optional[str] = None
                        try:
                            source_rgb, source_alpha = load_image(source_pil)
                            img_h, img_w = source_rgb.shape[:2]

                            # On upscaled projects where editor_base is missing, regions/masks live in upscaled space:
                            # adopt the upscaled canvas size (matching rerender_page) so boxes aren't clipped to 1x.
                            if valid_work_image is None and page_data.get("upscale_ratio"):
                                existing_inp_for_size = find_inpainted_path(source_path)
                                if existing_inp_for_size and not self._is_path_allowed(existing_inp_for_size):
                                    existing_inp_for_size = None
                                coord_w, coord_h = _resolve_region_coord_size(
                                    source_path,
                                    page_data,
                                    work_image_path=None,
                                    inpainted_path=existing_inp_for_size,
                                )
                                if coord_w > img_w and coord_h > img_h:
                                    logger.info(
                                        "Adopting upscaled canvas %s during re_inpaint_page for %s (editor_base missing)",
                                        (coord_h, coord_w),
                                        source_path,
                                    )
                                    source_rgb = cv2.resize(
                                        source_rgb, (coord_w, coord_h), interpolation=cv2.INTER_LINEAR
                                    )
                                    if source_alpha is not None:
                                        source_alpha = cv2.resize(
                                            source_alpha, (coord_w, coord_h), interpolation=cv2.INTER_LINEAR
                                        )
                                    img_h, img_w = coord_h, coord_w

                            # Seed mask from detect_mask_raw (preferred) or existing mask_raw.
                            has_detect_mask_raw = page_data.get("detect_mask_raw") is not None
                            already_refined_only = (
                                not has_detect_mask_raw
                                and page_data.get("mask_raw") is not None
                                and bool(page_data.get("mask_is_refined", False))
                            )
                            old_mask = None
                            base_seed_mask = None
                            if has_detect_mask_raw:
                                base_seed_mask = _decode_mask_raw(page_data.get("detect_mask_raw"))
                                if base_seed_mask is not None and base_seed_mask.shape[:2] != (img_h, img_w):
                                    base_seed_mask = cv2.resize(
                                        base_seed_mask, (img_w, img_h), interpolation=cv2.INTER_NEAREST
                                    )
                            elif page_data.get("mask_raw") is not None:
                                old_mask = _decode_mask_raw(page_data.get("mask_raw"))
                                if old_mask is not None and old_mask.shape[:2] != (img_h, img_w):
                                    old_mask = cv2.resize(
                                        old_mask, (img_w, img_h), interpolation=cv2.INTER_NEAREST
                                    )
                                if old_mask is not None and not already_refined_only:
                                    base_seed_mask = _clip_mask_to_text_blocks(old_mask, inpaint_blocks)

                            bubble_mask = None
                            if page_data.get("detect_bubble_mask") is not None:
                                bubble_mask = _decode_mask_raw(page_data.get("detect_bubble_mask"))
                                if bubble_mask is not None and bubble_mask.shape[:2] != (img_h, img_w):
                                    bubble_mask = cv2.resize(
                                        bubble_mask, (img_w, img_h), interpolation=cv2.INTER_NEAREST
                                    )

                            from manga_translator.manga_translator import MangaTranslator

                            translator_params = _build_translator_params(
                                raw_config,
                                mode=WorkflowMode.INPAINT_ONLY,
                                use_gpu=use_gpu_opt,
                                path_allowed_fn=path_guard,
                                is_caller_config=bool(config_path),
                            )
                            translator = MangaTranslator(params=translator_params)
                            _attach_translator_cancel_hook(translator)

                            ctx = Context()
                            ctx.input = source_pil
                            ctx.image_name = source_path
                            ctx.img_rgb = source_rgb
                            ctx.img_alpha = source_alpha
                            ctx.text_regions = inpaint_blocks
                            ctx.bubble_mask = bubble_mask
                            ctx.detected_panels = parse_detected_panels(page_data.get("detect_panels"))
                            ctx.config = cfg
                            ctx.verbose = False

                            limit_to_bubble = bool(getattr(cfg.ocr, "limit_mask_dilation_to_bubble_mask", False))
                            needs_bubble = (
                                limit_to_bubble
                                or bool(getattr(cfg.ocr, "use_model_bubble_repair_intersection", False))
                                or bool(getattr(cfg.inpainter, "solid_fill_pure_bubbles", False))
                            )
                            if ctx.bubble_mask is None and needs_bubble and hasattr(translator, "_prime_bubble_detection_cache"):
                                try:
                                    translator._prime_bubble_detection_cache(cfg, ctx)
                                except Exception as bubble_exc:
                                    logger.warning("Bubble cache priming failed during re_inpaint_page: %s", bubble_exc)

                            forced_blocks = [
                                b
                                for b in inpaint_blocks
                                if getattr(b, "_agent_region_idx", None) in forced_id_set
                            ]
                            forced_poly_mask: Optional[np.ndarray] = None
                            if forced_blocks:
                                forced_poly_mask = np.zeros((img_h, img_w), dtype=np.uint8)
                                for fb in forced_blocks:
                                    np.maximum(
                                        forced_poly_mask,
                                        _block_world_polygon_mask(fb, (img_h, img_w)),
                                        out=forced_poly_mask,
                                    )

                            if already_refined_only and old_mask is not None:
                                # Existing mask_raw is already refined/dilated (detect_mask_raw absent):
                                # preserve clipped pixels for already-covered boxes (prevents double dilation
                                # and prevents complete_mask from dropping rotated boxes), and refine only
                                # newly added / moved / expanded / force-masked boxes.
                                preserved_mask = _clip_mask_to_text_blocks(old_mask, inpaint_blocks, pad_px=0)
                                _, uncovered_blocks = _partition_refined_mask_blocks(preserved_mask, inpaint_blocks)
                                if forced_blocks:
                                    uncovered_ids = {id(b) for b in uncovered_blocks}
                                    for fb in forced_blocks:
                                        if id(fb) not in uncovered_ids:
                                            uncovered_blocks.append(fb)
                                            uncovered_ids.add(id(fb))
                                if uncovered_blocks:
                                    uncovered_existing = _clip_mask_to_text_blocks(
                                        old_mask, uncovered_blocks, pad_px=0
                                    )
                                    uncovered_seed = ensure_mask_raw_covers_regions(
                                        uncovered_existing, (img_h, img_w), uncovered_blocks
                                    )
                                    if forced_poly_mask is not None and np.any(forced_poly_mask):
                                        uncovered_seed = np.maximum(uncovered_seed, forced_poly_mask)
                                    ctx.text_regions = uncovered_blocks
                                    ctx.mask_raw = uncovered_seed
                                    new_refined = await translator._run_mask_refinement(cfg, ctx)
                                    if new_refined is None or not np.any(new_refined):
                                        fallback_fn = getattr(translator, "_fallback_simple_mask_dilation", None)
                                        new_refined = fallback_fn(cfg, ctx) if callable(fallback_fn) else None
                                        if new_refined is None or not np.any(new_refined):
                                            new_refined = uncovered_seed
                                    new_refined = _ensure_refined_mask_covers_blocks(
                                        new_refined,
                                        uncovered_blocks,
                                        bubble_mask=ctx.bubble_mask,
                                        limit_to_bubble=limit_to_bubble,
                                    )
                                    refined_mask = np.maximum(preserved_mask, new_refined)
                                    ctx.text_regions = inpaint_blocks
                                    ctx.mask_raw = np.maximum(preserved_mask, uncovered_seed)
                                else:
                                    refined_mask = preserved_mask
                                    ctx.mask_raw = preserved_mask
                                refined_mask = _ensure_refined_mask_covers_blocks(
                                    refined_mask,
                                    inpaint_blocks,
                                    bubble_mask=ctx.bubble_mask,
                                    limit_to_bubble=limit_to_bubble,
                                )
                            else:
                                seed_mask = ensure_mask_raw_covers_regions(
                                    base_seed_mask, (img_h, img_w), inpaint_blocks
                                )
                                if forced_poly_mask is not None and np.any(forced_poly_mask):
                                    seed_mask = np.maximum(seed_mask, forced_poly_mask)
                                ctx.mask_raw = seed_mask
                                refined_mask = await translator._run_mask_refinement(cfg, ctx)
                                if refined_mask is None or not np.any(refined_mask):
                                    # Safe fallback clipped strictly to current world boxes so deleted boxes are never re-erased.
                                    clipped_seed = _clip_mask_to_text_blocks(seed_mask, inpaint_blocks, pad_px=0)
                                    ctx.mask_raw = ensure_mask_raw_covers_regions(
                                        clipped_seed, (img_h, img_w), inpaint_blocks
                                    )
                                    fallback_fn = getattr(translator, "_fallback_simple_mask_dilation", None)
                                    refined_mask = fallback_fn(cfg, ctx) if callable(fallback_fn) else None
                                    if refined_mask is None or not np.any(refined_mask):
                                        refined_mask = ctx.mask_raw
                                refined_mask = _ensure_refined_mask_covers_blocks(
                                    refined_mask,
                                    inpaint_blocks,
                                    bubble_mask=ctx.bubble_mask,
                                    limit_to_bubble=limit_to_bubble,
                                )

                            # Guarantee force_mask_region_ids keep full box polygon coverage even when
                            # limit_mask_dilation_to_bubble_mask clipped out-of-bubble handwriting/edges.
                            if forced_poly_mask is not None and np.any(forced_poly_mask):
                                refined_mask = np.maximum(refined_mask, forced_poly_mask)

                            refined_mask = np.where(np.asarray(refined_mask) > 0, 255, 0).astype(np.uint8)
                            ctx.mask = refined_mask
                            mask_pixels = int(np.count_nonzero(refined_mask))

                            _raise_if_cancelled("re_inpaint_page cancelled before inpainting")
                            _emit_progress(1, 3, f"re_inpaint_page: inpainting ({os.path.basename(source_path)})")
                            if mask_pixels > 0:
                                inpainted_rgb = await translator._run_inpainting(cfg, ctx)
                                if inpainted_rgb is None:
                                    raise RuntimeError("Inpainting returned no image")
                                inpainted_rgb = np.asarray(inpainted_rgb, dtype=np.uint8)
                            else:
                                inpainted_rgb = source_rgb

                            _raise_if_cancelled("re_inpaint_page cancelled after inpainting")

                            inpainted_path = target_inpainted_path
                            os.makedirs(os.path.dirname(os.path.abspath(inpainted_path)), exist_ok=True)
                            inp_pil = Image.fromarray(inpainted_rgb)
                            try:
                                save_quality_val = getattr(cfg.cli, "save_quality", None)
                                save_quality = int(save_quality_val) if save_quality_val is not None else 95
                                fd, temp_inp = tempfile.mkstemp(
                                    dir=os.path.dirname(os.path.abspath(inpainted_path)),
                                    prefix=f".{os.path.basename(inpainted_path)}.",
                                    suffix=".tmp",
                                )
                                os.close(fd)
                                save_pil_image(
                                    inp_pil,
                                    temp_inp,
                                    source_image=source_pil,
                                    quality=save_quality,
                                    format=resolve_pil_image_format(inpainted_path),
                                )
                                _atomic_replace_file(temp_inp, inpainted_path)
                                temp_inp = None
                            finally:
                                inp_pil.close()

                            encoded_mask = encode_single_channel_mask_b64(refined_mask)
                            inpaint_manifest = None
                            if encoded_mask and np.any(refined_mask):
                                try:
                                    from manga_translator.utils.inpaint_manifest import (
                                        build_inpaint_manifest,
                                    )

                                    inpaint_manifest = build_inpaint_manifest(
                                        refined_mask, inpainted_path
                                    )
                                except Exception as manifest_error:
                                    logger.warning(
                                        f"Failed to build inpaint manifest for {inpainted_path}: {manifest_error}"
                                    )
                            with self._json_io_lock:
                                fresh_path, fresh_doc, fresh_key, _, fresh_indent = self._read_page_json_safe(source_path)
                                if fresh_path and fresh_doc is not None and fresh_key is not None:
                                    working_doc = copy.deepcopy(fresh_doc)
                                    if isinstance(working_doc.get(fresh_key), list):
                                        working_doc[fresh_key] = {"regions": working_doc[fresh_key]}
                                    working_page = working_doc[fresh_key]
                                    if encoded_mask:
                                        working_page["mask_raw"] = encoded_mask
                                        working_page["mask_is_refined"] = True
                                    working_page.pop("inpaint_manifest", None)
                                    if encoded_mask and inpaint_manifest is not None:
                                        working_page["inpaint_manifest"] = inpaint_manifest
                                    backup_path = _atomic_write_json(
                                        fresh_path, working_doc, indent=fresh_indent, backup=backup_flag
                                    )
                        finally:
                            if temp_inp and os.path.exists(temp_inp):
                                try:
                                    os.unlink(temp_inp)
                                except OSError:
                                    pass
                            try:
                                source_pil.close()
                            except Exception:
                                pass

                    # Immediately re-render using the fresh inpainted base & current regions/overlays
                    _raise_if_cancelled("re_inpaint_page cancelled before rerender")
                    _emit_progress(2, 3, f"re_inpaint_page: re-rendering ({os.path.basename(source_path)})")
                    rerender_res = await self.rerender_page_async(
                        image_path=source_path,
                        output_path=resolved_output,
                        config_path=config_path,
                        auto_scale_font=False,
                        apply_text_replacements=False,
                        draw_overlay=draw_overlay_flag,
                        include_image_data=include_img_flag,
                    )
                    _emit_progress(3, 3, f"re_inpaint_page: completed ({os.path.basename(source_path)})")
                finally:
                    if translator is not None:
                        await _cleanup_translator_tasks(translator)
                    if unload_flag:
                        unloaded = await self._unload_models_unlocked(None)

        result: Dict[str, Any] = {
            "source_path": source_path,
            "json_path": json_path,
            "inpainted_path": inpainted_path,
            "output_path": rerender_res["output_path"],
            "mask_pixels": mask_pixels,
            "rendered_regions": rerender_res["rendered_regions"],
            "skipped_regions": skipped_regions,
            "image_size": rerender_res["image_size"],
            "backup_path": backup_path,
            "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
        }
        if "overlay_path" in rerender_res:
            result["overlay_path"] = rerender_res["overlay_path"]
        if "_mcp_image_paths" in rerender_res:
            result["_mcp_image_paths"] = rerender_res["_mcp_image_paths"]
        if forced_region_ids:
            result["forced_mask_region_ids"] = forced_region_ids
        if unloaded is not None:
            result["unloaded_models"] = unloaded["unloaded"]
        return result

    def re_inpaint_page(
        self,
        image_path: str,
        output_dir: Optional[str] = None,
        output_path: Optional[str] = None,
        config_path: Optional[str] = None,
        backup: bool = True,
        use_gpu: Optional[bool] = None,
        draw_overlay: bool = False,
        include_image_data: bool = False,
        unload_after: bool = False,
        force_mask_region_ids: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        return self._run_async_coro(
            lambda: self.re_inpaint_page_async(
                image_path=image_path,
                output_dir=output_dir,
                output_path=output_path,
                config_path=config_path,
                backup=backup,
                use_gpu=use_gpu,
                draw_overlay=draw_overlay,
                include_image_data=include_image_data,
                unload_after=unload_after,
                force_mask_region_ids=force_mask_region_ids,
            )
        )

    # ─── Tool 9: unload_models ───

    async def _unload_models_unlocked(
        self,
        categories: Optional[Sequence[str]],
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        if categories is None:
            selected = list(_VALID_UNLOAD_CATEGORIES)
        else:
            if not isinstance(categories, list):
                raise ValueError("categories must be a list of category names or omitted")
            selected = []
            for item in categories:
                token = str(item or "").strip().lower()
                if token not in _VALID_UNLOAD_CATEGORY_SET:
                    raise ValueError(
                        f"Invalid model category {item!r}; expected one of {list(_VALID_UNLOAD_CATEGORIES)}"
                    )
                if token not in selected:
                    selected.append(token)

        unloaded: list[str] = []
        errors: list[str] = []

        async def _drain_cache(module_name: str, cache_attr: str, prefix: str) -> None:
            mod = sys.modules.get(module_name)
            if mod is None:
                return
            cache = getattr(mod, cache_attr, None)
            if not isinstance(cache, dict) or not cache:
                return
            for key in list(cache.keys()):
                model = cache.pop(key, None)
                if model is None:
                    continue
                label = f"{prefix}:{getattr(key, 'value', key)}"
                unload_fn = getattr(model, "unload", None)
                if callable(unload_fn):
                    try:
                        # OfflineTranslator.unload takes optional device; others take no args.
                        sig = inspect.signature(unload_fn)
                        required = [
                            p
                            for p in sig.parameters.values()
                            if p.default is inspect.Parameter.empty
                            and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                        ]
                        res = unload_fn("cuda") if required else unload_fn()
                        if inspect.isawaitable(res):
                            await res
                        unloaded.append(label)
                    except Exception as exc:
                        logger.warning("Failed unloading %s: %s", label, exc)
                        errors.append(f"{label}: {exc}")
                else:
                    unloaded.append(label)

        cache_map = {
            "detection": ("manga_translator.detection", "detector_cache"),
            "ocr": ("manga_translator.ocr", "ocr_cache"),
            "inpainting": ("manga_translator.inpainting", "inpainter_cache"),
            "text_color": ("manga_translator.text_color", "text_color_cache"),
            "upscaling": ("manga_translator.upscaling", "upscaler_cache"),
            "colorization": ("manga_translator.colorization", "colorizer_cache"),
            "translation": ("manga_translator.translators", "translator_cache"),
        }
        for category in selected:
            if category in cache_map:
                mod_name, attr_name = cache_map[category]
                await _drain_cache(mod_name, attr_name, category)
            elif category == "bubble":
                ml_mod = sys.modules.get("manga_translator.utils.mangalens_detector")
                if ml_mod is not None:
                    det = getattr(ml_mod, "_default_detector", None)
                    if det is not None:
                        try:
                            if hasattr(det, "unload_model"):
                                det.unload_model()
                            setattr(ml_mod, "_default_detector", None)
                            unloaded.append("bubble:mangalens")
                        except Exception as exc:
                            logger.warning("Failed unloading bubble detector: %s", exc)
                            setattr(ml_mod, "_default_detector", None)
                            errors.append(f"bubble:mangalens: {exc}")
            elif category == "linebreak":
                lb_mod = sys.modules.get("manga_translator.rendering.chinese_linebreak")
                if lb_mod is not None:
                    lock = getattr(lb_mod, "_load_lock", None)
                    try:
                        if lock is not None:
                            lock.acquire()
                        had_tok = getattr(lb_mod, "_tokenizer", None) is not None
                        had_par = getattr(lb_mod, "_parser", None) is not None
                        if had_tok:
                            setattr(lb_mod, "_tokenizer", None)
                            unloaded.append("linebreak:hanlp_tokenizer")
                        if had_par:
                            setattr(lb_mod, "_parser", None)
                            unloaded.append("linebreak:hanlp_parser")
                    except Exception as exc:
                        logger.warning("Failed unloading chinese_linebreak models: %s", exc)
                        errors.append(f"linebreak:hanlp: {exc}")
                    finally:
                        if lock is not None:
                            try:
                                lock.release()
                            except Exception:
                                pass

        gc.collect()
        cuda_cleared = False
        mps_cleared = False
        torch_mod = sys.modules.get("torch")
        if torch_mod is not None:
            try:
                if torch_mod.cuda.is_available():
                    torch_mod.cuda.synchronize()
                    if not getattr(getattr(torch_mod, "version", None), "hip", None):
                        try:
                            cufft_cache = getattr(getattr(torch_mod.backends, "cuda", None), "cufft_plan_cache", None)
                            if cufft_cache is not None and hasattr(cufft_cache, "clear"):
                                cufft_cache.clear()
                        except Exception:
                            pass
                    torch_mod.cuda.empty_cache()
                    if hasattr(torch_mod.cuda, "ipc_collect"):
                        torch_mod.cuda.ipc_collect()
                    cuda_cleared = True
            except Exception as exc:
                logger.warning("Failed clearing torch CUDA cache: %s", exc)
            try:
                mps_backend = getattr(getattr(torch_mod, "backends", None), "mps", None)
                if mps_backend is not None and mps_backend.is_available():
                    mps_mod = getattr(torch_mod, "mps", None)
                    if mps_mod is not None and hasattr(mps_mod, "empty_cache"):
                        mps_mod.empty_cache()
                        mps_cleared = True
            except Exception as exc:
                logger.warning("Failed clearing torch MPS cache: %s", exc)

        result: Dict[str, Any] = {
            "unloaded": unloaded,
            "unloaded_count": len(unloaded),
            "cuda_cache_cleared": cuda_cleared,
            "mps_cache_cleared": mps_cleared,
            "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
        }
        if errors:
            result["errors"] = errors
        return result

    async def unload_models_async(
        self,
        categories: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        need_render_lock = categories is None or (
            isinstance(categories, list)
            and any(str(c or "").strip().lower() == "linebreak" for c in categories)
        )
        async with self._acquire_pipeline_lock():
            if need_render_lock:
                async with self._acquire_render_lock():
                    return await self._unload_models_unlocked(categories)
            return await self._unload_models_unlocked(categories)

    def unload_models(
        self,
        categories: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        return self._run_async_coro(lambda: self.unload_models_async(categories=categories))

    # ─── Tool 10: manage_glossary ───

    def manage_glossary(
        self,
        action: str,
        name: Optional[str] = None,
        terms: Optional[Sequence[Dict[str, Any]]] = None,
        system_prompt: Optional[str] = None,
        copy_rules_from: Optional[str] = None,
        update_existing: bool = False,
        overwrite_file: bool = False,
        backup: bool = True,
        config_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        from manga_translator.translators.common import (
            _glossary_match_key,
            _merge_auto_glossary_aliases,
        )
        from manga_translator.translators.prompt_loader import load_prompt_file

        act = str(action or "").strip().lower()
        if act not in ("list", "read", "merge", "create"):
            raise ValueError(
                f"Invalid manage_glossary action {action!r}; expected 'list', 'read', 'merge', or 'create'"
            )

        raw_config = self._load_raw_config_dict(config_path)
        active_name = _resolve_active_glossary_name(raw_config)
        dict_dir = _get_glossary_dict_dir()

        if act == "list":
            items: List[Dict[str, Any]] = []
            if os.path.isdir(dict_dir):
                for entry_name in sorted(os.listdir(dict_dir), key=_natural_sort_key):
                    stem, ext = os.path.splitext(entry_name)
                    ext_lower = ext.lower()
                    if ext_lower not in _GLOSSARY_FILE_EXTENSIONS:
                        continue
                    if stem.lower() in _SYSTEM_PROMPT_STEMS:
                        continue
                    full_path = os.path.abspath(os.path.join(dict_dir, entry_name))
                    if os.path.islink(full_path) or not os.path.isfile(full_path):
                        continue
                    loaded = load_prompt_file(full_path)
                    if loaded is None:
                        items.append(
                            {
                                "name": entry_name,
                                "path": full_path,
                                "format": "yaml" if ext_lower in (".yaml", ".yml") else "json",
                                "is_active": bool(active_name and entry_name.casefold() == active_name.casefold()),
                                "parse_error": True,
                            }
                        )
                        continue
                    _, total_terms = _count_glossary_terms(loaded.get("glossary"))
                    items.append(
                        {
                            "name": entry_name,
                            "path": full_path,
                            "format": "yaml" if ext_lower in (".yaml", ".yml") else "json",
                            "is_active": bool(active_name and entry_name.casefold() == active_name.casefold()),
                            "has_system_prompt": bool(str(loaded.get("system_prompt") or "").strip()),
                            "has_translation_rules": bool(
                                isinstance(loaded.get("translation_rules"), list) and loaded["translation_rules"]
                            ),
                            "term_count": total_terms,
                        }
                    )
            return {
                "action": "list",
                "dict_dir": dict_dir,
                "active_glossary": active_name,
                "count": len(items),
                "glossaries": items,
            }

        if act == "read":
            target_name = name if (name is not None and str(name).strip()) else active_name
            if not target_name:
                raise ValueError(
                    "Glossary 'name' is required when config.json has no active glossary in dict/; "
                    "call manage_glossary(action='list') first."
                )
            resolved_name, target_path = _resolve_glossary_file_path(
                target_name, allow_default_ext=False, require_exists=True
            )
            loaded = load_prompt_file(target_path)
            if loaded is None:
                raise ValueError(f"Failed to parse glossary file {resolved_name!r} (invalid YAML/JSON)")
            raw_glossary = loaded.get("glossary") if isinstance(loaded.get("glossary"), dict) else {}
            normalized_glossary: Dict[str, Any] = {cat: [] for cat in _GLOSSARY_CATEGORIES}
            for k, v in raw_glossary.items():
                if isinstance(v, list):
                    normalized_glossary[str(k)] = v
            cat_counts, total_terms = _count_glossary_terms(normalized_glossary)
            res: Dict[str, Any] = {
                "action": "read",
                "name": resolved_name,
                "path": target_path,
                "is_active": bool(active_name and resolved_name.casefold() == active_name.casefold()),
                "system_prompt": str(loaded.get("system_prompt") or ""),
                "glossary": normalized_glossary,
                "category_counts": cat_counts,
                "total_terms": total_terms,
            }
            if isinstance(loaded.get("translation_rules"), list):
                res["translation_rules"] = loaded["translation_rules"]
            return res

        if act == "create":
            if not name or not str(name).strip():
                raise ValueError("Glossary 'name' is required for action='create'")
            overwrite_flag = _parse_bool_arg(overwrite_file, field_name="overwrite_file", default=False)
            resolved_name, target_path = _resolve_glossary_file_path(
                name, allow_default_ext=True, require_exists=False
            )
            normalized_terms: List[Tuple[str, str, List[Dict[str, Any]]]] = []
            if terms is not None:
                if not isinstance(terms, list):
                    raise ValueError("'terms' must be a list of term objects")
                normalized_terms = [_normalize_glossary_merge_term(t) for t in terms]

            data: Dict[str, Any] = {}
            copied_from: Optional[str] = None
            if system_prompt is not None:
                data["system_prompt"] = str(system_prompt)
            else:
                rules_source_name = (
                    copy_rules_from
                    if (copy_rules_from is not None and str(copy_rules_from).strip())
                    else active_name
                )
                if rules_source_name:
                    src_name, src_path = _resolve_glossary_file_path(
                        rules_source_name,
                        allow_default_ext=False,
                        require_exists=bool(copy_rules_from),
                    )
                    if os.path.isfile(src_path):
                        src_loaded = load_prompt_file(src_path)
                        if isinstance(src_loaded, dict):
                            if "system_prompt" in src_loaded and src_loaded.get("system_prompt") is not None:
                                data["system_prompt"] = str(src_loaded["system_prompt"])
                                copied_from = src_name
                            if isinstance(src_loaded.get("translation_rules"), list) and src_loaded["translation_rules"]:
                                data["translation_rules"] = copy.deepcopy(src_loaded["translation_rules"])
                                copied_from = src_name
                if "system_prompt" not in data and "translation_rules" not in data:
                    data["system_prompt"] = ""

            glossary_dict: Dict[str, List[Dict[str, Any]]] = {cat: [] for cat in _GLOSSARY_CATEGORIES}
            for cat, orig, aliases in normalized_terms:
                orig_key = _glossary_match_key(orig)
                if not any(
                    isinstance(e, dict) and _glossary_match_key(e.get("original")) == orig_key
                    for e in glossary_dict[cat]
                ):
                    glossary_dict[cat].append(
                        {"original": orig, "aliases": aliases, "overwrite": False}
                    )
            data["glossary"] = glossary_dict

            with self._json_io_lock:
                if os.path.exists(target_path) and not overwrite_flag:
                    raise FileExistsError(
                        f"Glossary file {resolved_name!r} already exists; pass overwrite_file=true or use action='merge'"
                    )
                _atomic_write_glossary_file(target_path, data, backup=False)

            _, total_terms = _count_glossary_terms(glossary_dict)
            return {
                "action": "create",
                "name": resolved_name,
                "path": target_path,
                "created": True,
                "copied_rules_from": copied_from,
                "has_system_prompt": bool(str(data.get("system_prompt") or "").strip()),
                "has_translation_rules": bool(
                    isinstance(data.get("translation_rules"), list) and data["translation_rules"]
                ),
                "total_terms": total_terms,
            }

        # act == "merge"
        if not isinstance(terms, list) or not terms:
            raise ValueError("action='merge' requires a non-empty 'terms' list")
        update_existing_flag = _parse_bool_arg(
            update_existing, field_name="update_existing", default=False
        )
        backup_flag = _parse_bool_arg(backup, field_name="backup", default=True)
        target_name = name if (name is not None and str(name).strip()) else active_name
        if not target_name:
            raise ValueError(
                "Glossary 'name' is required when config.json has no active glossary in dict/; "
                "call manage_glossary(action='list') or action='create' first."
            )
        resolved_name, target_path = _resolve_glossary_file_path(
            target_name, allow_default_ext=False, require_exists=True
        )
        normalized_terms = [_normalize_glossary_merge_term(t) for t in terms]

        added: List[Dict[str, str]] = []
        updated: List[Dict[str, str]] = []
        skipped: List[Dict[str, str]] = []
        backup_path: Optional[str] = None

        with self._json_io_lock:
            loaded = load_prompt_file(target_path)
            if loaded is None:
                raise ValueError(
                    f"Cannot merge into malformed glossary file {resolved_name!r}; fix YAML/JSON syntax first"
                )
            data = copy.deepcopy(loaded)
            if not isinstance(data.get("glossary"), dict):
                data["glossary"] = {cat: [] for cat in _GLOSSARY_CATEGORIES}
            glossary = data["glossary"]
            for cat in _GLOSSARY_CATEGORIES:
                if not isinstance(glossary.get(cat), list):
                    glossary[cat] = []

            created_this_call: set[Tuple[str, str]] = set()
            for cat, orig, incoming_aliases in normalized_terms:
                orig_key = _glossary_match_key(orig)
                target_entry = next(
                    (
                        entry
                        for entry in glossary[cat]
                        if isinstance(entry, dict)
                        and _glossary_match_key(entry.get("original")) == orig_key
                    ),
                    None,
                )
                if target_entry is None:
                    glossary[cat].append(
                        {"original": orig, "aliases": incoming_aliases, "overwrite": False}
                    )
                    created_this_call.add((cat, orig_key))
                    added.append({"category": cat, "original": orig})
                    continue

                is_same_batch_new = (cat, orig_key) in created_this_call
                can_modify = (
                    is_same_batch_new
                    or bool(target_entry.get("overwrite") is True)
                    or update_existing_flag
                )
                if not can_modify:
                    skipped.append(
                        {"category": cat, "original": orig, "reason": "exists_protected"}
                    )
                    continue

                entry_changed = False
                if update_existing_flag and not isinstance(target_entry.get("aliases"), list) and len(incoming_aliases) == 1:
                    new_tr = incoming_aliases[0]["translations"][0]["text"]
                    if str(target_entry.get("translation") or "").strip() != new_tr:
                        target_entry["translation"] = new_tr
                        entry_changed = True
                else:
                    entry_changed = _merge_auto_glossary_aliases(target_entry, incoming_aliases)
                    if update_existing_flag and isinstance(target_entry.get("aliases"), list):
                        for inc in incoming_aliases:
                            inc_key = _glossary_match_key(inc["original"])
                            inc_text = inc["translations"][0]["text"]
                            for existing_alias in target_entry["aliases"]:
                                if (
                                    isinstance(existing_alias, dict)
                                    and _glossary_match_key(existing_alias.get("original")) == inc_key
                                ):
                                    existing_trs = existing_alias.get("translations")
                                    if isinstance(existing_trs, list) and existing_trs and isinstance(existing_trs[0], dict):
                                        if str(existing_trs[0].get("text") or "").strip() != inc_text:
                                            existing_trs[0]["text"] = inc_text
                                            entry_changed = True
                                    elif not existing_trs:
                                        existing_alias["translations"] = [{"text": inc_text}]
                                        entry_changed = True
                                    break
                if entry_changed and not is_same_batch_new:
                    updated.append({"category": cat, "original": orig})
                elif not entry_changed and not is_same_batch_new:
                    skipped.append({"category": cat, "original": orig, "reason": "unchanged"})

            changed = bool(added or updated)
            if changed:
                backup_path = _atomic_write_glossary_file(target_path, data, backup=backup_flag)
            _, total_terms = _count_glossary_terms(glossary)

        return {
            "action": "merge",
            "name": resolved_name,
            "path": target_path,
            "changed": changed,
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "total_terms": total_terms,
            "backup_path": backup_path,
        }

    # ─── Tool 11: list_fonts ───

    def list_fonts(
        self,
        query: Optional[str] = None,
        config_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List or filter project ``fonts/`` files (excluding OS system fonts) and their Qt ``font_family`` values."""
        raw_config = self._load_raw_config_dict(config_path)
        configured_fonts = _extract_configured_fonts(raw_config)
        fonts_dir = _get_project_fonts_dir()
        query_text = str(query or "").strip()
        query_tokens = [tok.casefold() for tok in query_text.split() if tok]

        candidate_files: List[Tuple[str, str]] = []
        if os.path.isdir(fonts_dir):
            for entry_name in sorted(os.listdir(fonts_dir), key=_natural_sort_key):
                if os.path.splitext(entry_name)[1].lower() not in _PROJECT_FONT_EXTENSIONS:
                    continue
                full_path = os.path.abspath(os.path.join(fonts_dir, entry_name))
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
                candidate_files.append((entry_name, full_path))

        all_fonts: List[Dict[str, Any]] = []
        if candidate_files:
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            from manga_translator.rendering.text_render._fonts import (
                FONT_STYLE_SEPARATOR,
                _ensure_qt_runtime,
                _font_descriptor,
                register_font_file,
            )

            lock_ctx = nullcontext() if _IN_RENDER_LOCK.get() else self._render_lock
            with lock_ctx:
                _ensure_qt_runtime()
                for entry_name, full_path in candidate_files:
                    fams: List[str] = []
                    try:
                        fams = list(register_font_file(full_path))
                    except Exception as exc:
                        logger.warning("Failed to register project font %s: %s", entry_name, exc)
                    descriptor = None
                    try:
                        descriptor = _font_descriptor(full_path)
                    except Exception as exc:
                        logger.warning("Failed to inspect project font %s: %s", entry_name, exc)

                    if descriptor is not None and descriptor.family:
                        qt_value = (
                            f"{descriptor.family}{FONT_STYLE_SEPARATOR}{descriptor.style}"
                            if descriptor.style
                            else descriptor.family
                        )
                    elif fams:
                        qt_value = fams[0]
                    else:
                        continue

                    item: Dict[str, Any] = {
                        "file": entry_name,
                        "font_family": qt_value,
                    }
                    if len(fams) > 1:
                        item["families"] = fams
                    all_fonts.append(item)

        if query_tokens:
            fonts_out = []
            for item in all_fonts:
                haystack = " ".join(
                    [
                        item["file"],
                        item["font_family"],
                        " ".join(item.get("families") or ()),
                    ]
                ).casefold()
                if all(tok in haystack for tok in query_tokens):
                    fonts_out.append(item)
        else:
            fonts_out = all_fonts

        result: Dict[str, Any] = {
            "configured_fonts": configured_fonts,
            "total_fonts": len(all_fonts),
            "count": len(fonts_out),
            "fonts": fonts_out,
        }
        if query_text:
            result["query"] = query_text
        return result


__all__ = [
    "AGENT_TOOL_DEFINITIONS",
    "AgentPageService",
    "MCP_PREVIEWS_SUBDIR",
    "bind_progress_callback",
    "encode_image_preview_base64",
    "get_openai_tool_definitions",
]
