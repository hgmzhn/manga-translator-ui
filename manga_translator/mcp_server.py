"""Standard MCP (Model Context Protocol) stdio server for Manga Translator UI.

Runs with zero extra third-party dependencies using newline-delimited UTF-8
JSON-RPC 2.0 over stdin/stdout, isolating stdout at the OS file-descriptor level
so logs, ``colorama``, ``tqdm``, OpenCV, or Qt can never corrupt protocol frames.

Usage::

    python -m manga_translator.mcp_server
    python -m manga_translator.mcp_server --allowed-roots "D:/manga"
    python -m manga_translator.mcp_server --print-config
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import os
import queue
import sys
import threading
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Sequence, Set, Tuple

# Ordered newest-first for MCP initialize version negotiation.
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

SERVER_NAME = "manga-translator-ui"
MCP_TOOL_COUNT = 11


def get_mcp_tool_count() -> int:
    """Return the exposed MCP tool count without eagerly importing heavy AI modules."""
    mod = sys.modules.get("manga_translator.agent_service")
    defs = getattr(mod, "AGENT_TOOL_DEFINITIONS", None) if mod is not None else None
    return len(defs) if defs is not None else MCP_TOOL_COUNT

SERVER_INSTRUCTIONS = (
    "Manga Translator UI headless tools for inspecting, proofreading, editing, detecting, "
    "inpainting, translating, and re-rendering local manga projects. "
    "WORKFLOW CONFIRMATION RULE: When a user asks to translate a folder without specifying "
    "mode/glossary/SFX preferences, do NOT jump straight into Phase 2 AI tools. First run "
    "0-VRAM discovery with list_pages and manage_glossary(action='list'), then ask ONCE concisely "
    "to confirm: (1) translation engine: Agent-native visual translation (skip_translation=true) "
    "vs MTU built-in translator (skip_translation=false); (2) glossary/prompt in dict/: reuse an "
    "existing file, create a new per-book glossary via manage_glossary(action='create', copy_rules_from=...), "
    "or none (NEVER silently reuse config.json's previous-book active glossary without asking); "
    "(3) SFX & handwritten panting/moans policy (recommended default: skip pure SFX and pure handwritten "
    "panting/moans even inside bubbles—delete their boxes to keep the original art for optional manual "
    "desktop editing—and translate only meaningful dialogue/side notes; or keep major SFX; or translate all) "
    "and scope (pilot the first 2-3 pages to confirm style/typesetting first, or run the whole book). "
    "Skip asking if the user already stated these choices explicitly. "
    "Phase 1 (0 GPU VRAM): list_pages, get_book_texts, inspect_page (numbered #0, #1, ... overlay "
    "and crop_region_id/crop_bbox zoom for small text or overflow), edit_regions (atomic lossless edits), "
    "rerender_page (fast Qt offscreen render; persists layout/replacements when auto_scale_font or "
    "apply_text_replacements is true; always check returned 'missing_fonts'/'warnings' and alert the "
    "user immediately if a configured font fell back), manage_glossary (list/read/create/merge dict/ files), "
    "list_fonts (project fonts/ only—do NOT call proactively during normal translation/QA; stick to "
    "configured_fonts unless the user explicitly asks to browse fonts or switch specific text to another font, "
    "and prefer passing query='...' when a font/style keyword is mentioned). "
    "Phase 2 (AI pipeline): run_detect (batch 8-12 pages per call on high-res chapters to avoid "
    "client timeouts) -> two-way box review with inspect_page/edit_regions "
    "(BOTH delete false positives/unwanted SFX AND scan every panel for missed dialogue with actual meaning, "
    "truncated edge boxes, and missed meaningful handwritten lines to add/expand via edit_regions; "
    "judge by MEANING rather than bubble borders—when pruning SFX, also DELETE via edit_regions any "
    "residual pure panting/moaning/SFX bubbles such as はぁ/はーっ/はふっ/んっ/んぎゅっ and NEVER back-fill "
    "filtered sibling SFX bubbles just to match a stray detection; for complex/high-risk hand-drawn SFX, "
    "or handwritten text straddling bubble outlines, dashed bubble borders, complex speedlines, or "
    "characters/faces, prefer tightening the box to clean printed text or deleting the box rather than "
    "risking destructive inpainting so the original art stays intact for manual desktop editing; on dense "
    "text pages such as copyright/credits/TOC also inspect "
    "the raw source image alongside the numbered overlay so tight lines are never missed) -> "
    "run_translate_from_boxes (batch 8-12 pages per call; note: re-sorts region_id indices into reading "
    "order, so always read fresh region_ids via get_book_texts/inspect_page afterward before calling edit_regions): "
    "(A) MTU built-in translator: skip_translation=false runs full OCR/color/translate/inpaint/render, "
    "then visually review and polish with inspect_page/edit_regions/rerender_page; "
    "(B) Agent-native visual translation: skip_translation=true runs local OCR/color/mask/inpaint only "
    "(marking non-empty pages as status='inpainted' until translated) -> "
    "follow confirmed glossary/system_prompt rules via manage_glossary(action='read') -> write ONLY "
    "'translation' via edit_regions without overriding native alignment/font_size/font_family (inserting "
    "'\\n' guided by estimated_line_count when render_hints.disable_auto_wrap=true) -> rerender_page "
    "(prefer batch image_paths=[...] for multi-page books to return a compact 'issue_pages' summary) with "
    "auto_scale_font=true and apply_text_replacements=true (check 'rewrapped_regions', 'missing_glyphs', "
    "'overlapping_regions', and 'low_contrast_regions' in the response; when forcing single-line afterward, "
    "pass unwrapped 'translation' with 'font_size') -> "
    "visually inspect rendered pages (fixing color "
    "inversions/overlaps/missing fonts; when configured_fonts.outside_bubble_font_family is set, fix "
    "obvious bubble_mask misses such as spiky/burst dialogue bubbles mistakenly given the outside-bubble "
    "font by switching them to configured_fonts.font_family, and for non-bubble printed text like "
    "narration boxes/profiles/afterword/colophon choose consistently between configured_fonts.font_family "
    "and configured_fonts.outside_bubble_font_family based on the original strokes and user preference; "
    "on structured non-bubble layout pages such as "
    "colophon/copyright/afterword/TOC/character profiles, merge consecutive same-column paragraphs "
    "into ONE alignment='left' box using '\\n\\u3000\\n' blank-line spacers (since bare '\\n\\n' empty "
    "lines are collapsed by the renderer) or separate boxes so left edges and font size stay pixel-aligned "
    "instead of center-anchored zigzags, and unify 'font_size'/'font_family' across same-tier profile "
    "fields before rerendering with auto_scale_font=false) -> proactively save established names/terms via "
    "manage_glossary(action='create'/'merge') when a book glossary is active (NEVER merge book-specific "
    "terms into a generic/empty template like prompt_example*; create a dedicated per-book glossary with "
    "copy_rules_from instead). "
    "Use re_inpaint_page after box edits on already-inpainted pages (pass force_mask_region_ids=[...] "
    "when an expanded or manually added box still leaves faint stroke remnants), and unload_models when finished. "
    "FINAL SUMMARY RULE: When reporting completion, always explicitly state without waiting to be asked: "
    "(1) translation source (Agent-native skip_translation=true with 0 external API vs MTU built-in "
    "skip_translation=false), (2) which dict/ prompt/glossary was used and whether new terms were "
    "created/merged (or why none were written), (3) boxes deleted/added, any skipped complex SFX/handwritten "
    "art left intact for manual desktop editing, visual fixes, and any "
    "missing_fonts/warnings, and (4) output folder path and VRAM unload status."
)

# JSON-RPC 2.0 standard error codes
ERR_PARSE_ERROR = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL_ERROR = -32603

_MCP_LOG_LEVEL_MAP: Dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "NOTICE": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "ALERT": logging.CRITICAL,
    "EMERGENCY": logging.CRITICAL,
}

logger = logging.getLogger("manga_translator.mcp_server")


def _read_project_version() -> str:
    version_file = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "packaging", "VERSION")
    )
    try:
        with open(version_file, "r", encoding="utf-8") as handle:
            text = handle.read().strip()
            if text:
                return text
    except OSError:
        pass
    return "0.0.0"


def _is_valid_request_id(req_id: Any) -> bool:
    """MCP forbids null/bool/container request IDs (must be str or int)."""
    return isinstance(req_id, (str, int)) and not isinstance(req_id, bool)


def _request_id_key(req_id: Any) -> Optional[Tuple[type, Any]]:
    """Type-preserving lookup key so ``1`` and ``'1'`` never collide."""
    if not _is_valid_request_id(req_id):
        return None
    return (type(req_id), req_id)


def _jsonrpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Optional[Any] = None,
) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [
        ValueError,
        TypeError,
        OverflowError,
        FileNotFoundError,
        PermissionError,
        RuntimeError,
        OSError,
    ]
    try:
        import cv2

        types.append(cv2.error)
    except Exception:
        pass
    try:
        from PIL import Image

        types.append(Image.DecompressionBombError)
    except Exception:
        pass
    return tuple(types)


class MangaTranslatorMcpServer:
    """Pure protocol handler for MCP JSON-RPC 2.0 requests backed by ``AgentPageService``."""

    def __init__(
        self,
        service: Any,
        *,
        version: Optional[str] = None,
        max_inline_image_side: int = 1280,
    ) -> None:
        self.service = service
        self.version = version or _read_project_version()
        self.max_inline_image_side = int(max_inline_image_side)
        self.initialized = False
        self.negotiated_protocol_version: Optional[str] = None
        self._known_tool_names: Optional[Set[str]] = None
        self._write_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._active_cancels: Dict[Tuple[type, Any], List[threading.Event]] = {}
        self._busy_in_tool = threading.Event()
        self._last_reader_exited = True

    def _register_cancel_event(
        self,
        req_id: Any,
        cancel_event: threading.Event,
    ) -> Optional[Tuple[type, Any]]:
        key = _request_id_key(req_id)
        if key is None:
            return None
        with self._cancel_lock:
            self._active_cancels.setdefault(key, []).append(cancel_event)
        return key

    def _unregister_cancel_event(
        self,
        key: Optional[Tuple[type, Any]],
        cancel_event: threading.Event,
    ) -> None:
        if key is None:
            return
        with self._cancel_lock:
            events = self._active_cancels.get(key)
            if not events:
                return
            remaining = [ev for ev in events if ev is not cancel_event]
            if remaining:
                self._active_cancels[key] = remaining
            else:
                self._active_cancels.pop(key, None)

    def cancel_request(self, req_id: Any, *, reason: Optional[str] = None) -> bool:
        """Signal cooperative cancellation for an in-flight or queued request ID."""
        key = _request_id_key(req_id)
        if key is None:
            return False
        with self._cancel_lock:
            events = list(self._active_cancels.get(key, ()))
        for ev in events:
            ev.set()
        if events:
            logger.info(
                "Signalled cancellation for MCP request id=%r (reason=%r)",
                req_id,
                reason,
            )
            return True
        logger.debug(
            "Ignored cancellation for unknown or completed MCP request id=%r (reason=%r)",
            req_id,
            reason,
        )
        return False

    def cancel_all_requests(self, *, reason: Optional[str] = None) -> int:
        """Signal cancellation for every currently active or queued request."""
        with self._cancel_lock:
            all_events = [ev for bucket in self._active_cancels.values() for ev in bucket]
        for ev in all_events:
            ev.set()
        if all_events:
            logger.info(
                "Signalled cancellation for %d active MCP request(s) (reason=%r)",
                len(all_events),
                reason,
            )
        return len(all_events)

    def handle_message(
        self,
        message: Any,
        *,
        emit_notification: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[Dict[str, Any]]:
        """Process one decoded JSON-RPC message.

        Returns a JSON-RPC response dict for requests and malformed messages,
        or ``None`` for valid notifications and cancelled requests.
        """
        if not isinstance(message, dict):
            return _jsonrpc_error(None, ERR_INVALID_REQUEST, "JSON-RPC message must be an object")

        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params")

        if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            safe_id = req_id if (has_id and _is_valid_request_id(req_id)) else None
            return _jsonrpc_error(safe_id, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

        # Valid notifications carry no "id" and MUST NOT receive a response.
        if not has_id:
            self._handle_notification(method, params)
            return None

        if not _is_valid_request_id(req_id):
            return _jsonrpc_error(
                None,
                ERR_INVALID_REQUEST,
                "JSON-RPC request 'id' must be a non-null string or integer",
            )

        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "params must be an object")
        params_dict: Dict[str, Any] = params or {}

        try:
            if method == "initialize":
                return _jsonrpc_result(req_id, self._handle_initialize(params_dict))
            if method == "ping":
                return _jsonrpc_result(req_id, {})
            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": self.service.tool_definitions()})
            if method == "tools/call":
                own_registration = cancel_event is None
                effective_cancel = cancel_event if cancel_event is not None else threading.Event()
                cancel_key = (
                    self._register_cancel_event(req_id, effective_cancel)
                    if own_registration
                    else None
                )
                try:
                    return self._handle_tools_call(
                        req_id,
                        params_dict,
                        emit_notification=emit_notification,
                        cancel_event=effective_cancel,
                    )
                finally:
                    if own_registration:
                        self._unregister_cancel_event(cancel_key, effective_cancel)
            if method == "resources/list":
                return _jsonrpc_result(req_id, {"resources": []})
            if method == "resources/templates/list":
                return _jsonrpc_result(req_id, {"resourceTemplates": []})
            if method == "prompts/list":
                return _jsonrpc_result(req_id, {"prompts": []})
            if method == "logging/setLevel":
                return self._handle_set_log_level(req_id, params_dict)
            return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")
        except Exception as exc:
            logger.exception("Unhandled error handling MCP method %s", method)
            return _jsonrpc_error(req_id, ERR_INTERNAL_ERROR, str(exc))

    def _handle_notification(self, method: str, params: Any) -> None:
        if method == "notifications/initialized":
            self.initialized = True
            logger.info("MCP client initialized (protocol=%s)", self.negotiated_protocol_version)
        elif method == "notifications/cancelled":
            req_id = params.get("requestId") if isinstance(params, dict) else None
            reason = params.get("reason") if isinstance(params, dict) else None
            if req_id is not None:
                self.cancel_request(
                    req_id,
                    reason=reason if isinstance(reason, str) else None,
                )
            else:
                logger.debug("MCP client sent cancellation notification without requestId: %s", params)

    def _handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = requested
        else:
            negotiated = SUPPORTED_PROTOCOL_VERSIONS[0]
        self.negotiated_protocol_version = negotiated
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "logging": {},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": self.version,
            },
            "instructions": SERVER_INSTRUCTIONS,
        }

    def _handle_set_log_level(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        raw_level = params.get("level")
        if not isinstance(raw_level, str) or not raw_level.strip():
            return _jsonrpc_error(
                req_id, ERR_INVALID_PARAMS, "logging/setLevel requires string 'level'"
            )
        level = _MCP_LOG_LEVEL_MAP.get(raw_level.strip().upper())
        if level is None:
            return _jsonrpc_error(
                req_id,
                ERR_INVALID_PARAMS,
                f"Invalid log level: {raw_level!r}",
            )
        for logger_name in ("", "manga_translator", "manga-translator"):
            logging.getLogger(logger_name).setLevel(level)
        return _jsonrpc_result(req_id, {})

    def _handle_tools_call(
        self,
        req_id: Any,
        params: Dict[str, Any],
        *,
        emit_notification: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[Dict[str, Any]]:
        if cancel_event is not None and cancel_event.is_set():
            logger.info("Skipping MCP tools/call (id=%r): cancelled before start", req_id)
            return None

        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "tools/call requires string 'name'")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "tools/call 'arguments' must be an object")

        if self._known_tool_names is None:
            self._known_tool_names = {tool["name"] for tool in self.service.tool_definitions()}
        if tool_name not in self._known_tool_names:
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, f"Unknown tool: {tool_name}")

        meta = params.get("_meta")
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        progress_cb: Optional[Callable[[float, Optional[float], Optional[str]], None]] = None
        if emit_notification is not None and _is_valid_request_id(progress_token):
            def _progress_cb(
                progress: float,
                total: Optional[float] = None,
                message: Optional[str] = None,
            ) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    return
                notif_params: Dict[str, Any] = {
                    "progressToken": progress_token,
                    "progress": progress,
                }
                if total is not None:
                    notif_params["total"] = total
                if message:
                    notif_params["message"] = str(message)
                emit_notification(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": notif_params,
                    }
                )

            progress_cb = _progress_cb

        from manga_translator.agent_service import bind_cancel_event, bind_progress_callback

        self._busy_in_tool.set()
        try:
            with bind_progress_callback(progress_cb), bind_cancel_event(cancel_event):
                raw_result = self.service.call_tool(tool_name, arguments)
        except asyncio.CancelledError as exc:
            if cancel_event is not None and cancel_event.is_set():
                logger.info("MCP tool call %s (id=%r) stopped after cancellation", tool_name, req_id)
                return None
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Error ({type(exc).__name__}): {exc or 'Operation cancelled'}",
                        }
                    ],
                    "isError": True,
                },
            )
        except _tool_error_types() as exc:
            if cancel_event is not None and cancel_event.is_set():
                logger.info("Suppressing error response for cancelled MCP tool %s (id=%r)", tool_name, req_id)
                return None
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Error ({type(exc).__name__}): {exc}",
                        }
                    ],
                    "isError": True,
                },
            )
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                logger.info(
                    "Suppressing unhandled error for cancelled MCP tool %s (id=%r): %s",
                    tool_name,
                    req_id,
                    exc,
                )
                return None
            raise
        finally:
            self._busy_in_tool.clear()

        if cancel_event is not None and cancel_event.is_set():
            logger.info("Suppressing completed response for cancelled MCP tool %s (id=%r)", tool_name, req_id)
            return None

        payload = dict(raw_result) if isinstance(raw_result, dict) else {"result": raw_result}
        image_paths = payload.pop("_mcp_image_paths", None)

        content: List[Dict[str, Any]] = [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
            }
        ]

        if isinstance(image_paths, list) and image_paths:
            from manga_translator.agent_service import encode_image_preview_base64

            for img_path in image_paths:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if not isinstance(img_path, str) or not os.path.isfile(img_path):
                    continue
                try:
                    encoded = encode_image_preview_base64(
                        img_path, max_side=self.max_inline_image_side
                    )
                    content.append(
                        {
                            "type": "image",
                            "data": encoded["data_base64"],
                            "mimeType": encoded["mime_type"],
                        }
                    )
                except Exception as exc:
                    logger.warning("Failed to encode inline MCP image %s: %s", img_path, exc)

        if cancel_event is not None and cancel_event.is_set():
            return None

        return _jsonrpc_result(req_id, {"content": content, "isError": False})

    @staticmethod
    def _is_closed_pipe_error(exc: BaseException) -> bool:
        if isinstance(exc, BrokenPipeError):
            return True
        if isinstance(exc, OSError):
            if exc.errno in (errno.EPIPE, errno.EINVAL):
                return True
            if getattr(exc, "winerror", None) in (109, 232):
                return True
        return False

    def serve_streams(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        """Read newline-delimited UTF-8 JSON-RPC messages from ``in_stream`` and write responses to ``out_stream``.

        A dedicated daemon reader thread parses incoming lines so ``notifications/cancelled``
        (and ``ping`` probes while a long tool is running) take effect immediately without
        moving Qt offscreen rendering off the main thread.
        """
        msg_queue: "queue.Queue[Tuple[str, Any, Optional[threading.Event], Optional[Tuple[type, Any]]]]" = (
            queue.Queue()
        )
        write_broken = threading.Event()
        stop_reader = threading.Event()
        saw_eof = threading.Event()
        queued_cancels: Dict[int, Tuple[Optional[Tuple[type, Any]], threading.Event]] = {}
        queued_cancels_lock = threading.Lock()

        def _write_frame_safe(payload: Dict[str, Any]) -> bool:
            try:
                self._write_frame(out_stream, payload)
                return True
            except OSError as write_exc:
                if self._is_closed_pipe_error(write_exc):
                    write_broken.set()
                    self.cancel_all_requests(reason="stdout pipe closed")
                    return False
                raise

        def _reader_loop() -> None:
            try:
                while not write_broken.is_set() and not stop_reader.is_set():
                    try:
                        raw_line = in_stream.readline()
                    except OSError as exc:
                        if self._is_closed_pipe_error(exc):
                            break
                        msg_queue.put(("error", exc, None, None))
                        return
                    if not raw_line or write_broken.is_set() or stop_reader.is_set():
                        break
                    line_bytes = raw_line.strip()
                    if not line_bytes:
                        continue
                    try:
                        text = line_bytes.decode("utf-8-sig")
                        message = json.loads(text)
                    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
                        msg_queue.put(("parse_error", exc, None, None))
                        continue

                    if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                        method = message.get("method")
                        has_id = "id" in message
                        if not has_id and method == "notifications/cancelled":
                            self._handle_notification(method, message.get("params"))
                            continue
                        if (
                            has_id
                            and method == "ping"
                            and self._busy_in_tool.is_set()
                            and _is_valid_request_id(message.get("id"))
                            and (
                                message.get("params") is None
                                or isinstance(message.get("params"), dict)
                            )
                        ):
                            try:
                                if not _write_frame_safe(_jsonrpc_result(message["id"], {})):
                                    break
                            except BaseException as exc:
                                msg_queue.put(("error", exc, None, None))
                                return
                            continue
                        if (
                            has_id
                            and method == "tools/call"
                            and _is_valid_request_id(message.get("id"))
                        ):
                            cancel_ev = threading.Event()
                            cancel_key = self._register_cancel_event(message["id"], cancel_ev)
                            with queued_cancels_lock:
                                queued_cancels[id(cancel_ev)] = (cancel_key, cancel_ev)
                            msg_queue.put(("message", message, cancel_ev, cancel_key))
                            continue

                    msg_queue.put(("message", message, None, None))
            except BaseException as exc:
                msg_queue.put(("error", exc, None, None))
                return
            finally:
                saw_eof.set()
                msg_queue.put(("eof", None, None, None))

        self._last_reader_exited = False
        reader = threading.Thread(target=_reader_loop, name="mcp-stdin-reader", daemon=True)
        reader.start()

        try:
            while not write_broken.is_set():
                kind, payload, cancel_ev, cancel_key = msg_queue.get()
                if kind == "eof":
                    break
                if kind == "error":
                    raise payload
                if kind == "parse_error":
                    if not _write_frame_safe(
                        _jsonrpc_error(None, ERR_PARSE_ERROR, f"Parse error: {payload}")
                    ):
                        break
                    continue

                def _emit_stream_notification(notif: Dict[str, Any]) -> None:
                    try:
                        self._write_frame(out_stream, notif)
                    except OSError as notify_exc:
                        if self._is_closed_pipe_error(notify_exc):
                            write_broken.set()
                            if cancel_ev is not None:
                                cancel_ev.set()
                            self.cancel_all_requests(reason="stdout pipe closed during notification")
                        else:
                            logger.debug("Failed writing MCP notification frame: %s", notify_exc)

                try:
                    response = self.handle_message(
                        payload,
                        emit_notification=_emit_stream_notification,
                        cancel_event=cancel_ev,
                    )
                finally:
                    if cancel_ev is not None:
                        self._unregister_cancel_event(cancel_key, cancel_ev)
                        with queued_cancels_lock:
                            queued_cancels.pop(id(cancel_ev), None)

                if response is not None:
                    if not _write_frame_safe(response):
                        break
            return 0
        finally:
            stop_reader.set()
            if write_broken.is_set() or not saw_eof.is_set():
                self.cancel_all_requests(reason="stream loop exiting")
            with queued_cancels_lock:
                remaining = list(queued_cancels.values())
                queued_cancels.clear()
            for q_key, q_ev in remaining:
                self._unregister_cancel_event(q_key, q_ev)
            if saw_eof.is_set():
                reader.join(timeout=2.0)
            self._last_reader_exited = not reader.is_alive()

    def _write_frame(self, out_stream: BinaryIO, payload: Dict[str, Any]) -> None:
        encoded = (
            json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with self._write_lock:
            out_stream.write(encoded)
            out_stream.flush()


def _normalize_stdio_python_executable(executable: str) -> str:
    """Prefer console ``python.exe`` over GUI ``pythonw.exe`` on Windows (stdio requires console handles)."""
    if not executable:
        return executable
    base = os.path.basename(executable).lower()
    if base == "pythonw.exe":
        sibling = os.path.join(os.path.dirname(executable), "python.exe")
        if os.path.isfile(sibling):
            return sibling
    return executable


def _clean_path_input(value: str) -> str:
    return str(value or "").strip().strip('"').strip("'").strip()


def build_client_config_snippet(
    *,
    allowed_roots: Optional[Sequence[str]] = None,
    config_path: Optional[str] = None,
    output_dir: Optional[str] = None,
    python_executable: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a ready-to-paste ``mcpServers`` JSON snippet for external MCP clients."""
    repo_root = (
        os.path.abspath(_clean_path_input(cwd))
        if cwd
        else os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    )
    raw_cmd = _clean_path_input(python_executable) if python_executable else sys.executable
    if raw_cmd and (os.path.isabs(raw_cmd) or os.sep in raw_cmd or "/" in raw_cmd):
        command = _normalize_stdio_python_executable(os.path.abspath(raw_cmd))
    else:
        command = raw_cmd or "python"

    args = ["-m", "manga_translator.mcp_server"]
    if allowed_roots:
        cleaned_roots = [
            os.path.abspath(_clean_path_input(r))
            for r in allowed_roots
            if _clean_path_input(r)
        ]
        if cleaned_roots:
            args.append("--allowed-roots")
            args.extend(cleaned_roots)
    if config_path and _clean_path_input(config_path):
        args.extend(["--config", os.path.abspath(_clean_path_input(config_path))])
    if output_dir and _clean_path_input(output_dir):
        args.extend(["--output-dir", os.path.abspath(_clean_path_input(output_dir))])
    return {
        "mcpServers": {
            SERVER_NAME: {
                "command": command,
                "args": args,
                "cwd": repo_root,
                "env": {
                    "PYTHONPATH": repo_root,
                    "MANGA_TRANSLATOR_ENV_PATH": os.path.join(repo_root, ".env"),
                    "PYTHONUTF8": "1",
                },
            }
        }
    }


def build_ai_install_prompt(
    *,
    allowed_roots: Optional[Sequence[str]] = None,
    config_path: Optional[str] = None,
    output_dir: Optional[str] = None,
    python_executable: Optional[str] = None,
    cwd: Optional[str] = None,
    language: str = "zh",
) -> str:
    """Build a ready-to-paste setup prompt wrapping the MCP config for AI agents."""
    snippet = build_client_config_snippet(
        allowed_roots=allowed_roots,
        config_path=config_path,
        output_dir=output_dir,
        python_executable=python_executable,
        cwd=cwd,
    )
    config_json = json.dumps(snippet, ensure_ascii=False, indent=2)
    tool_count = get_mcp_tool_count()
    lang = str(language or "zh").strip().lower()
    if lang.startswith("zh"):
        return (
            "请帮我把下面的 Manga Translator UI MCP 服务器配置合并安装到当前客户端的 MCP 配置文件中"
            "（保留我已有的其他 MCP 服务器，不要覆盖；如果当前客户端使用 TOML 或其他顶层键名格式如 servers，请自动转换）。\n"
            f"配置完成后，请告诉我如何刷新或重启以使之生效，以及如何确认它的 {tool_count} 个工具已成功加载：\n\n"
            f"```json\n{config_json}\n```"
        )
    return (
        "Please merge the following Manga Translator UI MCP server configuration into this client's "
        "MCP config file (keep my existing MCP servers intact; convert automatically if this client "
        "uses TOML or a different top-level key such as 'servers').\n"
        f"After saving, tell me how to refresh/restart so it takes effect and how to verify all {tool_count} tools are loaded:\n\n"
        f"```json\n{config_json}\n```"
    )


def _configure_stderr_logging(level_name: str) -> None:
    level = getattr(logging, str(level_name or "WARNING").upper(), logging.WARNING)
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - [%(name)s] - %(message)s")
    )
    root_logger.addHandler(handler)
    root_logger.setLevel(level)
    logging.getLogger("manga-translator").setLevel(level)
    logging.getLogger("manga_translator").setLevel(level)


def _isolate_protocol_stdin() -> BinaryIO:
    """Duplicate fd 0 for clean MCP protocol input and redirect fd 0 to ``os.devnull``.

    On Windows, ``serve_streams()`` keeps a daemon reader thread blocked in synchronous
    ``ReadFile`` on the MCP stdin pipe. If that pipe remains on fd 0 / ``STD_INPUT_HANDLE``,
    its kernel file-object lock deadlocks native DLL constructors (such as ``scipy`` /
    ``libgfortran`` / OpenBLAS ``DllMain``) that probe stdin under the Windows loader lock.
    Isolating protocol input onto a duplicated fd and pointing fd 0 to ``os.devnull``
    prevents both that deadlock and accidental stdin reads by libraries or child processes.
    """
    try:
        raw_stdin = sys.__stdin__ if sys.__stdin__ is not None else sys.stdin
        if raw_stdin is None:
            raise OSError("stdin is unavailable")
        stdin_fd = raw_stdin.fileno()
        protocol_fd = os.dup(stdin_fd)
        try:
            devnull_fd = os.open(os.devnull, os.O_RDONLY)
            try:
                os.dup2(devnull_fd, stdin_fd)
            finally:
                os.close(devnull_fd)
        except Exception:
            try:
                os.close(protocol_fd)
            except OSError:
                pass
            raise
        return os.fdopen(protocol_fd, "rb")
    except Exception:
        return getattr(sys.stdin, "buffer", sys.stdin)  # type: ignore[return-value]


def _isolate_protocol_stdout() -> BinaryIO:
    """Duplicate fd 1 for clean MCP protocol output and redirect fd 1 + sys.stdout to stderr."""
    # Deinit colorama if manga_translator.__init__ wrapped sys.stdout before main() ran.
    colorama_mod = sys.modules.get("colorama")
    if colorama_mod is not None and hasattr(colorama_mod, "deinit"):
        try:
            colorama_mod.deinit()
        except Exception:
            pass
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        raw_stdout = sys.__stdout__ if sys.__stdout__ is not None else sys.stdout
        raw_stderr = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr
        stdout_fd = raw_stdout.fileno()
        stderr_fd = raw_stderr.fileno()
        protocol_fd = os.dup(stdout_fd)
        os.dup2(stderr_fd, stdout_fd)
        sys.stdout = sys.stderr
        return os.fdopen(protocol_fd, "wb", buffering=0)
    except Exception:
        out_bin = getattr(sys.stdout, "buffer", sys.stdout)
        sys.stdout = sys.stderr
        return out_bin  # type: ignore[return-value]


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m manga_translator.mcp_server",
        description="Run the Manga Translator UI MCP stdio server.",
    )
    parser.add_argument(
        "--allowed-roots",
        nargs="+",
        default=None,
        help="Restrict file access to these root directories (also via MTU_MCP_ALLOWED_ROOTS).",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Default Manga Translator UI config JSON path (also via MTU_MCP_CONFIG_PATH).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Default output directory for rendered images (also via MTU_MCP_OUTPUT_DIR).",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Stderr logging verbosity (default: WARNING).",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="Print a ready-to-paste MCP client configuration JSON snippet and exit.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.print_config:
        snippet = build_client_config_snippet(
            allowed_roots=args.allowed_roots,
            config_path=args.config,
            output_dir=args.output_dir,
        )
        encoded = (json.dumps(snippet, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        out_buf = getattr(sys.stdout, "buffer", None)
        if out_buf is not None:
            out_buf.write(encoded)
            out_buf.flush()
        else:
            sys.stdout.write(encoded.decode("utf-8"))
            sys.stdout.flush()
        return 0

    # Isolate stdio and match desktop_qt_ui/main.py runtime env defaults BEFORE importing agent_service / torch / Qt.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_IMAGEIO_MAXALLOC", "1024")
    os.environ.setdefault("TQDM_DISABLE", "1")
    os.environ.setdefault("PYTORCH_ALLOC_CONF", "expandable_segments:True")
    os.environ.setdefault("TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL", "1")
    os.environ.setdefault("MIOPEN_FIND_MODE", "FAST")
    os.environ.setdefault("MIOPEN_LOG_LEVEL", "3")
    raw_stdin_fallback = getattr(sys.stdin, "buffer", sys.stdin)
    protocol_in = _isolate_protocol_stdin()
    protocol_out = _isolate_protocol_stdout()
    _configure_stderr_logging(args.log_level)

    # Preload torch BEFORE agent_service/PyQt6 (required on Windows to prevent WinError 1114 in c10.dll).
    try:
        import torch  # noqa: F401
    except ImportError:
        pass

    from manga_translator.agent_service import AgentPageService

    service = AgentPageService.from_env(
        allowed_roots=args.allowed_roots,
        default_config_path=args.config,
        default_output_dir=args.output_dir,
    )
    server = MangaTranslatorMcpServer(service)
    try:
        return server.serve_streams(protocol_in, protocol_out)
    except KeyboardInterrupt:
        return 0
    finally:
        # Only close protocol_in if the daemon stdin reader exited; closing an active
        # blocking ReadFile fd on Windows would stall process shutdown.
        if (
            server._last_reader_exited
            and protocol_in is not None
            and protocol_in is not raw_stdin_fallback
        ):
            try:
                protocol_in.close()
            except Exception:
                pass
        try:
            protocol_out.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
