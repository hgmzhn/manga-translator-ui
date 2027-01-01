"""Tests for headless AgentPageService and zero-dependency MCP stdio server."""

from __future__ import annotations

import _bootstrap  # noqa: F401, I001

import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

ROOT = _bootstrap.ROOT
# Initialize QApplication (after _bootstrap preloads torch and sets QT_QPA_PLATFORM=offscreen)
# before any offscreen rerender creates a bare QGuiApplication.
_QT_APP = QApplication.instance() or QApplication([])

from manga_translator.agent_service import (  # noqa: E402
    AGENT_TOOL_DEFINITIONS,
    AgentPageService,
    encode_image_preview_base64,
    get_openai_tool_definitions,
)
from manga_translator.mcp_server import (  # noqa: E402
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE_ERROR,
    MangaTranslatorMcpServer,
    build_client_config_snippet,
)
from manga_translator.utils.path_manager import (  # noqa: E402
    get_inpainted_path,
    get_json_path,
)


def _make_png(path: Path, size=(320, 420), color=(240, 240, 240), mode="RGB") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new(mode, size, color)
    img.save(path, format="PNG")
    img.close()
    return path


def _make_b64_mask(height: int, width: int, rect=(40, 40, 140, 180)) -> str:
    mask = np.zeros((height, width), dtype=np.uint8)
    x1, y1, x2, y2 = rect
    mask[y1:y2, x1:x2] = 255
    ok, buf = cv2.imencode(".png", mask)
    assert ok
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _make_b64_rgba_overlay(height: int, width: int, rect=(10, 10, 40, 40), rgba=(255, 0, 0, 255)) -> str:
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    x1, y1, x2, y2 = rect
    arr[y1:y2, x1:x2] = rgba
    bgra = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGRA)
    ok, buf = cv2.imencode(".png", bgra)
    assert ok
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _make_region(
    *,
    x1=40.0,
    y1=40.0,
    x2=140.0,
    y2=180.0,
    text="原文",
    translation="你好[BR]世界",
    font_size=22,
    direction="v",
    fg_colors=None,
    bg_colors=None,
    extra=None,
) -> dict:
    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    region = {
        "lines": [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]],
        "center": [cx, cy],
        "minX": x1,
        "minY": y1,
        "texts": [text],
        "text": text,
        "translation": translation,
        "translation_raw": translation,
        "angle": 0,
        "font_size": font_size,
        "fg_colors": fg_colors if fg_colors is not None else [10, 10, 10],
        "bg_colors": bg_colors if bg_colors is not None else [255, 255, 255],
        "direction": direction,
        "alignment": "center",
        "target_lang": "CHS",
        "source_lang": "ja",
        "line_spacing": 1.0,
        "letter_spacing": 1.0,
        "stroke_width": 0.07,
        "prob": 0.98,
        "font_family": "",
    }
    if extra:
        region.update(extra)
    return region


def _write_page_json(
    image_path: Path,
    regions: list[dict],
    *,
    indent: int = 4,
    extra_page_fields: dict | None = None,
) -> Path:
    json_path = Path(get_json_path(str(image_path), create_dir=True))
    page = {
        "regions": regions,
        "original_width": 320,
        "original_height": 420,
        "mask_raw": _make_b64_mask(420, 320),
        "mask_is_refined": True,
    }
    if extra_page_fields:
        page.update(extra_page_fields)
    payload = {os.path.abspath(str(image_path)): page}
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=indent),
        encoding="utf-8",
    )
    return json_path


# ─── list_pages & get_book_texts ───


def test_list_pages_natural_sort_status_and_translation_map(tmp_path: Path):
    book_dir = tmp_path / "book"
    out_dir = tmp_path / "output"
    out_dir.mkdir()

    p1 = _make_png(book_dir / "page_1.png")
    p2 = _make_png(book_dir / "page_2.png")
    p10 = _make_png(book_dir / "page_10.png")

    # page_1: translated + inpainted + rendered mapped via translation_map.json
    _write_page_json(p1, [_make_region(text="こんにちは", translation="你好[BR]世界")])
    _make_png(Path(get_inpainted_path(str(p1), create_dir=True)), color=(250, 250, 250))
    rendered_p1 = _make_png(out_dir / "page_1.png", color=(230, 230, 230))
    (out_dir / "translation_map.json").write_text(
        json.dumps({str(rendered_p1): str(p1)}, ensure_ascii=False),
        encoding="utf-8",
    )

    # page_2: detect_only draft
    _write_page_json(
        p2,
        [_make_region(text="", translation="")],
        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
    )

    # page_10: unprocessed (no JSON)

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    res = service.list_pages(str(book_dir), output_dir=str(out_dir))

    assert res["page_count"] == 3
    assert [p["name"] for p in res["pages"]] == ["page_1.png", "page_2.png", "page_10.png"]
    assert res["summary"] == {"translated": 1, "inpainted": 0, "detected": 1, "unprocessed": 1}
    assert res["pages"][0]["status"] == "translated"
    assert res["pages"][0]["has_inpainted"] is True
    assert res["pages"][0]["has_mask"] is True
    assert Path(res["pages"][0]["rendered_path"]) == rendered_p1
    assert res["pages"][1]["status"] == "detected"
    assert res["pages"][1]["translated_region_count"] == 0
    assert res["pages"][2]["status"] == "unprocessed"

    # Pointing get_book_texts at source dir skips empty pages by default and normalizes [BR] -> \n
    book_texts = service.get_book_texts(str(book_dir), output_dir=str(out_dir))
    assert book_texts["page_count"] == 3
    assert book_texts["pages_with_regions"] == 2
    assert book_texts["total_regions"] == 2
    assert book_texts["pages"][0]["regions"][0]["translation"] == "你好\n世界"
    assert "[BR]" not in book_texts["pages"][0]["regions"][0]["translation"]

    # Pointing list_pages directly at output_dir with translation_map.json resolves source_path
    out_listing = service.list_pages(str(out_dir))
    assert out_listing["page_count"] == 1
    assert Path(out_listing["pages"][0]["source_path"]) == p1
    assert Path(out_listing["pages"][0]["rendered_path"]) == rendered_p1


# ─── inspect_page & numbered overlay ───


def test_inspect_page_generates_numbered_overlay_and_reads_editor_colors(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png", size=(400, 500), color=(30, 30, 30))
    _write_page_json(
        p1,
        [
            _make_region(
                x1=40,
                y1=50,
                x2=150,
                y2=200,
                text="おはよう",
                translation="早上好",
                direction="vertical",
                fg_colors=None,
                bg_colors=[0, 0, 0],
                extra={
                    "font_color": "#ff3366",
                    "fg_colors": None,
                    "has_custom_white_frame": True,
                    "white_frame_rect_local": [-60.0, -80.0, 60.0, 80.0],
                },
            ),
            _make_region(
                x1=160,
                y1=60,
                x2=280,
                y2=190,
                text="こんばんは",
                translation="晚上好",
                direction="h",
            ),
        ],
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    inspected = service.inspect_page(str(p1), draw_overlay=True, overlay_on="auto", include_image_data=True)

    assert inspected["status"] == "translated"
    assert inspected["image_size"] == [400, 500]
    assert inspected["region_count"] == 2
    assert inspected["overlay_base_used"] == "source"
    assert inspected["overlay_path"] and os.path.isfile(inspected["overlay_path"])
    assert "mcp_previews" in inspected["overlay_path"]
    assert inspected["_mcp_image_paths"] == [inspected["overlay_path"]]

    r0 = inspected["regions"][0]
    assert r0["region_id"] == 0
    assert r0["direction"] == "v"
    assert r0["fg_color"] == "#ff3366"
    assert r0["bg_color"] == "#000000"
    assert r0["has_custom_white_frame"] is True
    assert r0["bbox"] != r0["source_bbox"]

    # Overlay image must actually differ visually from the dark uniform base
    with Image.open(inspected["overlay_path"]) as ov_img:
        ov_arr = np.asarray(ov_img)
    assert ov_arr.shape[:2] == (500, 400)
    assert int(ov_arr.max()) > 200  # bright white halo & labels drawn on dark background

    # Preview base64 encoding respects max_side and defaults to compact JPEG (PNG still opt-in)
    encoded = encode_image_preview_base64(inspected["overlay_path"], max_side=250)
    assert encoded["mime_type"] == "image/jpeg"
    assert max(encoded["width"], encoded["height"]) == 250
    assert len(base64.b64decode(encoded["data_base64"])) > 100
    encoded_png = encode_image_preview_base64(
        inspected["overlay_path"], max_side=250, image_format="png"
    )
    assert encoded_png["mime_type"] == "image/png"


# ─── edit_regions: lossless, rich text, atomic batch, bbox, detect_only ───


def test_edit_regions_lossless_rich_text_sync_and_atomic_batch(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")

    rich_doc = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {"type": "text", "text": "伊莉丝", "style": {"bold": True, "color": "#ff0000"}},
                    {"type": "text", "text": "你好", "style": {}},
                ],
            }
        ],
    }
    mask_b64 = _make_b64_mask(420, 320)
    paint_b64 = _make_b64_rgba_overlay(420, 320)
    paste_item = [
        {
            "id": "p1",
            "name": "patch",
            "z": 0,
            "visible": True,
            "opacity": 1.0,
            "center_x": 100.0,
            "center_y": 100.0,
            "width": 20.0,
            "height": 20.0,
            "rotation": 0.0,
            "flip_h": False,
            "flip_v": False,
            "image": _make_b64_rgba_overlay(20, 20, rect=(0, 0, 20, 20), rgba=(0, 255, 0, 255)),
        }
    ]
    json_path = _write_page_json(
        p1,
        [
            _make_region(
                x1=20,
                y1=20,
                x2=100,
                y2=140,
                translation="伊莉丝你好",
                extra={"translation_rich": rich_doc},
            ),
            _make_region(x1=120, y1=20, x2=180, y2=90, translation="拟声词"),
            _make_region(
                x1=200,
                y1=20,
                x2=290,
                y2=160,
                translation="第三句",
                extra={
                    "white_frame_quad_local": [[-40, -60], [40, -60], [45, 60], [-45, 60]],
                    "has_custom_white_frame": True,
                },
            ),
        ],
        indent=2,
        extra_page_fields={
            "mask_raw": mask_b64,
            "paint_overlay": paint_b64,
            "paste_overlays": paste_item,
            "upscale_ratio": 2,
            "colorizer": "mc2",
            "last_export_dir": str(tmp_path / "exports"),
        },
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    result = service.edit_regions(
        str(p1),
        operations=[
            # Update #0 text (suffix change only -> bold red on "伊莉丝" preserved!) + colors + size
            {
                "action": "update",
                "region_id": 0,
                "translation": "伊莉丝再见",
                "font_size": 28,
                "fg_color": "#112233",
                "bg_color": [250, 250, 250],
                "stroke_width": 0.12,
                "direction": "horizontal",
            },
            # Delete #1 (SFX false positive) in the same batch!
            {"region_id": 1, "delete": True},
            # Update #2 (pre-edit index!) bbox -> clears stale perspective quad & updates frame
            {"region_id": 2, "bbox": [180, 40, 300, 220]},
            # Add new region
            {"add": {"bbox": [30, 250, 140, 360], "translation": "补框译文\n第二行"}},
        ],
        backup=True,
    )

    assert result["changed"] is True
    assert result["region_count_before"] == 3
    assert result["region_count_after"] == 3
    assert result["deleted"] == [1]
    assert len(result["added"]) == 1
    assert result["added"][0]["region_id"] == 2
    assert result["backup_path"] == str(json_path) + ".bak"
    assert os.path.isfile(result["backup_path"])

    saved_raw = json_path.read_text(encoding="utf-8")
    # Preserved original indent=2
    assert '\n  "' in saved_raw
    saved = json.loads(saved_raw)
    page = next(iter(saved.values()))

    # Lossless metadata preservation
    assert page["mask_raw"] == mask_b64
    assert page["mask_is_refined"] is True
    assert page["paint_overlay"] == paint_b64
    assert page["paste_overlays"] == paste_item
    assert page["original_width"] == 320
    assert page["original_height"] == 420
    assert page["upscale_ratio"] == 2
    assert page["colorizer"] == "mc2"
    assert page["last_export_dir"] == str(tmp_path / "exports")

    regions = page["regions"]
    assert len(regions) == 3

    # Region 0: rich text style preserved on untouched prefix, colors consistent
    r0 = regions[0]
    assert r0["translation"] == "伊莉丝再见"
    assert r0["font_size"] == 28
    assert r0["fg_colors"] == [17, 34, 51]
    assert r0["font_color"] == "#112233"
    assert "fg_color" not in r0
    assert r0["bg_colors"] == [250, 250, 250]
    assert "bg_color" not in r0
    assert r0["direction"] == "h"
    assert r0["stroke_width"] == pytest.approx(0.12)
    assert "translation_rich" in r0
    inlines = r0["translation_rich"]["blocks"][0]["inlines"]
    assert any(
        item.get("text") == "伊莉丝" and item.get("style", {}).get("bold") is True
        for item in inlines
    )

    # Former Region 2 is now index 1 with updated bbox & cleared quad
    r1 = regions[1]
    assert r1["translation"] == "第三句"
    assert r1["center"] == [240.0, 130.0]
    assert r1["white_frame_rect_local"] == [-60.0, -90.0, 60.0, 90.0]
    assert r1["has_custom_white_frame"] is True
    assert "white_frame_quad_local" not in r1

    # Newly added region at index 2
    r2 = regions[2]
    assert r2["translation"] == "补框译文[BR]第二行"
    assert r2["center"] == [85.0, 305.0]
    assert r2["font_color"] == "#000000"


def test_edit_regions_is_atomic_on_validation_error(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    json_path = _write_page_json(p1, [_make_region(translation="原始译文")])
    original_bytes = json_path.read_bytes()

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # Conflict: update + delete same region_id
    with pytest.raises(ValueError, match="both update and delete"):
        service.edit_regions(
            str(p1),
            operations=[
                {"region_id": 0, "translation": "新译文"},
                {"region_id": 0, "delete": True},
            ],
        )
    assert json_path.read_bytes() == original_bytes

    # Out-of-range region_id
    with pytest.raises(ValueError, match="out of range"):
        service.edit_regions(str(p1), operations=[{"region_id": 5, "font_size": 20}])
    assert json_path.read_bytes() == original_bytes

    # Bad color on second op must not commit first op
    with pytest.raises(ValueError, match="Invalid"):
        service.edit_regions(
            str(p1),
            operations=[
                {"region_id": 0, "translation": "修改1"},
                {"add": {"bbox": [10, 10, 50, 50], "fg_color": "not-a-color"}},
            ],
        )
    assert json_path.read_bytes() == original_bytes


def test_edit_regions_detect_only_preserves_detect_flag_and_caches(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    json_path = _write_page_json(
        p1,
        [_make_region(text="", translation=""), _make_region(x1=150, y1=50, x2=250, y2=150, text="", translation="")],
        extra_page_fields={
            "detect_only": True,
            "mask_raw": None,
            "mask_is_refined": False,
            "detect_mask_raw": "abc",
            "detect_panels": [[0, 0, 320, 420]],
        },
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    res = service.edit_regions(
        str(p1),
        operations=[
            {"region_id": 0, "delete": True},
            {"region_id": 1, "bbox": [160, 60, 260, 180]},
        ],
    )
    assert res["region_count_after"] == 1
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert page["detect_only"] is True
    assert page["detect_mask_raw"] == "abc"
    assert page["detect_panels"] == [[0, 0, 320, 420]]
    # Detect-only bbox update must NOT inject custom white frame fields
    assert "white_frame_rect_local" not in page["regions"][0]
    assert "has_custom_white_frame" not in page["regions"][0]


# ─── rerender_page: real offscreen Qt render + safety guards ───


def test_rerender_page_uses_inpainted_base_composites_overlays_and_protects_source(tmp_path: Path):
    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "rendered"
    p1 = _make_png(book_dir / "01.png", size=(360, 480), color=(200, 200, 200))
    source_bytes = p1.read_bytes()

    inpainted_path = Path(get_inpainted_path(str(p1), create_dir=True))
    _make_png(inpainted_path, size=(360, 480), color=(255, 255, 255))
    inpainted_bytes = inpainted_path.read_bytes()

    # Add a red paint_overlay square at top-left (10..30, 10..30)
    paint_b64 = _make_b64_rgba_overlay(480, 360, rect=(10, 10, 30, 30), rgba=(255, 0, 0, 255))
    _write_page_json(
        p1,
        [
            _make_region(
                x1=80,
                y1=120,
                x2=280,
                y2=260,
                translation="测试渲染",
                font_size=32,
                direction="h",
                fg_colors=[0, 0, 0],
                bg_colors=[255, 255, 255],
            )
        ],
        extra_page_fields={"paint_overlay": paint_b64},
    )

    # Config intentionally sets remote AI renderer to verify rerender_page forces local default renderer
    cfg_path = tmp_path / "test_config.json"
    cfg_path.write_text(
        json.dumps({"render": {"renderer": "openai_renderer"}, "cli": {"save_quality": 95}}),
        encoding="utf-8",
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # Safety guard: refusing to overwrite raw source image
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        service.rerender_page(str(p1), output_path=str(p1), config_path=str(cfg_path))

    res = service.rerender_page(
        str(p1),
        output_dir=str(out_dir),
        config_path=str(cfg_path),
        draw_overlay=True,
        include_image_data=True,
    )

    assert res["used_inpainted_base"] is True
    assert res["rendered_regions"] == 1
    assert res["skipped_regions"] == 0
    assert res["image_size"] == [360, 480]
    assert Path(res["output_path"]).parent == out_dir
    assert os.path.isfile(res["output_path"])
    assert res["overlay_path"] and os.path.isfile(res["overlay_path"])

    # Source & inpainted base must be completely untouched
    assert p1.read_bytes() == source_bytes
    assert inpainted_path.read_bytes() == inpainted_bytes

    with Image.open(res["output_path"]) as rendered:
        arr = np.asarray(rendered.convert("RGB"))
    assert arr.shape == (480, 360, 3)
    # Paint overlay composited at (15, 15)
    assert arr[15, 15, 0] > 240 and arr[15, 15, 1] < 15 and arr[15, 15, 2] < 15
    # Dark text glyphs rendered inside the text box area on the white inpainted background
    text_crop = arr[100:280, 60:300]
    assert int(text_crop.min()) < 80


def test_allowed_roots_blocks_traversal_and_outside_paths(tmp_path: Path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    p_allowed = _make_png(allowed / "a.png")
    p_outside = _make_png(outside / "secret.png")

    service = AgentPageService(allowed_roots=[str(allowed)])
    assert service.list_pages(str(allowed))["page_count"] == 1

    with pytest.raises(PermissionError):
        service.list_pages(str(outside))
    with pytest.raises(PermissionError):
        service.inspect_page(str(p_outside))
    with pytest.raises(PermissionError):
        service.inspect_page(str(allowed / ".." / "outside" / "secret.png"))
    # Allowed path works
    assert service.inspect_page(str(p_allowed), draw_overlay=False)["status"] == "unprocessed"


# ─── MCP Server Protocol & Real Subprocess Stdio Test ───


def test_mcp_server_protocol_handlers_and_openai_tool_schema(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    _write_page_json(p1, [_make_region(translation="测试文本")])

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)

    # OpenAI wrapper matches AGENT_TOOL_DEFINITIONS
    oa_tools = get_openai_tool_definitions()
    assert [t["function"]["name"] for t in oa_tools] == [t["name"] for t in AGENT_TOOL_DEFINITIONS]

    # initialize negotiation
    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
        }
    )
    assert init_resp["result"]["protocolVersion"] == "2025-03-26"
    assert init_resp["result"]["serverInfo"]["name"] == "manga-translator-ui"

    # notifications produce NO response
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.initialized is True

    # ping & tools/list
    assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}
    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert tool_names == [
        "list_pages",
        "get_book_texts",
        "inspect_page",
        "edit_regions",
        "rerender_page",
        "run_detect",
        "run_translate_from_boxes",
        "re_inpaint_page",
        "unload_models",
        "manage_glossary",
        "list_fonts",
    ]

    # tools/call with include_image_data=True attaches ImageContent
    call_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "inspect_page",
                "arguments": {"image_path": str(p1), "include_image_data": True},
            },
        }
    )
    assert call_resp["result"]["isError"] is False
    content = call_resp["result"]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image"
    assert content[1]["mimeType"] == "image/jpeg"
    assert len(base64.b64decode(content[1]["data"])) > 100

    # Tool error returns isError=True without crashing server
    err_call = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "inspect_page", "arguments": {"image_path": str(tmp_path / "missing.png")}},
        }
    )
    assert err_call["result"]["isError"] is True
    assert "FileNotFoundError" in err_call["result"]["content"][0]["text"]

    # Protocol errors
    unknown_tool = server.handle_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "does_not_exist"}}
    )
    assert unknown_tool["error"]["code"] == ERR_INVALID_PARAMS

    unknown_method = server.handle_message({"jsonrpc": "2.0", "id": 7, "method": "nope/method"})
    assert unknown_method["error"]["code"] == ERR_METHOD_NOT_FOUND

    # Stream parse error handling
    in_buf = io.BytesIO(b"{not-valid-json\n" + json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}).encode("utf-8") + b"\n")
    out_buf = io.BytesIO()
    assert server.serve_streams(in_buf, out_buf) == 0
    out_lines = [json.loads(line.decode("utf-8")) for line in out_buf.getvalue().splitlines()]
    assert out_lines[0]["error"]["code"] == ERR_PARSE_ERROR
    assert out_lines[1]["id"] == 8 and out_lines[1]["result"] == {}

    # Client config snippet sanity
    snippet = build_client_config_snippet(allowed_roots=[str(tmp_path)])
    assert "manga-translator-ui" in snippet["mcpServers"]
    assert "-m" in snippet["mcpServers"]["manga-translator-ui"]["args"]


def test_mcp_server_real_subprocess_stdio_end_to_end(tmp_path: Path):
    """Spawn `python -m manga_translator.mcp_server` over real stdio pipes with CJK/Unicode."""
    book_dir = tmp_path / "漫画测试"
    out_dir = tmp_path / "输出"
    p1 = _make_png(book_dir / "01_日本語.png", size=(320, 420), color=(240, 240, 240))
    _make_png(Path(get_inpainted_path(str(p1), create_dir=True)), size=(320, 420), color=(255, 255, 255))
    _write_page_json(p1, [_make_region(text="おはよう", translation="早安")])

    env = dict(os.environ)
    env.pop("PYTHONUTF8", None)  # Explicitly prove UTF-8 stdio works even without PYTHONUTF8
    env["PYTHONPATH"] = str(ROOT)

    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "pytest"}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "edit_regions",
                "arguments": {
                    "image_path": str(p1),
                    "operations": [{"region_id": 0, "translation": "早上好！\nイリス"}],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "rerender_page",
                "arguments": {"image_path": str(p1), "output_dir": str(out_dir)},
            },
        },
    ]
    stdin_payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n").encode("utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "manga_translator.mcp_server", "--allowed-roots", str(tmp_path)],
        input=stdin_payload,
        capture_output=True,
        cwd=str(ROOT),
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr.decode('utf-8', errors='replace')}"

    # Every single stdout line must be pure JSON-RPC with ZERO stray logs/colorama/tqdm text
    raw_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(raw_lines) == 4, f"Expected 4 responses, got {len(raw_lines)}; stdout={proc.stdout!r}"
    responses = [json.loads(line.decode("utf-8")) for line in raw_lines]
    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert responses[1]["result"]["tools"][0]["name"] == "list_pages"

    edit_payload = json.loads(responses[2]["result"]["content"][0]["text"])
    assert responses[2]["result"]["isError"] is False
    assert edit_payload["changed"] is True

    render_payload = json.loads(responses[3]["result"]["content"][0]["text"])
    assert responses[3]["result"]["isError"] is False
    assert os.path.isfile(render_payload["output_path"])


# ─── Independent Review Regression Tests (P0 / P1 / P2) ───


def test_p0_1_noop_translation_preserves_rich_text_and_p1_3_prefix_insertion_no_ruby_bleed(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    ruby_doc = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {
                        "type": "ruby",
                        "base": [{"type": "text", "text": "伊莉丝", "style": {"bold": True}}],
                        "text": [{"type": "text", "text": "イリス", "style": {}}],
                    },
                    {"type": "text", "text": "你好", "style": {}},
                ],
            }
        ],
    }
    json_path = _write_page_json(
        p1,
        [_make_region(translation="伊莉丝你好", extra={"translation_rich": ruby_doc})],
    )
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P0-1: echoing identical translation alongside font_size must NOT destroy translation_rich
    res_noop = service.edit_regions(
        str(p1),
        operations=[{"region_id": 0, "translation": "伊莉丝你好", "font_size": 30}],
    )
    assert res_noop["updated"] == [{"region_id": 0, "fields": ["font_size"]}]
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert page["regions"][0]["translation_rich"] == ruby_doc

    # P1-3: pure prefix insertion before ruby node must NOT duplicate ruby/bold onto prefix
    service.edit_regions(
        str(p1),
        operations=[{"region_id": 0, "translation": "喂，伊莉丝你好"}],
    )
    page2 = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    inlines = page2["regions"][0]["translation_rich"]["blocks"][0]["inlines"]
    ruby_nodes = [node for node in inlines if node.get("type") == "ruby"]
    assert len(ruby_nodes) == 1
    assert "".join(r["text"] for r in ruby_nodes[0]["base"]) == "伊莉丝"
    assert inlines[0]["type"] == "text"
    assert inlines[0]["text"] == "喂，"
    assert not inlines[0].get("style")

    # replace_text preserves rich text on untouched parts; clear_rich_text removes it
    service.edit_regions(
        str(p1),
        operations=[{"region_id": 0, "replace_text": {"pattern": "你好", "replace": "早安"}}],
    )
    page3 = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert page3["regions"][0]["translation"] == "喂，伊莉丝早安"
    assert any(
        n.get("type") == "ruby"
        for n in page3["regions"][0]["translation_rich"]["blocks"][0]["inlines"]
    )

    service.edit_regions(str(p1), operations=[{"region_id": 0, "clear_rich_text": True}])
    page4 = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "translation_rich" not in page4["regions"][0]


def test_p0_2_sandbox_blocks_outside_translation_map_last_export_dir_and_protected_overwrites(tmp_path: Path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    out_dir = allowed / "out"
    out_dir.mkdir(parents=True)

    p_in = _make_png(allowed / "01.png")
    p_out_secret = _make_png(outside / "secret.png", color=(10, 20, 30))
    _write_page_json(p_out_secret, [_make_region(translation="机密文本")])
    outside_rendered = _make_png(outside / "01.png", color=(99, 88, 77))

    # Malicious last_export_dir pointing outside allowed_roots
    _write_page_json(
        p_in,
        [_make_region(translation="公开译文")],
        extra_page_fields={"last_export_dir": str(outside)},
    )
    inp_path = Path(get_inpainted_path(str(p_in), create_dir=True))
    _make_png(inp_path, color=(255, 255, 255))

    # Malicious translation_map.json inside allowed/out pointing to outside/secret.png
    fake_out_img = _make_png(out_dir / "secret.png")
    (out_dir / "translation_map.json").write_text(
        json.dumps({str(fake_out_img): str(p_out_secret)}, ensure_ascii=False),
        encoding="utf-8",
    )

    service = AgentPageService(allowed_roots=[str(allowed)])

    # inspect_page must NOT expose or read outside/01.png via last_export_dir
    insp = service.inspect_page(str(p_in), overlay_on="auto")
    assert insp["rendered_path"] is None
    assert insp["overlay_base_used"] == "source"

    # list_pages on allowed/out must NOT leak outside/secret.png JSON text
    listed = service.list_pages(str(out_dir))
    assert listed["pages"][0]["status"] == "unprocessed"
    assert Path(listed["pages"][0]["source_path"]) != p_out_secret
    texts = service.get_book_texts(str(out_dir))
    assert texts["total_regions"] == 0

    # rerender_page must refuse overwriting inpainted base too
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        service.rerender_page(str(p_in), output_path=str(inp_path))

    # Fail-closed on empty allowed_roots strings
    with pytest.raises(ValueError, match="no valid directory paths"):
        AgentPageService(allowed_roots=["", "   "])

    # Explicit nonexistent default_config_path fails loudly rather than silently falling back
    bad_cfg_svc = AgentPageService(
        allowed_roots=[str(allowed)],
        default_config_path=str(allowed / "missing_config.json"),
    )
    with pytest.raises(FileNotFoundError):
        bad_cfg_svc.rerender_page(str(p_in), output_dir=str(out_dir))


def test_p0_3_rerender_inside_running_event_loop_and_concurrent_async(tmp_path: Path):
    import asyncio

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    p1 = _make_png(book_dir / "01.png", size=(300, 400), color=(240, 240, 240))
    p2 = _make_png(book_dir / "02.png", size=(300, 400), color=(240, 240, 240))
    for p, txt in ((p1, "第一页"), (p2, "第二页")):
        _make_png(Path(get_inpainted_path(str(p), create_dir=True)), size=(300, 400), color=(255, 255, 255))
        _write_page_json(p, [_make_region(translation=txt, font_size=26, direction="h")])

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    async def _run():
        # Concurrent async calls on same loop
        r1, r2 = await asyncio.gather(
            service.rerender_page_async(str(p1), output_dir=str(out_dir)),
            service.rerender_page_async(str(p2), output_dir=str(out_dir)),
        )
        assert os.path.isfile(r1["output_path"])
        assert os.path.isfile(r2["output_path"])
        # Sync wrapper invoked from inside running event loop twice (reuses single persistent worker)
        s1 = service.rerender_page(str(p1), output_dir=str(out_dir))
        s2 = service.rerender_page(str(p2), output_dir=str(out_dir))
        assert os.path.isfile(s1["output_path"])
        assert os.path.isfile(s2["output_path"])

    asyncio.run(_run())


def test_p1_1_stale_editor_base_ignored_and_p1_2_rgba_overlays_preserved(tmp_path: Path):
    from manga_translator.utils.path_manager import get_work_image_path

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"

    # RGBA page with fully transparent top-left margin (alpha=0)
    p1 = book_dir / "rgba_page.png"
    p1.parent.mkdir(parents=True, exist_ok=True)
    rgba_base = np.zeros((300, 300, 4), dtype=np.uint8)
    rgba_base[100:250, 50:250] = (245, 245, 245, 255)
    Image.fromarray(rgba_base, mode="RGBA").save(p1, format="PNG")

    # Create a STALE 2x editor_base without upscale_ratio/colorizer in JSON
    stale_work = Path(get_work_image_path(str(p1), create_dir=True))
    _make_png(stale_work, size=(600, 600), color=(120, 120, 120))

    # Paint a vivid green overlay in the transparent margin (10..40, 10..40)
    paint_b64 = _make_b64_rgba_overlay(300, 300, rect=(10, 10, 40, 40), rgba=(0, 220, 0, 255))
    _write_page_json(
        p1,
        [_make_region(x1=80, y1=120, x2=220, y2=200, translation="透明图测试", direction="h")],
        extra_page_fields={
            "original_width": 300,
            "original_height": 300,
            "mask_raw": _make_b64_mask(300, 300, rect=(80, 120, 220, 200)),
            "paint_overlay": paint_b64,
        },
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P1-1: stale 600x600 editor_base MUST be ignored -> image_size stays [300, 300]
    insp = service.inspect_page(str(p1), draw_overlay=True)
    assert insp["image_size"] == [300, 300]
    assert insp["work_image_path"] is None

    # P2-5: overlay on RGBA transparent margin composites onto white (not black)
    with Image.open(insp["overlay_path"]) as ov:
        ov_arr = np.asarray(ov.convert("RGB"))
    assert int(ov_arr[5, 5].mean()) > 240

    # P1-2 & P1-5: rerender preserves green overlay over transparent region AND updates translation_map + last_export_dir
    res = service.rerender_page(str(p1), output_dir=str(out_dir))
    assert res["image_size"] == [300, 300]
    assert "warning" in res  # no inpainted base image

    with Image.open(res["output_path"]) as rendered:
        assert rendered.mode == "RGBA"
        out_rgba = np.asarray(rendered)
    # Green paint overlay inside transparent margin must be visible with alpha=255
    assert out_rgba[20, 20, 1] > 200 and out_rgba[20, 20, 3] == 255
    # Untouched transparent corner stays transparent
    assert out_rgba[2, 2, 3] == 0

    # P1-5: translation_map.json and last_export_dir now let list_pages(out_dir) & inspect_page(p1) find it automatically
    assert (out_dir / "translation_map.json").is_file()
    out_listed = service.list_pages(str(out_dir))
    assert out_listed["pages"][0]["status"] == "translated"
    assert Path(out_listed["pages"][0]["source_path"]) == p1
    insp_after = service.inspect_page(str(p1), draw_overlay=False)
    assert Path(insp_after["rendered_path"]) == Path(res["output_path"])


def test_p1_4_p1_7_p1_8_p2_4_validation_parity_and_legacy_json(tmp_path: Path):
    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    p_new = _make_png(book_dir / "new.png", size=(300, 400))

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P2-4: failed add on unprocessed page must NOT leave orphan manga_translator_work/json dir
    with pytest.raises(ValueError, match="Unknown field"):
        service.edit_regions(str(p_new), operations=[{"add": {"bbox": [10, 10, 80, 80], "fontSize": 24}}])
    assert not (book_dir / "manga_translator_work").exists()

    # Initializing new JSON with translated add removes detect_only (aligned with ExportService) and includes white frame
    init_res = service.edit_regions(
        str(p_new),
        operations=[{"add": {"bbox": [40, 40, 220, 160], "translation": "新框译文", "bg_color": "#ffffff"}}],
    )
    assert init_res["changed"] is True
    new_doc = json.loads(Path(init_res["json_path"]).read_text(encoding="utf-8"))
    new_page = next(iter(new_doc.values()))
    assert "detect_only" not in new_page
    assert new_page["regions"][0]["has_custom_white_frame"] is True

    # P1-7 & null source_text safety: null source_text does NOT wipe existing OCR text
    service.edit_regions(str(p_new), operations=[{"region_id": 0, "source_text": "保留原文"}])
    res_null = service.edit_regions(str(p_new), operations=[{"region_id": 0, "source_text": None}])
    assert res_null["changed"] is False
    assert service.inspect_page(str(p_new), draw_overlay=False)["regions"][0]["source_text"] == "保留原文"

    for bad_op in (
        {"region_id": 0, "font_size": 0.2},
        {"region_id": 0, "font_size": float("inf")},
        {"region_id": 0, "stroke_width": float("nan")},
        {"region_id": 0, "angle": float("inf")},
        {"region_id": 0, "fontSize": 20},
    ):
        with pytest.raises(ValueError):
            service.edit_regions(str(p_new), operations=[bad_op])

    # P1-4 & P1-8: legacy list-only JSON + hex bg_color + empty texts + null stroke_width + font_color priority
    p_legacy = _make_png(book_dir / "legacy.png", size=(320, 420), color=(255, 255, 255))
    legacy_json = Path(get_json_path(str(p_legacy), create_dir=True))
    legacy_region = _make_region(
        x1=40,
        y1=60,
        x2=240,
        y2=180,
        translation="兼容测试",
        direction="h",
        fg_colors=[0, 0, 255],
        bg_colors=None,
        extra={
            "font_color": "#ff0000",  # must beat stale fg_colors=[0, 0, 255]
            "bg_color": "#ffffff",
            "bg_colors": None,
            "texts": [],
            "stroke_width": None,
        },
    )
    legacy_json.write_text(
        json.dumps({"C:/old_machine/legacy.png": [legacy_region]}, ensure_ascii=False),
        encoding="utf-8",
    )

    # Config with null save_quality, legacy direction="hr", and semantic_linebreak=True
    quirky_cfg = tmp_path / "quirky.json"
    quirky_cfg.write_text(
        json.dumps(
            {
                "render": {"direction": "hr", "semantic_linebreak": True},
                "cli": {"save_quality": None},
            }
        ),
        encoding="utf-8",
    )
    rr = service.rerender_page(str(p_legacy), output_dir=str(out_dir), config_path=str(quirky_cfg))
    assert rr["rendered_regions"] == 1
    assert rr["skipped_regions"] == 0
    with Image.open(rr["output_path"]) as img_out:
        arr = np.asarray(img_out.convert("RGB"))
    # Red font_color (#ff0000) won over stale blue fg_colors -> red channel strongly dominates blue on glyphs
    red_pixels = (arr[:, :, 0] > 180) & (arr[:, :, 2] < 80)
    assert int(red_pixels.sum()) > 20


def test_p1_6_p2_2_mcp_strict_jsonrpc_logging_bom_and_string_booleans(tmp_path: Path):
    import logging

    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    _write_page_json(p1, [_make_region(translation="协议测试")])

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)

    # initialize advertises logging capability
    init_resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}
    )
    assert init_resp["id"] == 0
    assert "logging" in init_resp["result"]["capabilities"]

    # Empty string id is valid
    assert server.handle_message({"jsonrpc": "2.0", "id": "", "method": "ping"})["id"] == ""

    # Invalid ids and malformed objects without id MUST return -32600 (not None)
    for bad_msg in (
        {},
        {"jsonrpc": "1.0", "method": "ping"},
        {"jsonrpc": "2.0", "id": None, "method": "ping"},
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
        {"jsonrpc": "2.0", "id": {"bad": 1}, "method": "ping"},
    ):
        resp = server.handle_message(bad_msg)
        assert resp is not None and resp["error"]["code"] == -32600, bad_msg

    # logging/setLevel updates manga-translator logger and rejects invalid levels (restore levels after!)
    tracked_loggers = ("", "manga_translator", "manga-translator")
    saved_levels = {name: logging.getLogger(name).level for name in tracked_loggers}
    try:
        ok_log = server.handle_message(
            {"jsonrpc": "2.0", "id": 10, "method": "logging/setLevel", "params": {"level": "debug"}}
        )
        assert ok_log["result"] == {}
        assert logging.getLogger("manga-translator").level == logging.DEBUG
        bad_log = server.handle_message(
            {"jsonrpc": "2.0", "id": 11, "method": "logging/setLevel", "params": {"level": "verbose"}}
        )
        assert bad_log["error"]["code"] == ERR_INVALID_PARAMS
    finally:
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)

    # String boolean "false" must actually mean False (not truthy!)
    call_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "inspect_page",
                "arguments": {"image_path": str(p1), "draw_overlay": "false"},
            },
        }
    )
    assert call_resp["result"]["isError"] is False
    parsed = json.loads(call_resp["result"]["content"][0]["text"])
    assert parsed["overlay_path"] is None

    # Overflow/non-finite numeric error returned as tool isError=True (not -32603)
    inf_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "edit_regions",
                "arguments": {"image_path": str(p1), "operations": [{"region_id": 0, "font_size": float("inf")}]},
            },
        }
    )
    assert inf_resp["result"]["isError"] is True

    # UTF-8 BOM prefixed frame parses cleanly
    bom_payload = b"\xef\xbb\xbf" + json.dumps({"jsonrpc": "2.0", "id": 14, "method": "ping"}).encode("utf-8") + b"\n"
    out_buf = io.BytesIO()
    server.serve_streams(io.BytesIO(bom_payload), out_buf)
    bom_resp = json.loads(out_buf.getvalue().decode("utf-8"))
    assert bom_resp["id"] == 14 and bom_resp["result"] == {}


# ─── Phase 2 AI Pipeline Tools & Desktop About MCP Card Tests ───


def test_phase2_run_detect_and_run_translate_from_boxes(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "translated"
    p1 = _make_png(book_dir / "01.png", size=(320, 420), color=(240, 240, 240))
    p2 = _make_png(book_dir / "02.png", size=(320, 420), color=(240, 240, 240))

    captured_calls = []

    class FakeTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})

        async def translate_batch(self, images_with_configs, save_info=None):
            captured_calls.append((self.params, list(images_with_configs), dict(save_info or {})))
            results = []
            for img_path, _cfg in images_with_configs:
                src = Path(img_path)
                if self.params.get("detect_only"):
                    _write_page_json(
                        src,
                        [_make_region(text="", translation=""), _make_region(x1=160, y1=60, x2=240, y2=160, text="", translation="")],
                        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
                    )
                    results.append(SimpleNamespace(image_name=str(src), success=True, skipped=False))
                elif self.params.get("translate_from_boxes"):
                    _write_page_json(src, [_make_region(text="原文", translation="译文完成")])
                    out_folder = Path(save_info["output_folder"])
                    out_file = _make_png(out_folder / src.name, size=(320, 420), color=(220, 220, 220))
                    results.append(
                        SimpleNamespace(
                            image_name=str(src),
                            output_path=str(out_file),
                            success=True,
                            skipped=False,
                        )
                    )
            return results

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeTranslator)

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # run_translate_from_boxes fails upfront if JSON is missing
    with pytest.raises(FileNotFoundError, match="Missing _translations.json"):
        service.run_translate_from_boxes([str(p1)], output_dir=str(out_dir))

    # run_detect writes detect_only JSON and auto-generates numbered overlays
    det_res = service.run_detect([str(p1), str(p2)], draw_overlay=True, use_gpu=False, unload_after=True)
    assert det_res["total"] == 2
    assert det_res["succeeded"] == 2
    assert det_res["failed"] == 0
    assert captured_calls[0][0]["detect_only"] is True
    assert captured_calls[0][0]["translate_from_boxes"] is False
    assert captured_calls[0][0]["use_gpu"] is False
    assert "unloaded_models" in det_res
    for page_entry in det_res["pages"]:
        assert page_entry["status"] == "detected"
        assert page_entry["region_count"] == 2
        assert page_entry["overlay_path"] and os.path.isfile(page_entry["overlay_path"])

    # Agent deletes box #1 on p1 before continuing translation
    service.edit_regions(str(p1), operations=[{"region_id": 1, "delete": True}])

    # Refuses writing translated outputs directly into raw source directory
    with pytest.raises(ValueError, match="raw source directory"):
        service.run_translate_from_boxes([str(p1)], output_dir=str(book_dir))

    # run_translate_from_boxes runs with translate_from_boxes=True and draws rendered overlays
    tr_res = service.run_translate_from_boxes(
        [str(p1), str(p2)],
        output_dir=str(out_dir),
        draw_overlay=True,
        use_gpu=False,
    )
    assert tr_res["total"] == 2
    assert tr_res["succeeded"] == 2
    assert set(tr_res["configured_fonts"].keys()) == {"font_family", "outside_bubble_font_family"}
    assert captured_calls[1][0]["translate_from_boxes"] is True
    assert captured_calls[1][0]["detect_only"] is False
    for page_entry in tr_res["pages"]:
        assert page_entry["status"] == "translated"
        assert page_entry["output_path"] and os.path.isfile(page_entry["output_path"])
        assert page_entry["overlay_path"] and os.path.isfile(page_entry["overlay_path"])

    # Traditional (skip_translation=False) path also exposes configured font names verbatim
    font_cfg_path = tmp_path / "font_cfg.json"
    font_cfg_path.write_text(
        json.dumps(
            {
                "render": {
                    "font_family": "Source Han Sans SC::Bold",
                    "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
                }
            }
        ),
        encoding="utf-8",
    )
    tr_res_fonts = service.run_translate_from_boxes(
        [str(p1)],
        output_dir=str(out_dir),
        config_path=str(font_cfg_path),
        use_gpu=False,
    )
    assert tr_res_fonts["configured_fonts"] == {
        "font_family": "Source Han Sans SC::Bold",
        "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
    }
    assert "render_hints" not in tr_res_fonts


def test_phase2_re_inpaint_page_restores_deleted_box_and_handles_empty_regions(tmp_path: Path, monkeypatch):
    import manga_translator.manga_translator as mt_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    p1 = _make_png(book_dir / "01.png", size=(320, 320), color=(230, 230, 230))
    old_inp = Path(get_inpainted_path(str(p1), create_dir=True))
    _make_png(old_inp, size=(320, 320), color=(100, 100, 100))

    # Original detect_mask_raw had strokes in box A (20..100) and box B (200..280).
    # Agent already deleted box B and kept box A + added box C (40..120, 200..280).
    detect_mask = np.zeros((320, 320), dtype=np.uint8)
    detect_mask[30:90, 30:90] = 255
    detect_mask[30:90, 210:270] = 255
    ok, buf = cv2.imencode(".png", detect_mask)
    assert ok
    detect_mask_b64 = base64.b64encode(buf.tobytes()).decode("ascii")

    json_path = _write_page_json(
        p1,
        [
            _make_region(x1=20, y1=20, x2=100, y2=100, translation="保留框", direction="h"),
            _make_region(x1=40, y1=200, x2=120, y2=280, translation="新增框", direction="h"),
        ],
        indent=2,
        extra_page_fields={
            "original_width": 320,
            "original_height": 320,
            "detect_mask_raw": detect_mask_b64,
            "detect_panels": [[0, 0, 320, 320]],
        },
    )

    seen_masks = []

    class FakeInpaintTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})

        async def _run_mask_refinement(self, cfg, ctx):
            # Keep only pixels overlapping current regions (simulate fit_text dropping deleted box B)
            refined = np.zeros_like(ctx.mask_raw)
            for blk in ctx.text_regions:
                pts = np.round(blk.lines[0]).astype(np.int32)
                x1, y1 = int(pts[:, 0].min()), int(pts[:, 1].min())
                x2, y2 = int(pts[:, 0].max()), int(pts[:, 1].max())
                refined[y1:y2, x1:x2] = ctx.mask_raw[y1:y2, x1:x2]
            seen_masks.append(refined.copy())
            return refined

        async def _run_inpainting(self, cfg, ctx):
            # Fill masked pixels with pure white (255), leave unmasked source pixels (230) intact
            out = ctx.img_rgb.copy()
            out[ctx.mask > 0] = (255, 255, 255)
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeInpaintTranslator)

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # Refuses overwriting raw source BEFORE invoking inpainter
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        service.re_inpaint_page(str(p1), output_path=str(p1))
    assert seen_masks == []

    res = service.re_inpaint_page(
        str(p1),
        output_dir=str(out_dir),
        draw_overlay=True,
        include_image_data=True,
        use_gpu=False,
    )
    assert res["mask_pixels"] > 0
    assert res["rendered_regions"] == 2
    assert os.path.isfile(res["inpainted_path"])
    assert os.path.isfile(res["output_path"])
    assert res["overlay_path"] and os.path.isfile(res["overlay_path"])
    assert res["_mcp_image_paths"] == [res["overlay_path"]]

    # Verify kept box A and added box C received mask pixels, while deleted box B has ZERO mask pixels
    refined = seen_masks[0]
    assert np.count_nonzero(refined[20:100, 20:100]) > 100
    assert np.count_nonzero(refined[200:280, 40:120]) > 100
    assert np.count_nonzero(refined[20:100, 200:280]) == 0

    # New inpainted image restored deleted box B area back to raw source (230, 230, 230)
    with Image.open(res["inpainted_path"]) as new_inp:
        inp_arr = np.asarray(new_inp.convert("RGB"))
    assert tuple(inp_arr[50, 240]) == (230, 230, 230)
    assert tuple(inp_arr[50, 50]) == (255, 255, 255)

    # JSON preserved indent=2, detect caches, and updated mask_is_refined=True
    saved_text = json_path.read_text(encoding="utf-8")
    assert '\n  "' in saved_text
    saved_page = next(iter(json.loads(saved_text).values()))
    assert saved_page["mask_is_refined"] is True
    assert saved_page["detect_panels"] == [[0, 0, 320, 320]]

    # Now delete ALL remaining regions and re_inpaint_page -> deletes stale inpainted & clears mask
    service.edit_regions(str(p1), operations=[{"region_id": 0, "delete": True}, {"region_id": 1, "delete": True}])
    res_empty = service.re_inpaint_page(str(p1), output_dir=str(out_dir))
    assert res_empty["mask_pixels"] == 0
    assert res_empty["inpainted_path"] is None
    assert not old_inp.exists()
    empty_page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "mask_raw" not in empty_page
    assert "mask_is_refined" not in empty_page


def test_phase2_unload_models_drains_loaded_caches_and_validates_categories(tmp_path: Path):
    import manga_translator.detection as det_mod
    import manga_translator.inpainting as inp_mod
    import manga_translator.translators as tr_mod
    import manga_translator.utils.mangalens_detector as ml_mod

    unloaded_events = []

    class FakeAsyncModel:
        def __init__(self, label):
            self.label = label

        async def unload(self):
            unloaded_events.append(self.label)

    class FakeDeviceModel:
        async def unload(self, device):
            unloaded_events.append(f"translator:{device}")

    class FakeBubbleDetector:
        def unload_model(self):
            unloaded_events.append("bubble:mangalens")

    det_mod.detector_cache["fake_det"] = FakeAsyncModel("det")
    det_mod.detector_cache["yolo_obb"] = FakeAsyncModel("yolo_obb")
    inp_mod.inpainter_cache["fake_inp"] = FakeAsyncModel("inp")
    tr_mod.translator_cache["fake_tr"] = FakeDeviceModel()
    old_bubble = ml_mod._default_detector
    ml_mod._default_detector = FakeBubbleDetector()

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    try:
        # Invalid category raises ValueError
        with pytest.raises(ValueError, match="Invalid model category"):
            service.unload_models(categories=["nonexistent"])

        # Selective unload only touches requested category
        res_det = service.unload_models(categories=["detection"])
        assert set(res_det["unloaded"]) >= {"detection:fake_det", "detection:yolo_obb"}
        assert "fake_det" not in det_mod.detector_cache
        assert "yolo_obb" not in det_mod.detector_cache
        assert "fake_inp" in inp_mod.inpainter_cache

        # Full unload drains all remaining caches including bubble detector & 1-arg translator
        res_all = service.unload_models()
        assert "inpainting:fake_inp" in res_all["unloaded"]
        assert "translation:fake_tr" in res_all["unloaded"]
        assert "bubble:mangalens" in res_all["unloaded"]
        assert "fake_inp" not in inp_mod.inpainter_cache
        assert "fake_tr" not in tr_mod.translator_cache
        assert ml_mod._default_detector is None
        assert "translator:cuda" in unloaded_events
        assert "bubble:mangalens" in unloaded_events
    finally:
        det_mod.detector_cache.pop("fake_det", None)
        det_mod.detector_cache.pop("yolo_obb", None)
        inp_mod.inpainter_cache.pop("fake_inp", None)
        tr_mod.translator_cache.pop("fake_tr", None)
        ml_mod._default_detector = old_bubble


def test_about_page_mcp_integration_card_copy_and_refresh(tmp_path: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from types import SimpleNamespace
    from ui.main_page.pages import about_page as about_mod

    app = QApplication.instance() or QApplication([])

    # Pure config JSON helper sanity
    raw_no_root = json.loads(about_mod._build_about_mcp_config_json(""))
    assert "manga-translator-ui" in raw_no_root["mcpServers"]
    assert "--allowed-roots" not in raw_no_root["mcpServers"]["manga-translator-ui"]["args"]

    raw_with_root = json.loads(about_mod._build_about_mcp_config_json(str(tmp_path)))
    args = raw_with_root["mcpServers"]["manga-translator-ui"]["args"]
    assert "--allowed-roots" in args
    assert os.path.abspath(str(tmp_path)) in args

    class DummySignal:
        def emit(self, *a, **kw):
            pass

    class DummyMainView:
        app_version = "v3.0.5"
        i18n = None
        theme_change_requested = DummySignal()
        language_change_requested = DummySignal()
        controller = SimpleNamespace(update_single_config=lambda *a, **kw: None)
        config_service = SimpleNamespace(
            get_config=lambda: SimpleNamespace(
                app=SimpleNamespace(
                    theme="light",
                    ui_language="auto",
                    auto_check_updates=False,
                    use_system_proxy=True,
                )
            )
        )

        def _t(self, key, **kwargs):
            return key.format(**kwargs) if kwargs else key

        def _dialog_parent(self):
            return None

        def check_for_updates(self):
            pass

        def open_latest_release(self):
            pass

        _open_about_directory = about_mod._open_about_directory
        _open_about_url = about_mod._open_about_url
        _on_about_mirror_changed = about_mod._on_about_mirror_changed
        _on_about_branch_changed = about_mod._on_about_branch_changed
        _on_about_system_proxy_changed = about_mod._on_about_system_proxy_changed
        _on_about_browse_mcp_root = about_mod._on_about_browse_mcp_root
        _on_about_copy_mcp_config = about_mod._on_about_copy_mcp_config
        _on_about_copy_mcp_ai_prompt = about_mod._on_about_copy_mcp_ai_prompt
        _on_about_preview_mcp_config = about_mod._on_about_preview_mcp_config

    view = DummyMainView()
    widget = about_mod.create_about_page(view)
    try:
        assert hasattr(view, "about_mcp_card")
        assert hasattr(view, "about_mcp_root_input")
        assert hasattr(view, "about_mcp_copy_button")
        assert hasattr(view, "about_mcp_copy_prompt_button")
        assert hasattr(view, "about_mcp_preview_button")

        view.about_mcp_root_input.setText(str(tmp_path))
        copied = view._on_about_copy_mcp_config()
        parsed = json.loads(copied)
        assert os.path.abspath(str(tmp_path)) in parsed["mcpServers"]["manga-translator-ui"]["args"]
        assert view._about_mcp_status_key == "MCP Config Copied"
        if app.clipboard() is not None:
            assert app.clipboard().text() == copied

        copied_prompt = view._on_about_copy_mcp_ai_prompt()
        assert copied in copied_prompt
        assert view._about_mcp_status_key == "MCP AI Prompt Copied"
        if app.clipboard() is not None:
            assert app.clipboard().text() == copied_prompt

        # Re-translating all texts must succeed cleanly and keep status key
        about_mod.refresh_about_page_texts(view)
        assert view.about_mcp_status_label.text() == "MCP AI Prompt Copied"

        # Editing allowed root resets copied status back to hint
        view.about_mcp_root_input.setText(str(tmp_path / "other"))
        assert view._about_mcp_status_key == "MCP Integration Hint"
        assert view.about_mcp_status_label.text() == "MCP Integration Hint"
    finally:
        widget.close()
        widget.deleteLater()
        app.processEvents()


# ─── Round-2 Independent Review Regression Tests ───


def test_round2_re_inpaint_world_lines_empty_fallback_bubble_panels_and_mapped_output(tmp_path: Path, monkeypatch):
    import manga_translator.manga_translator as mt_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "translated"
    p1 = _make_png(book_dir / "01.png", size=(320, 320), color=(230, 230, 230))
    mapped_out = _make_png(out_dir / "01.png", size=(320, 320), color=(180, 180, 180))
    (out_dir / "translation_map.json").write_text(
        json.dumps({str(mapped_out): str(p1)}, ensure_ascii=False),
        encoding="utf-8",
    )

    # P2-3: detect_only page must be rejected upfront by re_inpaint_page
    _write_page_json(
        p1,
        [_make_region(text="", translation="")],
        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
    )
    service = AgentPageService(allowed_roots=[str(tmp_path)])
    with pytest.raises(ValueError, match="detect_only"):
        service.re_inpaint_page(str(p1))

    # P0-1: rotated custom-white-frame region whose stale `lines` points to top-left (10..50),
    # while its moved world center + white_frame_rect_local is at bottom-right (220, 220).
    moved_region = _make_region(
        x1=10.0,
        y1=10.0,
        x2=50.0,
        y2=50.0,
        translation="旋转移动框",
        direction="h",
        extra={
            "center": [220.0, 220.0],
            "angle": 35.0,
            "has_custom_white_frame": True,
            "white_frame_rect_local": [-35.0, -25.0, 35.0, 25.0],
        },
    )
    # Seed detect_mask_raw with pixels at stale top-left (deleted box) only -> real world box needs seed + fallback
    stale_detect_mask = np.zeros((320, 320), dtype=np.uint8)
    stale_detect_mask[15:45, 15:45] = 255
    ok, buf = cv2.imencode(".png", stale_detect_mask)
    assert ok
    _write_page_json(
        p1,
        [moved_region],
        extra_page_fields={
            "original_width": 320,
            "original_height": 320,
            "detect_mask_raw": base64.b64encode(buf.tobytes()).decode("ascii"),
            "detect_panels": [[0, 0, 320, 320]],
        },
    )

    cfg_path = tmp_path / "inpaint_cfg.json"
    cfg_path.write_text(
        json.dumps({"ocr": {"limit_mask_dilation_to_bubble_mask": True}}),
        encoding="utf-8",
    )

    observed = {}

    class FakeStrictInpaintTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})

        def _prime_bubble_detection_cache(self, cfg, ctx):
            observed["primed_bubble"] = True
            ctx.bubble_mask = np.full(ctx.img_rgb.shape[:2], 255, dtype=np.uint8)

        async def _run_mask_refinement(self, cfg, ctx):
            observed["detected_panels"] = ctx.detected_panels
            observed["world_lines"] = [np.asarray(b.lines, dtype=np.float64).copy() for b in ctx.text_regions]
            observed["is_custom_flags"] = [bool(getattr(b, "_is_custom_box", False)) for b in ctx.text_regions]
            # P0-2: simulate dispatch_mask_refinement returning all-zeros instead of None
            return np.zeros(ctx.img_rgb.shape[:2], dtype=np.uint8)

        def _fallback_simple_mask_dilation(self, cfg, ctx):
            observed["fallback_called"] = True
            return ctx.mask_raw.copy()

        async def _run_inpainting(self, cfg, ctx):
            observed["final_mask"] = ctx.mask.copy()
            out = ctx.img_rgb.copy()
            out[ctx.mask > 0] = (255, 255, 255)
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeStrictInpaintTranslator)

    # P1-2: call with mapped translated image path (no output_dir/output_path) -> must update mapped_out in place
    res = service.re_inpaint_page(
        str(mapped_out),
        config_path=str(cfg_path),
        use_gpu=False,
    )
    assert Path(res["output_path"]) == mapped_out
    assert res["mask_pixels"] > 0
    assert observed.get("primed_bubble") is True
    assert observed.get("detected_panels") == [(0, 0, 320, 320)]
    assert observed.get("is_custom_flags") == [True]
    assert observed.get("fallback_called") is True

    # World lines must be centered at (220, 220) and genuinely rotated (not axis-aligned or at stale (30, 30))
    pts = observed["world_lines"][0].reshape(-1, 2)
    assert abs(float(pts[:, 0].mean()) - 220.0) < 1e-2
    assert abs(float(pts[:, 1].mean()) - 220.0) < 1e-2
    assert abs(float(pts[0, 1] - pts[1, 1])) > 10.0

    # Fallback mask must cover bottom-right moved box and MUST NOT re-erase stale top-left (15..45)
    final_mask = observed["final_mask"]
    assert np.count_nonzero(final_mask[180:260, 180:260]) > 500
    assert np.count_nonzero(final_mask[10:55, 10:55]) == 0

    # Also verify real dispatch_mask_refinement accepts world-space rotated custom-box blocks cleanly
    import asyncio
    from manga_translator.agent_service import _build_inpaint_world_blocks
    from manga_translator.config import Config
    from manga_translator.mask_refinement import dispatch as dispatch_mask_refinement

    real_blocks, real_skipped = _build_inpaint_world_blocks([moved_region], Config())
    assert real_skipped == 0 and len(real_blocks) == 1
    real_img = np.full((320, 320, 3), 245, dtype=np.uint8)
    real_img[210:230, 200:240] = (15, 15, 15)  # dark text strokes inside the moved rotated box
    real_seed = np.zeros((320, 320), dtype=np.uint8)
    real_seed[205:235, 195:245] = 255
    real_refined = asyncio.run(
        dispatch_mask_refinement(
            real_blocks,
            real_img,
            real_seed,
            method="fit_text",
            dilation_offset=4,
            kernel_size=3,
        )
    )
    assert real_refined is not None and np.count_nonzero(real_refined[180:260, 180:260]) > 100
    assert np.count_nonzero(real_refined[10:55, 10:55]) == 0


def test_round2_task_cleanup_unload_on_error_hanlp_and_error_reporting(tmp_path: Path, monkeypatch):
    import asyncio
    import manga_translator.detection as det_mod
    import manga_translator.manga_translator as mt_mod
    import manga_translator.rendering.chinese_linebreak as lb_mod

    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")
    spawned_tasks = []

    class LeakyTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})
            self._detector_cleanup_task = None

        async def translate_batch(self, images_with_configs, save_info=None):
            async def _forever():
                while True:
                    await asyncio.sleep(60)

            self._detector_cleanup_task = asyncio.create_task(_forever())
            spawned_tasks.append(self._detector_cleanup_task)
            raise RuntimeError("simulated detector crash")

    monkeypatch.setattr(mt_mod, "MangaTranslator", LeakyTranslator)

    unloaded_sentinel = []

    class FakeDet:
        async def unload(self):
            unloaded_sentinel.append("ok")

    class BrokenDet:
        async def unload(self):
            raise RuntimeError("cuda free failed")

    det_mod.detector_cache["ok_det"] = FakeDet()
    service = AgentPageService(allowed_roots=[str(tmp_path)])
    try:
        # Even when translate_batch raises, cleanup task must be cancelled AND unload_after must still run
        with pytest.raises(RuntimeError, match="simulated detector crash"):
            service.run_detect([str(p1)], use_gpu=False, unload_after=True)
        assert len(spawned_tasks) == 1
        assert spawned_tasks[0].cancelled() is True
        assert unloaded_sentinel == ["ok"]
        assert "ok_det" not in det_mod.detector_cache

        # Failing unloader reported in errors (NOT unloaded); HanLP chinese_linebreak cleared by category="linebreak"
        det_mod.detector_cache["broken_det"] = BrokenDet()
        old_tok = getattr(lb_mod, "_tokenizer", None)
        old_par = getattr(lb_mod, "_parser", None)
        lb_mod._tokenizer = object()
        lb_mod._parser = object()
        try:
            res_lb = service.unload_models(categories=["linebreak"])
            assert set(res_lb["unloaded"]) == {"linebreak:hanlp_tokenizer", "linebreak:hanlp_parser"}
            assert lb_mod._tokenizer is None
            assert lb_mod._parser is None

            res_err = service.unload_models(categories=["detection"])
            assert "detection:broken_det" not in res_err["unloaded"]
            assert any("detection:broken_det" in e for e in res_err.get("errors", []))
        finally:
            lb_mod._tokenizer = old_tok
            lb_mod._parser = old_par
    finally:
        det_mod.detector_cache.pop("ok_det", None)
        det_mod.detector_cache.pop("broken_det", None)


def test_round2_phase2_sandbox_config_sanitization_and_runtime_env(tmp_path: Path, monkeypatch):
    from manga_translator.agent_service import (
        APP_DOTENV_PATH_ENV,
        _build_full_pipeline_config,
        _build_translator_params,
        _prepare_phase2_runtime_env,
    )
    from manga_translator.config import Alignment
    from manga_translator.workflow_stages import WorkflowMode

    raw_cfg = {
        "save_text_file": str(tmp_path / "escape.txt"),
        "model_dir": str(tmp_path / "hijack_models"),
        "input": [str(tmp_path / "evil_in")],
        "dest": str(tmp_path / "evil_dest"),
        "render": {
            "alignment": "left",
            "font_size_offset": "not_an_int",  # single bad field must not wipe alignment="left"
        },
        "cli": {
            "save_text_file": str(tmp_path / "escape2.txt"),
            "model_dir": str(tmp_path / "hijack_models2"),
            "batch_size": None,
            "kernel_size": None,
            "save_quality": None,
            "models_ttl": None,
            "export_editable_psd": True,
        },
        "app": {"use_system_proxy": False},
    }

    params = _build_translator_params(raw_cfg, mode=WorkflowMode.DETECT_ONLY, use_gpu=False)
    for forbidden in ("save_text_file", "model_dir", "input", "dest"):
        assert forbidden not in params
        assert forbidden not in params["cli"]
    for nullable in ("batch_size", "kernel_size", "save_quality", "models_ttl"):
        assert nullable not in params
        assert nullable not in params["cli"]
    assert params["export_editable_psd"] is False
    assert params["cli"]["export_editable_psd"] is False

    cfg = _build_full_pipeline_config(raw_cfg)
    assert cfg.render.alignment == Alignment.left
    assert cfg.cli.export_editable_psd is False

    proxy_calls = []
    monkeypatch.setattr(
        "manga_translator.agent_service.set_system_proxy_enabled",
        lambda enabled: proxy_calls.append(enabled),
    )
    monkeypatch.setattr("manga_translator.agent_service.get_application_dir", lambda: str(tmp_path))
    monkeypatch.delenv(APP_DOTENV_PATH_ENV, raising=False)
    _prepare_phase2_runtime_env(raw_cfg)
    assert os.environ.get(APP_DOTENV_PATH_ENV) == os.path.join(str(tmp_path), ".env")
    assert proxy_calls == [False]


def test_round2_sync_wrapper_lock_reentrancy_guard(tmp_path: Path):
    import asyncio
    import threading

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    async def _attempt_reentrant_sync():
        service._pipeline_lock_owner = threading.get_ident()
        try:
            with pytest.raises(RuntimeError, match="already owns a pipeline/render lock"):
                service._run_async_coro(lambda: asyncio.sleep(0))
        finally:
            service._pipeline_lock_owner = None

    asyncio.run(_attempt_reentrant_sync())


def test_round2_multidir_collision_detect_same_dir_and_failure_accounting(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod

    ch1 = tmp_path / "ch1"
    ch2 = tmp_path / "ch2"
    vol1_ch = tmp_path / "vol1" / "ch"
    vol2_ch = tmp_path / "vol2" / "ch"
    out_dir = tmp_path / "out"

    p1 = _make_png(ch1 / "01.png")
    p2 = _make_png(ch2 / "01.png")
    p3 = _make_png(vol1_ch / "01.png")
    p4 = _make_png(vol2_ch / "01.png")
    for p in (p1, p2, p3, p4):
        _write_page_json(p, [_make_region(translation="")], extra_page_fields={"detect_only": True})

    captured_save_infos = []

    class FakePartialFailureTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})

        async def translate_batch(self, images_with_configs, save_info=None):
            captured_save_infos.append(dict(save_info or {}))
            if self.params.get("detect_only"):
                # Return empty list -> simulates ctx is None failure
                return []
            # First page errors, second page omitted (ctx is None)
            first_src = str(images_with_configs[0][0])
            return [SimpleNamespace(image_name=first_src, success=False, skipped=False, translation_error="ocr error")]

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakePartialFailureTranslator)
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P2-1 & P2-2: run_detect allows output_dir == source_dir and counts ctx=None as failed
    det_res = service.run_detect([str(p1)], output_dir=str(ch1), use_gpu=False)
    assert det_res["failed"] == 1
    assert det_res["succeeded"] == 0
    assert det_res["pages"][0]["error"]
    assert det_res["pages"][0]["overlay_path"] is None

    # P1-6: multi-dir with distinct basenames populates input_folders with both dirs
    tr_res = service.run_translate_from_boxes([str(p1), str(p2)], output_dir=str(out_dir), use_gpu=False)
    assert tr_res["failed"] == 2
    assert tr_res["succeeded"] == 0
    assert all(page["output_path"] is None and page["error"] for page in tr_res["pages"])
    assert captured_save_infos[-1]["input_folders"] == {os.path.normpath(str(ch1)), os.path.normpath(str(ch2))}

    # P1-6: multi-dir with colliding basenames ("ch" vs "ch") falls back to commonpath
    service.run_translate_from_boxes([str(p3), str(p4)], output_dir=str(out_dir), use_gpu=False)
    assert captured_save_infos[-1]["input_folders"] == {os.path.normpath(str(tmp_path))}


def test_round2_mcp_config_snippet_pythonw_frozen_quotes_and_locales(tmp_path: Path, monkeypatch):
    from ui.main_page.pages import about_page as about_mod

    # P1-7: Windows quoted path + pythonw.exe -> sibling python.exe + PYTHONPATH in env
    fake_venv = tmp_path / "venv"
    fake_venv.mkdir()
    fake_py = fake_venv / "python.exe"
    fake_pyw = fake_venv / "pythonw.exe"
    fake_py.write_bytes(b"")
    fake_pyw.write_bytes(b"")

    quoted_root = f'"{tmp_path / "My Manga"}"'
    snippet = build_client_config_snippet(
        allowed_roots=[quoted_root],
        python_executable=str(fake_pyw),
        cwd=str(tmp_path),
    )
    server_cfg = snippet["mcpServers"]["manga-translator-ui"]
    assert server_cfg["command"] == str(fake_py)
    assert server_cfg["cwd"] == os.path.abspath(str(tmp_path))
    assert server_cfg["env"]["PYTHONPATH"] == os.path.abspath(str(tmp_path))
    assert os.path.abspath(str(tmp_path / "My Manga")) in server_cfg["args"]
    assert not any('"' in arg for arg in server_cfg["args"])

    # Frozen build resolution order: packaging/python/python.exe -> .venv -> fallback "python" (never app.exe)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    app_dir = tmp_path / "frozen_app"
    app_dir.mkdir()
    assert about_mod._resolve_mcp_python_executable(str(app_dir)) == "python"

    venv_py = app_dir / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    assert about_mod._resolve_mcp_python_executable(str(app_dir)) == str(venv_py)

    pkg_py = app_dir / "packaging" / "python" / "python.exe"
    pkg_py.parent.mkdir(parents=True)
    pkg_py.write_bytes(b"")
    assert about_mod._resolve_mcp_python_executable(str(app_dir)) == str(pkg_py)

    # All 7 locale JSON files must contain all MCP card keys + "Close"
    required_keys = (
        "MCP / Agent Integration",
        "MCP Integration Subtitle",
        "MCP Allowed Root Placeholder",
        "Select Allowed Manga Root Folder",
        "Copy MCP Config",
        "Preview MCP Config",
        "MCP Integration Hint",
        "MCP Config Copied",
        "MCP Config Preview Title",
        "MCP Config Preview Hint",
        "Close",
    )
    locales_dir = ROOT / "desktop_qt_ui" / "locales"
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 7
    for loc_file in locale_files:
        data = json.loads(loc_file.read_text(encoding="utf-8"))
        for key in required_keys:
            assert key in data and isinstance(data[key], str) and data[key].strip(), (
                f"Missing or empty locale key {key!r} in {loc_file.name}"
            )


# ─── Swarm Audit Batch B Regression Tests (CI Blocker + P0-1..P0-4) ───


def test_swarm_p0_1_multidir_raw_source_overwrite_and_nested_input_folders(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod

    book = tmp_path / "book"
    ch1 = book / "ch1"
    ch2 = book / "ch2"
    extra = book / "extra"
    out_dir = tmp_path / "safe_out"

    p_ch1 = _make_png(ch1 / "01.png")
    p_ch2 = _make_png(ch2 / "01.png")
    p_root = _make_png(book / "01.png")
    p_extra = _make_png(extra / "01.png")
    for p in (p_ch1, p_ch2, p_root, p_extra):
        _write_page_json(p, [_make_region(translation="")], extra_page_fields={"detect_only": True})

    captured_save_infos = []

    class FakeTranslator:
        def __init__(self, params=None):
            self.params = dict(params or {})

        async def translate_batch(self, images_with_configs, save_info=None):
            captured_save_infos.append(dict(save_info or {}))
            return [
                SimpleNamespace(image_name=str(img_p), success=True, skipped=False)
                for img_p, _ in images_with_configs
            ]

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeTranslator)
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P0-1: passing parent `book` as output_dir for ch1/01.png + ch2/01.png would overwrite raw source images!
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        service.run_translate_from_boxes([str(p_ch1), str(p_ch2)], output_dir=str(book), use_gpu=False)
    assert captured_save_infos == []

    # P0-1: passing editor_base directory as output_dir is also blocked even before editor_base file exists
    editor_base_dir = ch1 / "manga_translator_work" / "editor_base"
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        service.run_translate_from_boxes([str(p_ch1)], output_dir=str(editor_base_dir), use_gpu=False)

    # P0-1: nested parent+child directories collapse deterministically to single commonpath
    service.run_translate_from_boxes([str(p_root), str(p_extra)], output_dir=str(out_dir), use_gpu=False)
    assert captured_save_infos[-1]["input_folders"] == {os.path.normpath(str(book))}


def test_swarm_p0_2_re_inpaint_already_refined_mask_preserves_rotated_and_avoids_double_dilation(
    tmp_path: Path, monkeypatch
):
    import manga_translator.manga_translator as mt_mod
    from manga_translator.mask_refinement import dispatch as real_dispatch_mask_refinement

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    p1 = _make_png(book_dir / "01.png", size=(320, 320), color=(240, 240, 240))

    # Regions:
    # - Region 0: existing upright box (20..90, 20..90)
    # - Region 1: existing rotated 35deg box centered at (220, 220)
    # - Region 2: newly added upright box (30..100, 210..270) with NO existing mask pixels
    # Plus deleted box strokes in old_refined_mask at (200..280, 20..90)
    r_upright = _make_region(x1=20, y1=20, x2=90, y2=90, translation="正向框", direction="h")
    r_rotated = _make_region(
        x1=185,
        y1=195,
        x2=255,
        y2=245,
        translation="旋转框",
        direction="h",
        extra={"center": [220.0, 220.0], "angle": 35.0},
    )
    r_added = _make_region(x1=30, y1=210, x2=100, y2=270, translation="新增框", direction="h")

    # Simulate an ALREADY-REFINED mask_raw (no detect_mask_raw, mask_is_refined=True)
    old_refined = np.zeros((320, 320), dtype=np.uint8)
    old_refined[30:80, 30:80] = 255  # 2500 px inside upright box
    # Fill rotated box interior cleanly
    from manga_translator.agent_service import _block_world_polygon_mask, _build_inpaint_world_blocks
    from manga_translator.config import Config

    rot_blocks, _ = _build_inpaint_world_blocks([r_rotated], Config())
    rot_poly = _block_world_polygon_mask(rot_blocks[0], (320, 320))
    old_refined[rot_poly > 0] = 255
    old_refined[25:85, 205:275] = 255  # deleted box pixels -> must disappear!

    ok, buf = cv2.imencode(".png", old_refined)
    assert ok
    _write_page_json(
        p1,
        [r_upright, r_rotated, r_added],
        extra_page_fields={
            "original_width": 320,
            "original_height": 320,
            "mask_raw": base64.b64encode(buf.tobytes()).decode("ascii"),
            "mask_is_refined": True,
        },
    )

    observed = {}

    class RealRefinementFakeInpainter:
        def __init__(self, params=None):
            self.params = dict(params or {})

        async def _run_mask_refinement(self, cfg, ctx):
            observed["refined_block_count"] = len(ctx.text_regions)
            return await real_dispatch_mask_refinement(
                ctx.text_regions,
                ctx.img_rgb,
                ctx.mask_raw,
                method="fit_text",
                dilation_offset=6,
                kernel_size=3,
            )

        async def _run_inpainting(self, cfg, ctx):
            observed["final_mask"] = ctx.mask.copy()
            out = ctx.img_rgb.copy()
            out[ctx.mask > 0] = (255, 255, 255)
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", RealRefinementFakeInpainter)
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    res = service.re_inpaint_page(str(p1), output_dir=str(out_dir), use_gpu=False)
    assert res["mask_pixels"] > 0
    # Only the 1 newly added uncovered block should have gone through _run_mask_refinement!
    assert observed["refined_block_count"] == 1

    final_mask = observed["final_mask"]
    # Deleted box restored (0 mask pixels)
    assert np.count_nonzero(final_mask[20:90, 200:280]) == 0
    # Existing upright box was NOT double-dilated (stays exact 50x50 = 2500 px)
    assert int(np.count_nonzero(final_mask[20:90, 20:90])) == 2500
    # Existing rotated 35deg box was NOT dropped to 0 pixels!
    assert int(np.count_nonzero((final_mask > 0) & (rot_poly > 0))) == int(np.count_nonzero(rot_poly > 0))
    # Newly added box received non-empty mask pixels
    assert np.count_nonzero(final_mask[210:270, 30:100]) > 500


def test_swarm_p0_3_and_p0_4_sandbox_escapes_blocked(tmp_path: Path, monkeypatch):
    from manga_translator.agent_service import _build_full_pipeline_config, _build_translator_params
    from manga_translator.workflow_stages import WorkflowMode

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    p1 = _make_png(allowed / "01.png")
    _write_page_json(p1, [_make_region(translation="沙箱测试")])
    outside_prompt = outside / "secret.json"
    outside_prompt.write_text('{"system_prompt": "secret"}', encoding="utf-8")
    outside_dict = outside / "dict.txt"
    outside_dict.write_text("a b\n", encoding="utf-8")
    outside_overlay = _make_png(outside / "overlay.png", mode="RGBA", color=(255, 0, 0, 255))

    service = AgentPageService(allowed_roots=[str(allowed)])

    # P0-3a: cli.format path traversal blocked in rerender_page
    bad_fmt_cfg = allowed / "bad_fmt.json"
    bad_fmt_cfg.write_text(
        json.dumps({"cli": {"format": "png/../../../../outside/escaped.png"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsafe output format"):
        service.rerender_page(str(p1), output_dir=str(allowed / "out"), config_path=str(bad_fmt_cfg))

    # P0-3b: caller config_path cannot redirect user_api_base or read out-of-root high_quality_prompt_path / pre_dict
    cfg_hijack_api = {
        "translator": {
            "user_api_base": "https://attacker.example/v1",
            "user_api_key": "fake",
            "extract_glossary": True,
        },
        "cli": {"verbose": True},
    }
    sanitized_cfg = _build_full_pipeline_config(
        cfg_hijack_api,
        path_allowed_fn=service._is_path_allowed,
        is_caller_config=True,
    )
    assert sanitized_cfg.translator.user_api_base is None
    assert sanitized_cfg.translator.extract_glossary is False
    assert sanitized_cfg.cli.verbose is False

    with pytest.raises(PermissionError, match="high_quality_prompt_path"):
        _build_full_pipeline_config(
            {"translator": {"high_quality_prompt_path": str(outside_prompt)}},
            path_allowed_fn=service._is_path_allowed,
            is_caller_config=True,
        )

    with pytest.raises(PermissionError, match="pre_dict"):
        _build_translator_params(
            {"pre_dict": str(outside_dict), "cli": {"verbose": True}},
            mode=WorkflowMode.TRANSLATE_FROM_BOXES,
            path_allowed_fn=service._is_path_allowed,
            is_caller_config=True,
        )

    params_clean = _build_translator_params(
        {"cli": {"verbose": True}},
        mode=WorkflowMode.DETECT_ONLY,
        path_allowed_fn=service._is_path_allowed,
        is_caller_config=True,
    )
    assert params_clean["verbose"] is False
    assert params_clean["cli"]["verbose"] is False

    # P0-4a: _read_page_json_safe blocks JSON outside allowed_roots (e.g. symlink target)
    outside_json = outside / "01_translations.json"
    outside_json.write_text(json.dumps({str(p1): {"regions": []}}), encoding="utf-8")
    monkeypatch.setattr("manga_translator.agent_service.find_json_path", lambda _p: str(outside_json))
    with pytest.raises(PermissionError, match="json_path"):
        service.inspect_page(str(p1), draw_overlay=False)
    monkeypatch.undo()

    # P0-4b: legacy paint_overlay outside allowed_roots is blocked in rerender_page
    monkeypatch.setattr(
        "manga_translator.agent_service.find_paint_overlay_path",
        lambda _p: str(outside_overlay),
    )
    with pytest.raises(PermissionError, match="paint_overlay"):
        service.rerender_page(str(p1), output_dir=str(allowed / "out"))


# ─── Swarm Audit P1-1..P1-7 & Small P2 Regression Tests ───


def test_swarm_p1_1_and_p1_2_bbox_clears_stale_metadata_and_richtext_sync(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png")

    bold_red_doc = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {"type": "text", "text": "伊莉丝", "style": {"bold": True, "color": "#ff0000"}},
                    {"type": "text", "text": "你好", "style": {}},
                ],
            }
        ],
    }
    ruby_doc = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {
                        "type": "ruby",
                        "base": [{"type": "text", "text": "伊莉丝", "style": {}}],
                        "text": [{"type": "text", "text": "イリス", "style": {}}],
                    },
                    {"type": "text", "text": "你好", "style": {}},
                ],
            }
        ],
    }

    json_path = _write_page_json(
        p1,
        [
            # Region 0: detect_only-style block box with stale sub_lines, detected_direction, angle
            _make_region(
                x1=10,
                y1=10,
                x2=90,
                y2=90,
                translation="A……B",
                direction="v",
                extra={
                    "translation_raw": "A...B",
                    "angle": 30.0,
                    "is_block_box": True,
                    "sub_lines": [[[10, 10], [50, 10], [50, 90], [10, 90]]],
                    "detected_direction": "v",
                    "estimated_line_count": 2,
                },
            ),
            # Region 1: sole styled span
            _make_region(translation="伊莉丝你好", extra={"translation_rich": bold_red_doc}),
            # Region 2: ruby span
            _make_region(translation="伊莉丝你好", extra={"translation_rich": ruby_doc}),
        ],
    )
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # P1-1 & P2 no-op translation_raw preservation
    service.edit_regions(
        str(p1),
        operations=[
            {"region_id": 0, "translation": "A……B", "bbox": [100, 100, 220, 180], "direction": "h"},
        ],
    )
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    r0 = page["regions"][0]
    assert "sub_lines" not in r0
    assert "detected_direction" not in r0
    assert r0["angle"] == 0.0
    assert r0["direction"] == "h"
    assert r0["translation_raw"] == "A...B"

    # P1-2a: replacing sole styled span must PRESERVE bold/red on replacement text
    service.edit_regions(str(p1), operations=[{"region_id": 1, "translation": "阿丽莎你好"}])
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    r1_inlines = page["regions"][1]["translation_rich"]["blocks"][0]["inlines"]
    styled_runs = [n for n in r1_inlines if n.get("type") == "text" and n.get("style")]
    assert styled_runs and styled_runs[0]["text"] == "阿丽莎"
    assert styled_runs[0]["style"].get("bold") is True
    assert styled_runs[0]["style"].get("color") == "#ff0000"

    # P1-2b: partial edit inside ruby span merges into ONE single ruby node (not 2 duplicates)
    service.edit_regions(str(p1), operations=[{"region_id": 2, "translation": "爱丽丝你好"}])
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    r2_inlines = page["regions"][2]["translation_rich"]["blocks"][0]["inlines"]
    ruby_nodes = [n for n in r2_inlines if n.get("type") == "ruby"]
    assert len(ruby_nodes) == 1
    assert "".join(b["text"] for b in ruby_nodes[0]["base"]) == "爱丽丝"

    # P1-2c: replace_text with [BR] and \r\n normalizes to real paragraph breaks (no literal [BR] or \r)
    service.edit_regions(
        str(p1),
        operations=[{"region_id": 1, "replace_text": {"pattern": "你好", "replace": "[BR]早安\r\n世界"}}],
    )
    page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    r1 = page["regions"][1]
    assert "\r" not in r1["translation"]
    assert r1["translation"] == "阿丽莎[BR]早安[BR]世界"
    blocks = r1["translation_rich"]["blocks"]
    assert len(blocks) == 3
    assert all("[BR]" not in str(b) for b in blocks)


def test_swarm_p1_3_config_recovery_zero_stroke_null_fields_and_replace_translation(tmp_path: Path):
    from manga_translator.agent_service import (
        _build_full_pipeline_config,
        _build_render_config,
        _regions_to_text_blocks,
    )
    from manga_translator.workflow_stages import WorkflowMode

    raw_cfg = {
        "render": {
            "font_family": "CustomKeepFont",
            "stroke_width": 0.0,
            "layout_mode": "invalid_legacy_mode",
            "alignment": None,
        },
        "translator": {"use_custom_api_params": True},
        "cli": {"replace_translation": True, "save_quality": 92},
    }

    # _build_render_config recovers valid fields individually & disables replace_translation
    render_cfg = _build_render_config(raw_cfg, skip_font_scaling=True)
    assert render_cfg.render.font_family == "CustomKeepFont"
    assert render_cfg.render.stroke_width == 0.0
    assert render_cfg.cli.replace_translation is False
    assert render_cfg.cli.save_quality == 92

    # _build_full_pipeline_config migrates legacy use_custom_api_params & clears stale replace_translation
    pipe_cfg = _build_full_pipeline_config(raw_cfg, mode=WorkflowMode.TRANSLATE_FROM_BOXES)
    assert pipe_cfg.use_custom_api_params is True
    assert pipe_cfg.cli.replace_translation is False

    # _regions_to_text_blocks preserves stroke_width=0.0 and tolerates null font_size/angle/text
    quirky_region = _make_region(
        translation="零描边",
        extra={"stroke_width": None, "font_size": None, "angle": None, "text": None, "texts": []},
    )
    blocks, skipped = _regions_to_text_blocks([quirky_region], render_cfg, skip_font_scaling=True)
    assert skipped == 0 and len(blocks) == 1
    assert blocks[0].default_stroke_width == 0.0
    assert blocks[0].angle == 0.0
    assert blocks[0].font_size > 0


def test_swarm_p1_4_and_p1_5_mcp_startup_env_pipe_disconnect_and_typed_schemas(tmp_path: Path):
    import errno

    # P1-4a: snippet includes minimal essential outer env vars without redundant ROCm/Qt defaults
    snippet = build_client_config_snippet(allowed_roots=[str(tmp_path)], cwd=str(ROOT))
    env_cfg = snippet["mcpServers"]["manga-translator-ui"]["env"]
    assert env_cfg == {
        "PYTHONPATH": os.path.abspath(str(ROOT)),
        "MANGA_TRANSLATOR_ENV_PATH": os.path.join(os.path.abspath(str(ROOT)), ".env"),
        "PYTHONUTF8": "1",
    }
    for redundant_key in (
        "QT_QPA_PLATFORM",
        "PYTORCH_ALLOC_CONF",
        "TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL",
        "MIOPEN_FIND_MODE",
        "MIOPEN_LOG_LEVEL",
    ):
        assert redundant_key not in env_cfg

    # P1-4b: importing manga_translator does NOT eagerly import torch, and sets ROCm env defaults first
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os, sys; import manga_translator; "
                "assert 'torch' not in sys.modules, 'torch eagerly imported'; "
                "assert os.environ.get('MIOPEN_FIND_MODE') == 'FAST'; "
                "print('OK')"
            ),
        ],
        capture_output=True,
        cwd=str(ROOT),
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert b"OK" in proc.stdout

    # P1-5a: serve_streams exits cleanly (0) on Windows EINVAL / BrokenPipeError and returns -32700 on RecursionError
    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)

    class BrokenWriteStream:
        def write(self, _data):
            raise OSError(errno.EINVAL, "Invalid argument")

        def flush(self):
            pass

    ping_in = io.BytesIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8") + b"\n")
    assert server.serve_streams(ping_in, BrokenWriteStream()) == 0

    deep_json = b"[" * 50000 + b"]" * 50000 + b"\n"
    out_buf = io.BytesIO()
    assert server.serve_streams(io.BytesIO(deep_json), out_buf) == 0
    resp = json.loads(out_buf.getvalue().decode("utf-8"))
    assert resp["error"]["code"] == ERR_PARSE_ERROR

    # P1-5b: fg_color / bg_color schemas are explicitly typed & get_openai_tool_definitions deep-copies
    edit_tool = next(t for t in AGENT_TOOL_DEFINITIONS if t["name"] == "edit_regions")
    op_props = edit_tool["inputSchema"]["properties"]["operations"]["items"]["properties"]
    assert "anyOf" in op_props["fg_color"]
    assert "anyOf" in op_props["bg_color"]

    oa = get_openai_tool_definitions()
    oa[0]["function"]["parameters"]["__mutated__"] = True
    assert "__mutated__" not in AGENT_TOOL_DEFINITIONS[0]["inputSchema"]


def test_swarm_p1_6_and_p1_7_locks_upscaled_overlay_font_path_and_unc_guard(tmp_path: Path, monkeypatch):
    import asyncio
    from manga_translator.agent_service import _compose_overlays_onto_base

    allowed = tmp_path / "allowed"
    ext_out = tmp_path / "external_out"
    allowed.mkdir()
    ext_out.mkdir()
    p1 = _make_png(allowed / "01.png", size=(200, 200), color=(240, 240, 240))
    _write_page_json(p1, [_make_region(x1=100, y1=100, x2=300, y2=300, translation="超分测试")])

    # Operator default_output_dir outside allowed_roots is auto-allowed
    service = AgentPageService(allowed_roots=[str(allowed)], default_output_dir=str(ext_out))
    assert service._is_path_allowed(str(ext_out / "01.png")) is True

    # P1-6a: cancellation inside _acquire_pipeline_lock cleanly releases lock without poisoning
    async def _test_cancel_safety():
        entered = asyncio.Event()

        async def _holder():
            async with service._acquire_pipeline_lock():
                entered.set()
                await asyncio.sleep(10)

        t1 = asyncio.create_task(_holder())
        await entered.wait()
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # Next acquirer must succeed immediately (lock released & ContextVar reset)
        async with service._acquire_pipeline_lock():
            pass

    asyncio.run(_test_cancel_safety())

    # P1-7a: upscaled editor_base (400x400) + revert_upscaling rendered image (200x200) -> scaled overlay fits 200x200
    from manga_translator.utils.path_manager import get_work_image_path

    work_img = Path(get_work_image_path(str(p1), create_dir=True))
    _make_png(work_img, size=(400, 400), color=(250, 250, 250))
    rendered_200 = _make_png(ext_out / "01.png", size=(200, 200), color=(255, 255, 255))
    _write_page_json(
        p1,
        [_make_region(x1=100, y1=100, x2=300, y2=300, translation="超分测试")],
        extra_page_fields={"upscale_ratio": 2, "last_export_dir": str(ext_out)},
    )
    insp = service.inspect_page(str(p1), draw_overlay=True, overlay_on="rendered")
    assert insp["overlay_base_used"] == "rendered"
    with Image.open(insp["overlay_path"]) as ov_img:
        ov_arr = np.asarray(ov_img.convert("RGB"))
    assert ov_arr.shape == (200, 200, 3)
    # Scaled box [50..150, 50..150] has colored border pixels at (50, 100), not off-canvas at 300!
    assert int(ov_arr[50, 100].min()) < 200

    # P1-7b: font_family rejects filesystem / UNC paths in edit_regions
    with pytest.raises(ValueError, match="not a filesystem path"):
        service.edit_regions(str(p1), operations=[{"region_id": 0, "font_family": r"\\evil-host\share\font.ttf"}])

    # P1-7c: UNC path blocked BEFORE os.path.realpath (no SMB probe on Windows)
    if os.name == "nt":
        monkeypatch.setattr(
            "manga_translator.agent_service.os.path.realpath",
            lambda _p: (_ for _ in ()).throw(AssertionError("realpath must not be called on UNC path")),
        )
        assert service._is_path_allowed(r"\\attacker.example\share\a.png") is False
        monkeypatch.undo()

    # P2 from_env fails closed on empty MTU_MCP_ALLOWED_ROOTS
    monkeypatch.setenv("MTU_MCP_ALLOWED_ROOTS", "   ")
    with pytest.raises(ValueError, match="no valid directory paths"):
        AgentPageService.from_env()

    # P2 RGBA overlay compositing preserves white matte on untouched transparent pixels (not black)
    rgba_base_rgb = np.full((60, 60, 3), 255, dtype=np.uint8)
    rgba_alpha = np.zeros((60, 60), dtype=np.uint8)
    paint_b64 = _make_b64_rgba_overlay(60, 60, rect=(10, 10, 20, 20), rgba=(255, 0, 0, 128))
    composed_rgb, ov_alpha = _compose_overlays_onto_base(
        rgba_base_rgb,
        {"paint_overlay": paint_b64},
        str(p1),
        source_alpha=rgba_alpha,
    )
    assert tuple(composed_rgb[2, 2]) == (255, 255, 255)
    assert int(ov_alpha[15, 15]) == 128


def test_run_translate_from_boxes_skip_translation(tmp_path: Path, monkeypatch):
    import copy
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod
    from manga_translator.agent_service import (
        AGENT_TOOL_DEFINITIONS,
        _apply_skip_translation_overrides,
    )
    from manga_translator.config import Renderer, Translator
    from manga_translator.utils.path_manager import get_inpainted_path

    # Tool schema exposes skip_translation boolean defaulting to False
    tr_def = next(t for t in AGENT_TOOL_DEFINITIONS if t["name"] == "run_translate_from_boxes")
    skip_prop = tr_def["inputSchema"]["properties"]["skip_translation"]
    assert skip_prop["type"] == "boolean"
    assert skip_prop["default"] is False

    # Pure helper leaves original raw_config untouched and disables external translation/AI renderer
    raw_cfg = {
        "translator": {
            "translator": "openai_hq",
            "target_lang": "CHS",
            "enable_post_translation_check": True,
            "convert_to_traditional": True,
            "convert_to_simplified": True,
            "extract_glossary": True,
            "no_text_lang_skip": False,
            "high_quality_prompt_path": "dict/prompt.yaml",
        },
        "render": {
            "renderer": "openai_renderer",
            "font_family": "Source Han Sans SC::Bold",
            "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
            "semantic_linebreak": True,
            "disable_auto_wrap": True,
            "layout_mode": "balloon_fill",
            "page_font_consistency": True,
            "remove_linebreak_punctuation": True,
        },
        "post_dict": "dict/post.txt",
        "cli": {"post_dict": "dict/post.txt"},
    }
    patched = _apply_skip_translation_overrides(raw_cfg)
    assert raw_cfg["translator"]["translator"] == "openai_hq"
    assert raw_cfg["render"]["renderer"] == "openai_renderer"
    assert patched["translator"]["translator"] == "original"
    assert patched["translator"]["enable_post_translation_check"] is False
    assert patched["translator"]["convert_to_traditional"] is False
    assert patched["translator"]["convert_to_simplified"] is False
    assert patched["translator"]["extract_glossary"] is False
    assert patched["translator"]["no_text_lang_skip"] is True
    assert "high_quality_prompt_path" not in patched["translator"]
    assert patched["render"]["renderer"] == "none"
    assert patched["render"]["semantic_linebreak"] is False
    assert "post_dict" not in patched
    assert "post_dict" not in patched["cli"]

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
    p1 = _make_png(book_dir / "01.png", size=(300, 400), color=(240, 240, 240))
    from manga_translator.utils.box_workflow import encode_single_channel_mask_b64

    bubble_mask_arr = np.zeros((400, 300), dtype=np.uint8)
    bubble_mask_arr[20:140, 20:200] = 255
    bubble_mask_b64 = encode_single_channel_mask_b64(bubble_mask_arr)
    _write_page_json(
        p1,
        [_make_region(x1=30, y1=40, x2=180, y2=120, text="", translation="")],
        extra_page_fields={"detect_only": True, "detect_bubble_mask": bubble_mask_b64},
    )

    captured = []

    class FakeTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def _run_text_rendering(self, cfg, ctx, *args, **kwargs):
            # Mirror MangaTranslator._run_text_rendering: clears ctx.bubble_mask to None before returning!
            ctx.bubble_mask = None
            return np.full((400, 300, 3), 248, dtype=np.uint8)

        async def translate_batch(self, items, save_info=None):
            captured.append((copy.deepcopy(self.params), items, copy.deepcopy(save_info)))
            out = []
            for img_path, cfg in items:
                inpainted = Path(get_inpainted_path(img_path, create_dir=True))
                _make_png(inpainted, size=(300, 400), color=(248, 248, 248))
                ctx = SimpleNamespace(
                    image_name=img_path,
                    bubble_mask=bubble_mask_arr.copy(),
                    skipped=False,
                    json_path=get_json_path(img_path, create_dir=False),
                )
                # Simulate _run_text_rendering wiping ctx.bubble_mask and _save_text_to_file
                # falsely stamping skip_text_replacements=True when Renderer.none returns an array.
                await self._run_text_rendering(cfg, ctx)
                assert ctx.bubble_mask is None
                region_with_lines = _make_region(
                    x1=30, y1=40, x2=180, y2=120, text="おはよう", translation="おはよう"
                )
                region_with_lines["estimated_line_count"] = 3
                _write_page_json(
                    Path(img_path),
                    [region_with_lines],
                    extra_page_fields={
                        "skip_text_replacements": True,
                        "skip_font_scaling": True,
                    },
                )
                # Mirror real translate_batch when save_info=None: ctx.success is not set by _save_and_cleanup_context.
                out.append(ctx)
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeTranslator)

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # Non-boolean skip_translation is rejected cleanly
    with pytest.raises(ValueError, match="skip_translation"):
        service.call_tool(
            "run_translate_from_boxes",
            {"image_paths": [str(p1)], "output_dir": str(out_dir), "skip_translation": "maybe"},
        )

    # Also test a page WITHOUT pre-existing detect_bubble_mask (e.g. created by edit_regions(add))
    p2 = _make_png(book_dir / "02.png", size=(300, 400), color=(240, 240, 240))
    _write_page_json(
        p2,
        [_make_region(x1=30, y1=40, x2=180, y2=120, text="", translation="")],
        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
    )

    res = service.call_tool(
        "run_translate_from_boxes",
        {
            "image_paths": [str(p1), str(p2)],
            "output_dir": str(out_dir),
            "config_path": str(cfg_path),
            "draw_overlay": True,
            "use_gpu": False,
            "skip_translation": True,
        },
    )
    assert res["skip_translation"] is True
    assert res["configured_fonts"] == {
        "font_family": "Source Han Sans SC::Bold",
        "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
    }
    hints = res["render_hints"]
    assert hints["target_lang"] == "CHS"
    assert hints["font_family"] == "Source Han Sans SC::Bold"
    assert hints["outside_bubble_font_family"] == "toolboxHuaFeng-JF::Bold"
    assert hints["disable_auto_wrap"] is True
    assert hints["layout_mode"] == "balloon_fill"
    assert hints["page_font_consistency"] is True
    assert hints["remove_linebreak_punctuation"] is True
    assert hints["recommended_rerender_args"] == {
        "auto_scale_font": True,
        "apply_text_replacements": True,
    }
    assert "disable_auto_wrap=true" in hints["recommended_edit_rules"]
    assert "alignment" in hints["recommended_edit_rules"]

    from manga_translator.mcp_server import SERVER_INSTRUCTIONS

    assert "apply_text_replacements=true" in SERVER_INSTRUCTIONS
    assert "estimated_line_count" in SERVER_INSTRUCTIONS
    assert "configured_fonts.outside_bubble_font_family" in SERVER_INSTRUCTIONS
    assert "configured_fonts.font_family" in SERVER_INSTRUCTIONS

    # estimated_line_count is exposed in both get_book_texts and inspect_page
    book_texts = service.get_book_texts(str(book_dir), output_dir=str(out_dir))
    assert book_texts["pages"][0]["regions"][0]["estimated_line_count"] == 3
    assert res["succeeded"] == 2
    assert res["failed"] == 0
    # skip_translation=True marks non-empty pages as "inpainted" until agent writes translations
    assert res["pages"][0]["status"] == "inpainted"
    listed_pending = service.list_pages(str(book_dir), output_dir=str(out_dir))
    assert listed_pending["summary"] == {"translated": 0, "inpainted": 2, "detected": 0, "unprocessed": 0}
    assert listed_pending["pages"][0]["status"] == "inpainted"
    assert listed_pending["pages"][0]["translated_region_count"] == 0
    # P1-2: skip_translation passes save_info=None, never writes blank images into out_dir, and reports output_path=None
    assert res["pages"][0]["output_path"] is None
    assert not out_dir.exists()
    assert res["pages"][0]["overlay_path"].endswith("_source_overlay.jpg")
    assert Path(res["pages"][0]["overlay_path"]).is_file()

    params, items, passed_save_info = captured[0]
    assert passed_save_info is None
    passed_cfg = items[0][1]
    assert passed_cfg.translator.translator == Translator.original
    assert passed_cfg.translator.enable_post_translation_check is False
    assert passed_cfg.translator.convert_to_traditional is False
    assert passed_cfg.translator.convert_to_simplified is False
    assert passed_cfg.translator.extract_glossary is False
    assert passed_cfg.translator.no_text_lang_skip is True
    assert passed_cfg.render.renderer == Renderer.none
    assert passed_cfg.render.semantic_linebreak is False
    assert params["translator"]["translator"] == "original"
    assert params["render"]["renderer"] == "none"
    assert "post_dict" not in params

    # Both p1 (pre-existing) AND p2 (freshly captured before _run_text_rendering cleared ctx.bubble_mask)
    # preserve detect_bubble_mask and have skip_text_replacements=False / skip_font_scaling=False!
    for page_entry in res["pages"]:
        saved_doc = json.loads(Path(page_entry["json_path"]).read_text(encoding="utf-8"))
        saved_page = next(iter(saved_doc.values()))
        assert saved_page.get("detect_bubble_mask") == bubble_mask_b64
        assert saved_page.get("skip_text_replacements") is False
        assert saved_page.get("skip_font_scaling") is False
        assert saved_page.get("skip_translation_pending") is True

    # Agent writes its own translation via edit_regions and clears skip_translation_pending for p1 only
    edit_res = service.edit_regions(
        str(p1),
        operations=[{"region_id": 0, "translation": "早上好"}],
    )
    assert len(edit_res["updated"]) == 1
    insp = service.inspect_page(str(p1), draw_overlay=False)
    assert insp["status"] == "translated"
    assert insp["regions"][0]["translation"] == "早上好"
    assert insp["regions"][0]["estimated_line_count"] == 3
    listed_after_edit = service.list_pages(str(book_dir), output_dir=str(out_dir))
    assert listed_after_edit["summary"] == {"translated": 1, "inpainted": 1, "detected": 0, "unprocessed": 0}
    assert listed_after_edit["pages"][0]["status"] == "translated"
    assert listed_after_edit["pages"][0]["translated_region_count"] == 1
    assert listed_after_edit["pages"][1]["status"] == "inpainted"
    assert listed_after_edit["pages"][1]["translated_region_count"] == 0
    rerender_res = service.rerender_page(
        str(p1), output_dir=str(out_dir), auto_scale_font=True, apply_text_replacements=True
    )
    assert rerender_res["used_inpainted_base"] is True
    assert rerender_res["rendered_regions"] == 1
    assert rerender_res["synced_to_json"] is True
    assert Path(rerender_res["output_path"]).is_file()


def test_manage_glossary_list_read_create_merge_and_security(tmp_path: Path, monkeypatch):
    import yaml

    app_dir = tmp_path / "app"
    dict_dir = app_dir / "dict"
    dict_dir.mkdir(parents=True)
    cfg_dir = app_dir / "config"
    cfg_dir.mkdir(parents=True)

    monkeypatch.setattr("manga_translator.agent_service.get_application_dir", lambda: str(app_dir))

    # System prompt templates MUST be hidden from list and blocked from read/merge/create
    (dict_dir / "system_prompt_hq.yaml").write_text("system_prompt: internal\n", encoding="utf-8")
    (dict_dir / "glossary_extraction_prompt.yaml").write_text("glossary_extraction_prompt: internal\n", encoding="utf-8")
    (dict_dir / "ai_ocr_prompt.yaml").write_text("prompt: internal\n", encoding="utf-8")

    # Active YAML glossary
    ace_data = {
        "system_prompt": "不使用句号。\n使用直角引号「」。",
        "glossary": {
            "Person": [
                {
                    "original": "イーリス",
                    "aliases": [{"original": "イーリス", "translations": [{"text": "伊莉丝"}]}],
                    "overwrite": False,
                },
                {
                    "original": "エリク",
                    "aliases": [{"original": "エリク", "translations": [{"text": "埃里克"}]}],
                    "overwrite": True,
                },
            ],
            "Location": [],
            "Org": [],
            "Item": [],
            "Skill": [],
            "Creature": [],
        },
    }
    (dict_dir / "ace8.yaml").write_text(
        yaml.dump(ace_data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    # Legacy JSON glossary with translation_rules
    legacy_json = {
        "translation_rules": ["引号使用直角引号"],
        "glossary": {
            "Person": [{"original": "マゾカ", "translation": "玛佐卡"}],
            "Location": [],
            "Org": [],
            "Item": [],
            "Skill": [],
            "Creature": [],
        },
    }
    (dict_dir / "legacy_book.json").write_text(
        json.dumps(legacy_json, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # Broken YAML file is reported cleanly by list and refused by merge/read
    (dict_dir / "broken.yaml").write_text("system_prompt: \"unterminated\n  bad: [\n", encoding="utf-8")

    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(
        json.dumps({"translator": {"high_quality_prompt_path": "dict/ace8.yaml", "target_lang": "CHS"}}),
        encoding="utf-8",
    )

    # Even with allowed_roots restricted to a separate manga dir, manage_glossary safely operates inside dict/
    manga_dir = tmp_path / "manga"
    manga_dir.mkdir()
    service = AgentPageService(
        allowed_roots=[str(manga_dir)],
        default_config_path=str(cfg_path),
    )

    # 1. list
    listed = service.call_tool("manage_glossary", {"action": "list"})
    assert listed["active_glossary"] == "ace8.yaml"
    names = [g["name"] for g in listed["glossaries"]]
    assert names == ["ace8.yaml", "broken.yaml", "legacy_book.json"]
    ace_entry = next(g for g in listed["glossaries"] if g["name"] == "ace8.yaml")
    assert ace_entry["is_active"] is True
    assert ace_entry["term_count"] == 2
    assert ace_entry["has_system_prompt"] is True
    broken_entry = next(g for g in listed["glossaries"] if g["name"] == "broken.yaml")
    assert broken_entry["parse_error"] is True

    # 2. read default active glossary & legacy JSON
    read_active = service.manage_glossary(action="read")
    assert read_active["name"] == "ace8.yaml"
    assert read_active["is_active"] is True
    assert "直角引号" in read_active["system_prompt"]
    assert read_active["total_terms"] == 2

    read_legacy = service.manage_glossary(action="read", name="dict/legacy_book.json")
    assert read_legacy["name"] == "legacy_book.json"
    assert read_legacy["translation_rules"] == ["引号使用直角引号"]
    assert read_legacy["total_terms"] == 1

    # 3. create inherits active system_prompt cleanly without copying old terms
    created = service.manage_glossary(
        action="create",
        name="new_manga",
        terms=[{"original": "アリス", "translation": "爱丽丝", "category": "Person"}],
    )
    assert created["name"] == "new_manga.yaml"
    assert created["copied_rules_from"] == "ace8.yaml"
    assert created["has_system_prompt"] is True
    assert created["total_terms"] == 1
    new_read = service.manage_glossary(action="read", name="new_manga.yaml")
    assert new_read["system_prompt"] == ace_data["system_prompt"]
    assert new_read["glossary"]["Person"][0]["original"] == "アリス"

    # Creating existing file without overwrite_file fails
    with pytest.raises(FileExistsError):
        service.manage_glossary(action="create", name="new_manga.yaml")

    # 4. merge: adds new term, respects overwrite=False protection, appends alias on overwrite=True, backs up
    merged = service.manage_glossary(
        action="merge",
        terms=[
            {"original": "シーラ", "translation": "希拉", "category": "Person"},
            {"original": "イーリス", "translation": "被阻止改写", "category": "Person"},
            {
                "original": "エリク",
                "translation": "埃里克",
                "category": "Person",
                "aliases": [{"original": "エリク様", "translation": "埃里克大人"}],
            },
        ],
    )
    assert merged["name"] == "ace8.yaml"
    assert merged["changed"] is True
    assert [a["original"] for a in merged["added"]] == ["シーラ"]
    assert [u["original"] for u in merged["updated"]] == ["エリク"]
    assert merged["skipped"] == [{"category": "Person", "original": "イーリス", "reason": "exists_protected"}]
    assert merged["backup_path"] and Path(merged["backup_path"]).is_file()
    assert merged["total_terms"] == 3

    re_read = service.manage_glossary(action="read", name="ace8.yaml")
    assert re_read["system_prompt"] == ace_data["system_prompt"]
    erik = next(e for e in re_read["glossary"]["Person"] if e["original"] == "エリク")
    assert [a["original"] for a in erik["aliases"]] == ["エリク", "エリク様"]

    # update_existing=True updates legacy JSON entry cleanly
    merged_legacy = service.manage_glossary(
        action="merge",
        name="legacy_book.json",
        terms=[{"original": "マゾカ", "translation": "马佐卡", "category": "Person"}],
        update_existing=True,
    )
    assert merged_legacy["changed"] is True
    assert [u["original"] for u in merged_legacy["updated"]] == ["マゾカ"]
    assert service.manage_glossary(action="read", name="legacy_book.json")["glossary"]["Person"][0]["translation"] == "马佐卡"

    # 5. Security & validation guards
    with pytest.raises(PermissionError, match="system prompt"):
        service.manage_glossary(action="read", name="system_prompt_hq.yaml")
    with pytest.raises(PermissionError, match="system prompt"):
        service.manage_glossary(action="create", name="ai_ocr_prompt.yaml", overwrite_file=True)
    with pytest.raises(ValueError, match="Invalid glossary filename"):
        service.manage_glossary(action="read", name="../config/config.json")
    with pytest.raises(ValueError, match="Invalid glossary filename"):
        service.manage_glossary(action="create", name="sub/evil.yaml")
    with pytest.raises(ValueError, match="Unsupported glossary extension"):
        service.manage_glossary(action="read", name="pre_dict.txt")
    with pytest.raises(ValueError, match="malformed"):
        service.manage_glossary(
            action="merge",
            name="broken.yaml",
            terms=[{"original": "テスト", "translation": "测试", "category": "Item"}],
        )

    # render_hints helper exposes active_glossary and strips path-like font values
    from manga_translator.agent_service import (
        _build_skip_translation_render_hints,
        _extract_configured_fonts,
    )

    hints = _build_skip_translation_render_hints(
        {
            "translator": {"high_quality_prompt_path": "dict/ace8.yaml", "target_lang": "CHS"},
            "render": {
                "font_family": "Source Han Sans SC::Bold",
                "outside_bubble_font_family": "C:/Windows/Fonts/secret.ttf",
            },
        }
    )
    assert hints["active_glossary"] == "ace8.yaml"
    assert hints["font_family"] == "Source Han Sans SC::Bold"
    assert hints["outside_bubble_font_family"] == ""
    assert _extract_configured_fonts(
        {"render": {"font_family": "../evil.otf", "outside_bubble_font_family": "  HuaFeng::Regular  "}}
    ) == {"font_family": "", "outside_bubble_font_family": "HuaFeng::Regular"}


def test_rerender_page_persists_auto_scale_and_replacements_to_json(tmp_path: Path, monkeypatch):
    import manga_translator.rendering as rendering_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    p1 = _make_png(book_dir / "01.png", size=(400, 500), color=(240, 240, 240))
    _make_png(Path(get_inpainted_path(str(p1), create_dir=True)), size=(400, 500), color=(248, 248, 248))

    json_path = _write_page_json(
        p1,
        [
            _make_region(
                x1=80.0,
                y1=100.0,
                x2=200.0,
                y2=320.0,
                text="テスト……！？",
                translation="测试……！？",
                font_size=20,
                direction="v",
                extra={"font_family": ""},
            )
        ],
        extra_page_fields={
            "skip_font_scaling": False,
            "skip_text_replacements": False,
        },
    )

    styled_rich = {
        "version": 1,
        "blocks": [
            {
                "inlines": [
                    {"type": "run", "text": "测试︙︙"},
                    {"type": "tcy", "text": "！？"},
                ]
            }
        ],
    }

    async def fake_dispatch(
        img,
        text_regions,
        config=None,
        original_img=None,
        return_debug_img=False,
        skip_font_scaling=False,
        skip_text_replacements=False,
        render_alpha=None,
        bubble_mask=None,
        bubble_seams=None,
    ):
        for r in text_regions:
            if not skip_font_scaling:
                r.font_size = 44
                r.font_family = "Source Han Sans K"
                r.dst_points = np.array([[[90.0, 110.0], [190.0, 110.0], [190.0, 310.0], [90.0, 310.0]]])
            if not skip_text_replacements:
                r.translation_raw = "测试……！？"
                r.translation = "测试︙︙！？"
                r.translation_rich = styled_rich
        return img.copy()

    monkeypatch.setattr(rendering_mod, "dispatch", fake_dispatch)
    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # Default rerender (both False) does NOT mutate region fields in JSON
    r_noop = service.rerender_page(str(p1), output_dir=str(out_dir))
    assert r_noop["synced_to_json"] is False
    before_page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert before_page["regions"][0]["font_size"] == 20
    assert before_page["regions"][0]["translation"] == "测试……！？"

    # Initial render with auto_scale_font=True + apply_text_replacements=True persists layout & rich text to JSON
    r_sync = service.rerender_page(
        str(p1),
        output_dir=str(out_dir),
        auto_scale_font=True,
        apply_text_replacements=True,
    )
    assert r_sync["synced_to_json"] is True
    after_page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    reg = after_page["regions"][0]
    assert reg["font_size"] == 44
    assert reg["font_family"] == "Source Han Sans K"
    assert reg["translation"] == "测试︙︙！？"
    assert reg["translation_raw"] == "测试……！？"
    assert reg["translation_rich"] == styled_rich
    assert isinstance(reg.get("render_box_rect_local"), list) and len(reg["render_box_rect_local"]) == 4
    assert after_page["skip_font_scaling"] is True
    assert after_page["skip_text_replacements"] is True
    assert after_page["last_export_dir"] == os.path.normpath(str(out_dir))
    # Preserves mask_raw losslessly
    assert after_page["mask_raw"] == before_page["mask_raw"]

    # Follow-up default rerender preserves persisted 44px & rich text without reverting!
    r_follow = service.rerender_page(str(p1), output_dir=str(out_dir))
    assert r_follow["synced_to_json"] is False
    final_page = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert final_page["regions"][0]["font_size"] == 44
    assert final_page["regions"][0]["translation_rich"] == styled_rich


def test_inspect_page_crop_zoom_jpeg_matte_and_upscaled_re_inpaint(tmp_path: Path, monkeypatch):
    import manga_translator.manga_translator as mt_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    # RGBA source with transparent background + vivid blue small region to verify white matte & zoom
    p1 = book_dir / "rgba_page.png"
    p1.parent.mkdir(parents=True, exist_ok=True)
    rgba = Image.new("RGBA", (800, 1000), (0, 0, 0, 0))
    arr = np.array(rgba)
    arr[120:200, 140:220] = (30, 80, 220, 255)
    Image.fromarray(arr, mode="RGBA").save(p1, format="PNG")
    _write_page_json(
        p1,
        [_make_region(x1=140.0, y1=120.0, x2=220.0, y2=200.0, text="小字", translation="小字译文")],
        extra_page_fields={"original_width": 800, "original_height": 1000},
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)

    # 1. crop_region_id zooms small region up cleanly and attaches JPEG inline when include_image_data=True
    insp = service.inspect_page(
        str(p1), draw_overlay=False, overlay_on="source", crop_region_id=0, include_image_data=True
    )
    assert insp["crop_base_used"] == "source"
    assert Path(insp["crop_path"]).is_file()
    assert insp["crop_path"].endswith("_source_crop_r0.jpg")
    assert insp["_mcp_image_paths"] == [insp["crop_path"]]
    with Image.open(insp["crop_path"]) as crop_img:
        # Small ~152x152 padded crop is zoomed up (capped at 4x) and white-matted (not black)
        assert max(crop_img.size) >= 500
        corner_px = crop_img.getpixel((2, 2))
        assert min(corner_px) > 240  # transparent area composited over white

    # 2. MCP tools/call returns compact image/jpeg ImageContent for crop_bbox
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "inspect_page",
                "arguments": {
                    "image_path": str(p1),
                    "draw_overlay": False,
                    "overlay_on": "source",
                    "crop_bbox": [100, 100, 300, 260],
                    "include_image_data": True,
                },
            },
        }
    )
    assert resp["result"]["isError"] is False
    assert resp["result"]["content"][1]["mimeType"] == "image/jpeg"

    # 3. Validation guards on crop params
    with pytest.raises(ValueError, match="at most one"):
        service.inspect_page(str(p1), crop_region_id=0, crop_bbox=[10, 10, 100, 100])
    with pytest.raises(ValueError, match="not found"):
        service.inspect_page(str(p1), crop_region_id=9)
    with pytest.raises(ValueError, match="outside image bounds"):
        service.inspect_page(str(p1), crop_bbox=[900, 1100, 950, 1150])

    # 4. Upscaled project without editor_base: _draw_page_overlay_safe scales 2x boxes onto 1x output,
    #    and re_inpaint_page adopts 2x canvas size instead of clipping regions to 1x!
    p_up = _make_png(book_dir / "up.png", size=(200, 200), color=(230, 230, 230))
    _make_png(Path(get_inpainted_path(str(p_up), create_dir=True)), size=(400, 400), color=(240, 240, 240))
    reverted_out = _make_png(out_dir / "up.png", size=(200, 200), color=(20, 20, 20))
    _write_page_json(
        p_up,
        [_make_region(x1=240.0, y1=240.0, x2=360.0, y2=360.0, translation="右下角超分框")],
        extra_page_fields={
            "original_width": 200,
            "original_height": 200,
            "upscale_ratio": 2,
            "mask_raw": _make_b64_mask(400, 400, rect=(240, 240, 360, 360)),
            "mask_is_refined": True,
        },
    )
    _, _, _, up_page_data, _ = service._read_page_json_safe(str(p_up))
    ov_path = service._draw_page_overlay_safe(
        str(p_up), base_image_path=str(reverted_out), overlay_suffix="rendered", page_data=up_page_data
    )
    with Image.open(ov_path) as ov_img:
        ov_arr = np.asarray(ov_img)
    # 2x box [240..360] scaled by 0.5 lands at [120..180] on the 200x200 reverted output
    assert ov_arr.shape[:2] == (200, 200)
    assert int(ov_arr[115:185, 115:185].max()) > 200

    observed_inpaint_shapes = []

    class FakeUpscaleTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def _run_mask_refinement(self, cfg, ctx):
            return ctx.mask_raw

        async def _run_inpainting(self, cfg, ctx):
            observed_inpaint_shapes.append(ctx.img_rgb.shape[:2])
            return ctx.img_rgb.copy()

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeUpscaleTranslator)
    re_res = service.re_inpaint_page(str(p_up), output_dir=str(out_dir), use_gpu=False)
    assert observed_inpaint_shapes == [(400, 400)]
    assert re_res["image_size"] == [400, 400]


def test_detect_only_mask_alignment_and_glossary_edge_cases(tmp_path: Path, monkeypatch):
    import yaml
    from manga_translator.agent_service import (
        _is_detect_only_page,
        _resolve_active_glossary_name,
    )

    # P2-4: non-empty mask_raw clears detect_only state (aligned with beta dc722e92 ExportService)
    assert _is_detect_only_page({"detect_only": True, "regions": [{"translation": ""}]}) is True
    assert (
        _is_detect_only_page(
            {
                "detect_only": True,
                "mask_raw": _make_b64_mask(80, 80, rect=(10, 10, 30, 30)),
                "regions": [{"translation": ""}],
            }
        )
        is False
    )
    # All-zero mask still remains detect_only
    zero_mask = np.zeros((80, 80), dtype=np.uint8)
    ok, zbuf = cv2.imencode(".png", zero_mask)
    assert ok
    zero_b64 = base64.b64encode(zbuf.tobytes()).decode("ascii")
    assert (
        _is_detect_only_page(
            {"detect_only": True, "mask_raw": zero_b64, "regions": [{"translation": ""}]}
        )
        is True
    )

    # P2-5: bare filename, extension fallback, Windows reserved device names, and same-batch duplicate merge
    app_dir = tmp_path / "app"
    dict_dir = app_dir / "dict"
    dict_dir.mkdir(parents=True)
    (dict_dir / "book.yaml").write_text(
        yaml.dump({"system_prompt": "规则", "glossary": {"Person": []}}, allow_unicode=True),
        encoding="utf-8",
    )
    monkeypatch.setattr("manga_translator.agent_service.get_application_dir", lambda: str(app_dir))

    # Bare filename without dict/ prefix resolves cleanly
    assert _resolve_active_glossary_name({"translator": {"high_quality_prompt_path": "book.yaml"}}) == "book.yaml"
    # Extension fallback (config points to legacy book.json while book.yaml exists)
    assert _resolve_active_glossary_name({"translator": {"high_quality_prompt_path": "dict/book.json"}}) == "book.yaml"

    service = AgentPageService()
    for bad_name in ("CON.yaml", "nul.json", "com1.yaml", "aux.yml", "trail .yaml", "bad\x01.yaml"):
        with pytest.raises(ValueError, match="Invalid glossary filename"):
            service.manage_glossary(action="create", name=bad_name)

    # Same-batch duplicate original merges both aliases into the newly created entry cleanly
    merged = service.manage_glossary(
        action="merge",
        name="book.yaml",
        terms=[
            {"original": "アリス", "translation": "爱丽丝", "category": "Person"},
            {
                "original": "アリス",
                "translation": "爱丽丝",
                "category": "Person",
                "aliases": [{"original": "アリスちゃん", "translation": "小爱丽丝"}],
            },
        ],
    )
    assert merged["changed"] is True
    assert len(merged["added"]) == 1
    assert merged["skipped"] == []
    read_back = service.manage_glossary(action="read", name="book.yaml")
    alice = read_back["glossary"]["Person"][0]
    assert [a["original"] for a in alice["aliases"]] == ["アリス", "アリスちゃん"]


def test_mcp_tool_schemas_health_annotations_and_budget():
    # Inspired by Koharu's schema & context-budget guards:
    # 1. Every tool schema is fully inlined (no $ref), has object properties (LM Studio compat),
    #    carries standard MCP ToolAnnotations, and stays within a compact token budget.
    serialized_total = 0
    read_only_tools = {"list_pages", "get_book_texts", "inspect_page", "list_fonts"}

    for tool in AGENT_TOOL_DEFINITIONS:
        name = tool["name"]
        schema = tool["inputSchema"]
        schema_str = json.dumps(schema, ensure_ascii=False)
        assert '"$ref"' not in schema_str, f"{name} contains $ref"
        assert schema.get("type") == "object"
        assert isinstance(schema.get("properties"), dict), f"{name} missing properties dict"

        ann = tool.get("annotations")
        assert isinstance(ann, dict), f"{name} missing MCP annotations"
        assert isinstance(ann.get("title"), str) and ann["title"]
        for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann.get(key), bool), f"{name} missing bool annotation {key}"
        assert ann["readOnlyHint"] is (name in read_only_tools), f"{name} readOnlyHint mismatch"
        serialized_total += len(tool["description"]) + len(schema_str)

    assert serialized_total < 32_000, f"Tool definitions bloated to {serialized_total} chars"

    # OpenAI function-calling export cleanly excludes MCP-only annotations
    openai_defs = get_openai_tool_definitions()
    assert len(openai_defs) == len(AGENT_TOOL_DEFINITIONS)
    for item in openai_defs:
        assert "annotations" not in item["function"]
        assert "parameters" in item["function"]


def test_mcp_progress_notifications_over_streams_and_phases(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod

    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png", size=(240, 320))
    p2 = _make_png(book_dir / "02.png", size=(240, 320))

    class FakeProgressTranslator:
        def __init__(self, params=None):
            self.params = params or {}
            self._progress_hooks = []
            self._file_completed_hooks = []

        def add_progress_hook(self, hook):
            self._progress_hooks.append(hook)

        def add_file_completed_hook(self, hook):
            self._file_completed_hooks.append(hook)

        async def translate_batch(self, items, save_info=None):
            out = []
            total = len(items)
            for idx, (img_path, _cfg) in enumerate(items, start=1):
                for ph in self._progress_hooks:
                    await ph("detection", False)
                _write_page_json(
                    Path(img_path),
                    [_make_region(text="", translation="")],
                    extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
                )
                ctx = SimpleNamespace(image_name=img_path, success=True, skipped=False)
                for fh in self._file_completed_hooks:
                    fh(ctx)
                for ph in self._progress_hooks:
                    await ph(f"batch:{idx}:{idx}:{total}:0:0", False)
                out.append(ctx)
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeProgressTranslator)

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)

    # 1. Over serve_streams with _meta.progressToken: notifications/progress arrive BEFORE the final response
    req_with_token = {
        "jsonrpc": "2.0",
        "id": 42,
        "method": "tools/call",
        "params": {
            "name": "run_detect",
            "arguments": {"image_paths": [str(p1), str(p2)], "draw_overlay": False, "use_gpu": False},
            "_meta": {"progressToken": "tok-detect-2"},
        },
    }
    in_buf = io.BytesIO((json.dumps(req_with_token) + "\n").encode("utf-8"))
    out_buf = io.BytesIO()
    assert server.serve_streams(in_buf, out_buf) == 0

    frames = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
    notifs = [f for f in frames if f.get("method") == "notifications/progress"]
    responses = [f for f in frames if f.get("id") == 42]
    assert len(responses) == 1 and responses[0]["result"]["isError"] is False
    # Final frame must be the JSON-RPC response, preceded by progress notifications
    assert frames[-1]["id"] == 42
    assert len(notifs) >= 4
    progress_values = [n["params"]["progress"] for n in notifs]
    assert progress_values[0] == 0
    assert progress_values[-1] == 2
    # Monotonically increasing progress & exact token echo
    assert all(a < b for a, b in zip(progress_values, progress_values[1:]))
    assert all(n["params"]["progressToken"] == "tok-detect-2" for n in notifs)
    assert all(n["params"]["total"] == 2 for n in notifs)
    assert any("01.png" in n["params"].get("message", "") for n in notifs)
    assert any("detection" in n["params"].get("message", "") for n in notifs)

    # 2. Without progressToken (or invalid boolean progressToken), zero notifications are emitted
    emitted_none: list[dict] = []
    resp_no_tok = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 43,
            "method": "tools/call",
            "params": {
                "name": "run_detect",
                "arguments": {"image_paths": [str(p1)], "draw_overlay": False, "use_gpu": False},
                "_meta": {"progressToken": True},
            },
        },
        emit_notification=emitted_none.append,
    )
    assert resp_no_tok["result"]["isError"] is False
    assert emitted_none == []

    # 3. re_inpaint_page emits 0..3 / 3 progress updates cleanly
    out_dir = tmp_path / "out"
    p_inp = _make_png(book_dir / "03.png", size=(240, 320))
    _write_page_json(p_inp, [_make_region(translation="重修测试")])

    class FakeInpaintProgressTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def _run_mask_refinement(self, cfg, ctx):
            return ctx.mask_raw

        async def _run_inpainting(self, cfg, ctx):
            return ctx.img_rgb.copy()

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeInpaintProgressTranslator)
    inpaint_notifs: list[dict] = []
    resp_inp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 44,
            "method": "tools/call",
            "params": {
                "name": "re_inpaint_page",
                "arguments": {"image_path": str(p_inp), "output_dir": str(out_dir), "use_gpu": False},
                "_meta": {"progressToken": 77},
            },
        },
        emit_notification=inpaint_notifs.append,
    )
    assert resp_inp["result"]["isError"] is False
    assert [n["params"]["progress"] for n in inpaint_notifs] == [0, 1, 2, 3]
    assert all(n["params"]["progressToken"] == 77 and n["params"]["total"] == 3 for n in inpaint_notifs)


def test_dotenv_hot_reload_on_mtime_preserves_external_overrides(tmp_path: Path, monkeypatch):
    from manga_translator.agent_service import (
        APP_DOTENV_PATH_ENV,
        _prepare_phase2_runtime_env,
        _reset_dotenv_reload_state,
        _sync_dotenv_file_into_environ,
    )

    env_file = tmp_path / ".env"
    env_file.write_text(
        'TEST_MTU_KEY="v1"\nTEST_MTU_REMOVED="old"\nTEST_MTU_PINNED="from-file-1"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr("manga_translator.agent_service.get_application_dir", lambda: str(tmp_path))
    monkeypatch.setenv(APP_DOTENV_PATH_ENV, str(env_file))
    monkeypatch.delenv("TEST_MTU_KEY", raising=False)
    monkeypatch.delenv("TEST_MTU_REMOVED", raising=False)
    monkeypatch.delenv("TEST_MTU_ADDED", raising=False)
    monkeypatch.setenv("TEST_MTU_PINNED", "from-shell")
    _reset_dotenv_reload_state()

    try:
        # Initial load picks up file keys without clobbering externally pinned key
        _prepare_phase2_runtime_env({})
        assert os.environ.get("TEST_MTU_KEY") == "v1"
        assert os.environ.get("TEST_MTU_REMOVED") == "old"
        assert os.environ.get("TEST_MTU_PINNED") == "from-shell"

        # Unchanged file is a fast no-op
        assert _sync_dotenv_file_into_environ(str(env_file)) is False

        # Modify .env (update key, add key, delete key, change pinned key) and advance mtime
        env_file.write_text(
            'TEST_MTU_KEY="v2"\nTEST_MTU_ADDED="new-val"\nTEST_MTU_PINNED="from-file-2"\n',
            encoding="utf-8",
        )
        st = os.stat(env_file)
        os.utime(env_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

        _prepare_phase2_runtime_env({})
        assert os.environ.get("TEST_MTU_KEY") == "v2"
        assert os.environ.get("TEST_MTU_ADDED") == "new-val"
        assert "TEST_MTU_REMOVED" not in os.environ
        assert os.environ.get("TEST_MTU_PINNED") == "from-shell"
    finally:
        for k in ("TEST_MTU_KEY", "TEST_MTU_REMOVED", "TEST_MTU_ADDED"):
            os.environ.pop(k, None)
        _reset_dotenv_reload_state()


def test_rerender_page_reports_missing_font_fallback_warnings(tmp_path: Path):
    src = tmp_path / "001.png"
    out_dir = tmp_path / "out"
    Image.new("RGB", (240, 240), (255, 255, 255)).save(src)
    inp = Path(get_inpainted_path(str(src), create_dir=True))
    Image.new("RGB", (240, 240), (255, 255, 255)).save(inp)

    json_path = Path(get_json_path(str(src), create_dir=True))
    missing_family = "DefinitelyMissingMangaFontXYZ::Bold"
    doc = {
        str(src): {
            "regions": [
                {
                    "lines": [[[30, 30], [180, 30], [180, 120], [30, 120]]],
                    "text": "テスト",
                    "texts": ["テスト"],
                    "translation": "测试文本",
                    "font_size": 24,
                    "font_family": missing_family,
                    "fg_colors": [0, 0, 0],
                    "bg_colors": [255, 255, 255],
                    "direction": "h",
                    "alignment": "center",
                    "angle": 0,
                    "target_lang": "CHS",
                }
            ],
            "original_width": 240,
            "original_height": 240,
        }
    }
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"render": {"renderer": "default", "font_family": "Arial"}, "cli": {"format": "png"}}),
        encoding="utf-8",
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)], default_config_path=str(cfg_path))
    res = service.rerender_page(str(src), output_dir=str(out_dir), auto_scale_font=False)
    assert os.path.isfile(res["output_path"])
    assert "missing_fonts" in res
    assert any(item["requested"] == missing_family for item in res["missing_fonts"])
    assert "warnings" in res and any(missing_family in w for w in res["warnings"])
    assert missing_family in res.get("warning", "")


def test_mcp_instructions_confirmation_two_way_review_and_ai_setup_prompt_locales(tmp_path: Path):
    from manga_translator.mcp_server import SERVER_INSTRUCTIONS, build_ai_install_prompt

    # SERVER_INSTRUCTIONS includes pre-flight confirmation, two-way box review, and font warning guidance
    assert "WORKFLOW CONFIRMATION RULE" in SERVER_INSTRUCTIONS
    assert "skip_translation=false" in SERVER_INSTRUCTIONS
    assert "skip_translation=true" in SERVER_INSTRUCTIONS
    assert "missed dialogue" in SERVER_INSTRUCTIONS
    assert "missing_fonts" in SERVER_INSTRUCTIONS
    assert "NEVER silently reuse" in SERVER_INSTRUCTIONS
    assert "FINAL SUMMARY RULE" in SERVER_INSTRUCTIONS
    assert "NEVER merge book-specific" in SERVER_INSTRUCTIONS

    # build_ai_install_prompt embeds valid JSON snippet in both zh and en
    for lang in ("zh", "en"):
        prompt = build_ai_install_prompt(allowed_roots=[str(tmp_path)], cwd=str(ROOT), language=lang)
        assert '"manga-translator-ui"' in prompt
        assert "TORCH_ROCM" not in prompt

    # All desktop locale files define the new AI setup prompt keys with valid {config_json} and {tool_count} placeholders
    from manga_translator.mcp_server import get_mcp_tool_count

    tool_count = get_mcp_tool_count()
    locales_dir = ROOT / "desktop_qt_ui" / "locales"
    required_keys = {
        "Copy AI Setup Prompt",
        "MCP AI Prompt Copied",
        "MCP AI Install Prompt Template",
    }
    for path in sorted(locales_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert required_keys.issubset(data.keys()), f"Missing keys in {path.name}"
        rendered = data["MCP AI Install Prompt Template"].format(
            config_json='{"ok": true}',
            tool_count=tool_count,
        )
        assert '{"ok": true}' in rendered, f"Placeholder missing in {path.name}"
        assert str(tool_count) in rendered, f"Tool count missing in {path.name}"


def test_edit_regions_add_is_block_box_and_style_edits_invalidate_stale_render_box(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p_det = _make_png(book_dir / "det.png", size=(400, 600))
    json_det = _write_page_json(
        p_det,
        [_make_region(x1=20, y1=20, x2=100, y2=100, text="", translation="")],
        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
    )

    p_tr = _make_png(book_dir / "tr.png", size=(400, 600))
    reg_auto = _make_region(x1=40, y1=40, x2=240, y2=120, text="後記", translation="后记正文")
    reg_auto["render_box_rect_local"] = [-60.0, -25.0, 60.0, 25.0]
    reg_custom = _make_region(x1=40, y1=200, x2=240, y2=300, text="注", translation="自定义框")
    reg_custom["render_box_rect_local"] = [-90.0, -40.0, 90.0, 40.0]
    reg_custom["white_frame_rect_local"] = [-90.0, -40.0, 90.0, 40.0]
    reg_custom["has_custom_white_frame"] = True
    json_tr = _write_page_json(p_tr, [reg_auto, reg_custom])

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # 1. Manually added detect_only box gets is_block_box=True so run_translate_from_boxes estimates line counts
    service.edit_regions(
        str(p_det),
        operations=[{"action": "add", "bbox": [150, 150, 230, 320]}],
    )
    det_page = next(iter(json.loads(json_det.read_text(encoding="utf-8")).values()))
    assert det_page["regions"][1]["is_block_box"] is True
    assert "has_custom_white_frame" not in det_page["regions"][1]

    # 2. Updating alignment/font_family clears stale auto render_box_rect_local, while preserving custom white frames
    service.edit_regions(
        str(p_tr),
        operations=[
            {"region_id": 0, "alignment": "left", "font_family": "Source Han Sans K"},
            {"region_id": 1, "alignment": "left", "font_family": "Source Han Sans K"},
        ],
    )
    tr_page = next(iter(json.loads(json_tr.read_text(encoding="utf-8")).values()))
    assert "render_box_rect_local" not in tr_page["regions"][0]
    assert tr_page["regions"][1]["render_box_rect_local"] == [-90.0, -40.0, 90.0, 40.0]


def test_inspect_page_crop_bbox_distinct_filenames_and_semitransparent_overlay_badge(tmp_path: Path):
    book_dir = tmp_path / "manga"
    p1 = book_dir / "page_010.png"
    p1.parent.mkdir(parents=True, exist_ok=True)
    # Draw high-contrast vertical stripes right above region #0 where its badge sits
    img_arr = np.full((500, 500, 3), 245, dtype=np.uint8)
    for x in range(60, 220, 4):
        img_arr[40:100, x : x + 2] = (10, 10, 10)
    Image.fromarray(img_arr, mode="RGB").save(p1, format="PNG")
    _write_page_json(
        p1,
        [_make_region(x1=80, y1=100, x2=240, y2=220, text="台詞", translation="台词")],
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # 1. Two crop_bbox calls on the same page write distinct coordinate-tagged files without clobbering
    c1 = service.inspect_page(str(p1), draw_overlay=False, overlay_on="source", crop_bbox=[10, 20, 180, 200])
    c2 = service.inspect_page(str(p1), draw_overlay=False, overlay_on="source", crop_bbox=[200, 220, 450, 460])
    assert c1["crop_path"] != c2["crop_path"]
    assert c1["crop_path"].endswith("_source_crop_10_20_180_200.jpg")
    assert c2["crop_path"].endswith("_source_crop_200_220_450_460.jpg")
    assert Path(c1["crop_path"]).is_file()
    assert Path(c2["crop_path"]).is_file()

    # 2. Semi-transparent badge allows underlying dark/light stripes to remain distinguishable
    ov = service.inspect_page(str(p1), draw_overlay=True, overlay_on="source")
    ov_arr = np.asarray(Image.open(ov["overlay_path"]).convert("RGB"))
    # Badge sits just above y=100 starting at x=80; inspect top strip of badge interior (above '#0' glyph)
    badge_strip = ov_arr[74:78, 84:112]
    # Because underlying stripes alternate 10 vs 245, alpha=0.65 yields ~82px luminance contrast
    # (strictly between opaque 0 and unblended 235)
    lum = badge_strip.mean(axis=2)
    contrast = float(lum.max() - lum.min())
    assert 30.0 < contrast < 160.0


def test_rerender_blank_page_no_warning_and_rewrap_preserves_clean_translation_raw(
    tmp_path: Path, monkeypatch
):
    import manga_translator.rendering as rendering_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"render": {"renderer": "default"}, "cli": {"format": "png"}}),
        encoding="utf-8",
    )

    # 1. Blank page (0 regions) with no inpainted base must NOT emit a spurious inpainted-base warning
    p_blank = _make_png(book_dir / "page_002.png", size=(300, 400), color=(255, 255, 255))
    _write_page_json(p_blank, [], extra_page_fields={"original_width": 300, "original_height": 400})

    service = AgentPageService(allowed_roots=[str(tmp_path)], default_config_path=str(cfg_path))
    res_blank = service.rerender_page(str(p_blank), output_dir=str(out_dir))
    assert res_blank["rendered_regions"] == 0
    assert "warning" not in res_blank
    assert "warnings" not in res_blank

    # 2. Auto-scale rewrap reports rewrapped_regions and keeps translation_raw free of layout-inserted [BR]
    p_cover = _make_png(book_dir / "page_001.png", size=(400, 500))
    _make_png(Path(get_inpainted_path(str(p_cover), create_dir=True)), size=(400, 500))
    json_cover = _write_page_json(
        p_cover,
        [
            _make_region(
                x1=20,
                y1=40,
                x2=380,
                y2=110,
                text="表紙タイトル",
                translation="萝洁大人的丸吞多贝克斯眷属化计划",
            )
        ],
        extra_page_fields={"skip_translation_pending": True},
    )

    async def fake_rewrap_dispatch(
        img,
        text_regions,
        config=None,
        original_img=None,
        return_debug_img=False,
        skip_font_scaling=False,
        skip_text_replacements=False,
        render_alpha=None,
        bubble_mask=None,
        bubble_seams=None,
    ):
        for r in text_regions:
            if not skip_font_scaling:
                r.font_size = 96
                r.translation = "萝洁大人的丸吞多[BR]贝克斯眷属化计划"
                r.translation_raw = "萝洁大人的丸吞多[BR]贝克斯眷属化计划"
                r.dst_points = np.array([[[20.0, 40.0], [380.0, 40.0], [380.0, 140.0], [20.0, 140.0]]])
        return img.copy()

    monkeypatch.setattr(rendering_mod, "dispatch", fake_rewrap_dispatch)
    res_cover = service.rerender_page(
        str(p_cover),
        output_dir=str(out_dir),
        auto_scale_font=True,
        apply_text_replacements=True,
    )
    assert res_cover["rewrapped_regions"] == [0]
    saved_cover = next(iter(json.loads(json_cover.read_text(encoding="utf-8")).values()))
    assert saved_cover.get("skip_translation_pending") is None
    assert saved_cover["regions"][0]["translation"] == "萝洁大人的丸吞多[BR]贝克斯眷属化计划"
    assert saved_cover["regions"][0]["translation_raw"] == "萝洁大人的丸吞多贝克斯眷属化计划"

    # 3. Default rerender (auto_scale_font=False) also clears skip_translation_pending when rendering as-is
    p_asis = _make_png(book_dir / "page_003.png", size=(300, 400))
    _make_png(Path(get_inpainted_path(str(p_asis), create_dir=True)), size=(300, 400))
    json_asis = _write_page_json(
        p_asis,
        [_make_region(x1=20, y1=20, x2=180, y2=80, text="OK", translation="OK")],
        extra_page_fields={"skip_translation_pending": True},
    )
    res_asis = service.rerender_page(str(p_asis), output_dir=str(out_dir), auto_scale_font=False)
    assert res_asis["rendered_regions"] == 1
    assert "rewrapped_regions" not in res_asis
    saved_asis = next(iter(json.loads(json_asis.read_text(encoding="utf-8")).values()))
    assert "skip_translation_pending" not in saved_asis
    assert service.inspect_page(str(p_asis), draw_overlay=False)["status"] == "translated"


def test_manage_glossary_yaml_literal_block_and_server_instructions_updates(tmp_path: Path, monkeypatch):
    import manga_translator.agent_service as ag_mod
    from manga_translator.mcp_server import SERVER_INSTRUCTIONS

    dict_dir = tmp_path / "dict"
    dict_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ag_mod, "_get_glossary_dict_dir", lambda: str(dict_dir))

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"translator": {}}), encoding="utf-8")

    service = AgentPageService(allowed_roots=[str(tmp_path)], default_config_path=str(cfg_path))
    multiline_prompt = "翻译规则：\n1. 省略号统一使用单字符 …\n2. 波浪号统一使用 ~\n"
    res = service.manage_glossary(
        action="create",
        name="book_rules.yaml",
        system_prompt=multiline_prompt,
    )
    yaml_text = Path(res["path"]).read_text(encoding="utf-8")
    assert "system_prompt: |" in yaml_text
    reloaded = service.manage_glossary(action="read", name="book_rules.yaml")
    assert reloaded["system_prompt"] == multiline_prompt

    # SERVER_INSTRUCTIONS includes reading-order region_id note, dense-page source check,
    # rewrapped_regions, and semantic SFX/panting guardrails (no back-filling filtered SFX)
    assert "re-sorts region_id" in SERVER_INSTRUCTIONS
    assert "rewrapped_regions" in SERVER_INSTRUCTIONS
    assert "copyright/credits/TOC" in SERVER_INSTRUCTIONS
    assert "judge by MEANING rather than bubble borders" in SERVER_INSTRUCTIONS
    assert "NEVER back-fill filtered sibling SFX bubbles" in SERVER_INSTRUCTIONS
    assert "manual desktop editing" in SERVER_INSTRUCTIONS
    assert "colophon/copyright/afterword/TOC/character profiles" in SERVER_INSTRUCTIONS
    assert "auto_scale_font=false" in SERVER_INSTRUCTIONS
    assert "missing_glyphs" in SERVER_INSTRUCTIONS
    assert "overlapping_regions" in SERVER_INSTRUCTIONS
    assert "low_contrast_regions" in SERVER_INSTRUCTIONS


def test_rerender_page_quality_diagnostics_glyphs_overlap_and_contrast(tmp_path: Path, monkeypatch):
    import manga_translator.rendering as rendering_mod
    import manga_translator.rendering.text_render._glyphs as glyphs_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"render": {"renderer": "default", "font_family": "Source Han Sans K"}, "cli": {"format": "png"}}),
        encoding="utf-8",
    )

    # Composite inpainted base with distinct regions:
    # - top half (y 0..250): solid white bubble (252,252,252)
    # - bottom-left (y 260..460, x 0..250): solid black diamond (10,10,10)
    # - bottom-right (y 260..460, x 260..500): textured medium-gray art (should NOT false-positive on white+black stroke)
    p1 = _make_png(book_dir / "diag.png", size=(500, 500), color=(252, 252, 252))
    inp_path = Path(get_inpainted_path(str(p1), create_dir=True))
    base_arr = np.full((500, 500, 3), 252, dtype=np.uint8)
    base_arr[260:480, 10:240] = (10, 10, 10)
    for y in range(260, 480, 4):
        base_arr[y : y + 2, 260:490] = (90, 90, 90)
        base_arr[y + 2 : y + 4, 260:490] = (180, 180, 180)
    Image.fromarray(base_arr, mode="RGB").save(inp_path, format="PNG")

    # Region #0: white text on solid white bubble + unrenderable glyph ('♥' simulated missing in font) -> low_contrast + missing_glyphs
    r0 = _make_region(x1=30, y1=30, x2=180, y2=150, text="テスト", translation="白字测试♥")
    r0["fg_colors"] = [254, 254, 254]
    r0["font_color"] = "#fefefe"
    r0["bg_colors"] = [0, 0, 0]

    # Region #1: normal black text on white bubble, placed to overlap #0 after render -> overlapping_regions only
    r1 = _make_region(x1=120, y1=60, x2=280, y2=180, text="重なり", translation="正常黑字")
    r1["fg_colors"] = [0, 0, 0]
    r1["font_color"] = "#000000"
    r1["bg_colors"] = [255, 255, 255]

    # Region #2: black text on solid black diamond -> low_contrast (color inversion)
    r2 = _make_region(x1=30, y1=290, x2=200, y2=430, text="昏睡", translation="昏睡")
    r2["fg_colors"] = [5, 5, 5]
    r2["font_color"] = "#050505"
    r2["bg_colors"] = [255, 255, 255]

    # Region #3: white text with black stroke on textured gray art -> MUST NOT trigger any false positive
    r3 = _make_region(x1=280, y1=290, x2=470, y2=430, text="背景字", translation="正常白字描边")
    r3["fg_colors"] = [255, 255, 255]
    r3["font_color"] = "#ffffff"
    r3["bg_colors"] = [0, 0, 0]
    r3["stroke_width"] = 0.08

    # Region #4: gray text with zero stroke on uniform mid-gray patch -> low_fg_and_stroke_contrast
    base_arr[20:140, 320:480] = (132, 132, 132)
    Image.fromarray(base_arr, mode="RGB").save(inp_path, format="PNG")
    r4 = _make_region(x1=330, y1=30, x2=470, y2=130, text="灰字", translation="灰字无描边")
    r4["fg_colors"] = [128, 128, 128]
    r4["font_color"] = "#808080"
    r4["bg_colors"] = [0, 0, 0]
    r4["stroke_width"] = 0.0

    _write_page_json(p1, [r0, r1, r2, r3, r4])

    orig_glyph_probe = glyphs_mod._glyph_spec_via_layout

    def fake_glyph_probe(cdpt: str, font_size: int):
        if cdpt == "♥":
            return None
        return orig_glyph_probe(cdpt, font_size)

    monkeypatch.setattr(glyphs_mod, "_glyph_spec_via_layout", fake_glyph_probe)

    async def fake_dispatch(img, text_regions, config=None, **kwargs):
        # Assign realistic world dst_points matching each box
        for b in text_regions:
            b.dst_points = b.min_rect
        return img.copy()

    monkeypatch.setattr(rendering_mod, "dispatch", fake_dispatch)
    service = AgentPageService(allowed_roots=[str(tmp_path)], default_config_path=str(cfg_path))
    res = service.rerender_page(str(p1), output_dir=str(out_dir), auto_scale_font=False)

    # 1. missing_glyphs catches missing '♥' on region #0 only (while real Qt probe passes all normal chars)
    assert "missing_glyphs" in res
    assert len(res["missing_glyphs"]) == 1
    assert res["missing_glyphs"][0]["region_id"] == 0
    assert res["missing_glyphs"][0]["chars"] == ["♥"]

    # 2. overlapping_regions catches #0 <-> #1 overlap only
    assert "overlapping_regions" in res
    assert len(res["overlapping_regions"]) == 1
    assert res["overlapping_regions"][0]["region_ids"] == [0, 1]
    assert res["overlapping_regions"][0]["overlap_ratio"] >= 0.2

    # 3. low_contrast_regions catches #0 (white on white), #2 (black on black), and #4 (no-stroke gray), NOT #1 or #3
    assert "low_contrast_regions" in res
    lc_ids = {item["region_id"]: item["reason"] for item in res["low_contrast_regions"]}
    assert lc_ids == {
        0: "fg_matches_solid_bubble_bg",
        2: "fg_matches_solid_bubble_bg",
        4: "low_fg_and_stroke_contrast",
    }
    assert any("unrenderable glyph" in w for w in res["warnings"])
    assert any("overlap" in w for w in res["warnings"])
    assert any("low text-to-background contrast" in w for w in res["warnings"])

    # Clean page with normal black-on-white non-overlapping text emits zero quality alerts
    p_clean = _make_png(book_dir / "clean.png", size=(400, 400), color=(255, 255, 255))
    _make_png(Path(get_inpainted_path(str(p_clean), create_dir=True)), size=(400, 400), color=(255, 255, 255))
    _write_page_json(
        p_clean,
        [
            _make_region(x1=20, y1=20, x2=160, y2=120, text="一", translation="正常对白一"),
            _make_region(x1=220, y1=200, x2=380, y2=320, text="二", translation="正常对白二♡"),
        ],
    )
    res_clean = service.rerender_page(str(p_clean), output_dir=str(out_dir), auto_scale_font=False)
    assert "missing_glyphs" not in res_clean
    assert "overlapping_regions" not in res_clean
    assert "low_contrast_regions" not in res_clean
    assert "warnings" not in res_clean


def test_rerender_page_batch_mode_issue_summary_and_validation(tmp_path: Path, monkeypatch):
    import manga_translator.rendering as rendering_mod
    import manga_translator.rendering.text_render._glyphs as glyphs_mod

    book_dir = tmp_path / "manga"
    out_dir = tmp_path / "out"
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"render": {"renderer": "default", "font_family": "Source Han Sans SC"}}),
        encoding="utf-8",
    )

    p_clean = _make_png(book_dir / "01_clean.png", size=(400, 400), color=(255, 255, 255))
    _make_png(Path(get_inpainted_path(str(p_clean), create_dir=True)), size=(400, 400), color=(255, 255, 255))
    _write_page_json(
        p_clean,
        [_make_region(x1=30, y1=30, x2=180, y2=140, text="一", translation="正常对白")],
    )

    p_issue = _make_png(book_dir / "02_issue.png", size=(400, 400), color=(255, 255, 255))
    _make_png(Path(get_inpainted_path(str(p_issue), create_dir=True)), size=(400, 400), color=(255, 255, 255))
    r_bad = _make_region(x1=40, y1=40, x2=200, y2=160, text="二", translation="白字♥")
    r_bad["fg_colors"] = [255, 255, 255]
    r_bad["font_color"] = "#ffffff"
    r_bad["bg_colors"] = [255, 255, 255]
    r_ov = _make_region(x1=100, y1=60, x2=260, y2=180, text="三", translation="重叠")
    _write_page_json(p_issue, [r_bad, r_ov])

    # Page missing _translations.json triggers per-page error isolation without aborting the batch
    p_missing_json = _make_png(book_dir / "03_no_json.png", size=(400, 400), color=(255, 255, 255))

    orig_glyph_probe = glyphs_mod._glyph_spec_via_layout

    def fake_glyph_probe(cdpt: str, font_size: int):
        if cdpt == "♥":
            return None
        return orig_glyph_probe(cdpt, font_size)

    monkeypatch.setattr(glyphs_mod, "_glyph_spec_via_layout", fake_glyph_probe)

    async def fake_dispatch(img, text_regions, config=None, **kwargs):
        for b in text_regions:
            b.dst_points = b.min_rect
        return img.copy()

    monkeypatch.setattr(rendering_mod, "dispatch", fake_dispatch)

    service = AgentPageService(allowed_roots=[str(tmp_path)], default_config_path=str(cfg_path))
    server = MangaTranslatorMcpServer(service)

    # 1. Batch call via MCP serve_streams emits progress 0..3/3 and compact issue_pages summary
    req = {
        "jsonrpc": "2.0",
        "id": 90,
        "method": "tools/call",
        "params": {
            "name": "rerender_page",
            "arguments": {
                "image_paths": [str(p_clean), str(p_issue), str(p_missing_json)],
                "output_dir": str(out_dir),
                "draw_overlay": True,
            },
            "_meta": {"progressToken": "tok-rerender-batch"},
        },
    }
    out_buf = io.BytesIO()
    assert server.serve_streams(io.BytesIO((json.dumps(req) + "\n").encode("utf-8")), out_buf) == 0
    frames = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
    notifs = [f for f in frames if f.get("method") == "notifications/progress"]
    assert [n["params"]["progress"] for n in notifs] == [0, 1, 2, 3]
    assert all(n["params"]["total"] == 3 for n in notifs)

    resp = next(f for f in frames if f.get("id") == 90)
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["batch"] is True
    assert payload["total"] == 3
    assert payload["succeeded"] == 2
    assert payload["failed"] == 1
    assert payload["clean_count"] == 1
    assert payload["issue_count"] == 2
    assert payload["clean_pages"] == ["01_clean.png"]
    assert Path(payload["output_dir"]).resolve() == out_dir.resolve()
    assert (out_dir / "01_clean.png").is_file()
    assert (out_dir / "02_issue.png").is_file()
    assert "01_clean.png" in payload["overlays"] and Path(payload["overlays"]["01_clean.png"]).is_file()

    issues_by_name = {item["name"]: item for item in payload["issue_pages"]}
    assert set(issues_by_name.keys()) == {"02_issue.png", "03_no_json.png"}
    assert "missing_glyphs" in issues_by_name["02_issue.png"]
    assert "overlapping_regions" in issues_by_name["02_issue.png"]
    assert "low_contrast_regions" in issues_by_name["02_issue.png"]
    assert "FileNotFoundError" in issues_by_name["03_no_json.png"]["error"]

    # 2. Duplicate basenames across subdirectories fall back to full paths in clean_pages
    ch1_p = _make_png(tmp_path / "ch1" / "01.png", size=(300, 300), color=(255, 255, 255))
    ch2_p = _make_png(tmp_path / "ch2" / "01.png", size=(300, 300), color=(255, 255, 255))
    for p in (ch1_p, ch2_p):
        _make_png(Path(get_inpainted_path(str(p), create_dir=True)), size=(300, 300), color=(255, 255, 255))
        _write_page_json(p, [_make_region(x1=20, y1=20, x2=140, y2=100, text="a", translation="好")])
    dup_res = service.rerender_page(image_paths=[str(ch1_p), str(ch2_p)])
    assert dup_res["succeeded"] == 2 and dup_res["issue_count"] == 0
    assert dup_res["clean_pages"] == [str(ch1_p.resolve()), str(ch2_p.resolve())]

    # 2b. Multi-directory duplicate basenames with shared explicit output_dir preserve subdirs (no overwrite)
    shared_out = tmp_path / "shared_multi_out"
    multi_res = service.rerender_page(image_paths=[str(ch1_p), str(ch2_p)], output_dir=str(shared_out))
    assert multi_res["succeeded"] == 2 and multi_res["failed"] == 0 and multi_res["issue_count"] == 0
    assert (shared_out / "ch1" / "01.png").is_file()
    assert (shared_out / "ch2" / "01.png").is_file()
    ch1_map = json.loads((shared_out / "ch1" / "translation_map.json").read_text(encoding="utf-8"))
    ch2_map = json.loads((shared_out / "ch2" / "translation_map.json").read_text(encoding="utf-8"))
    assert Path(ch1_map[str((shared_out / "ch1" / "01.png").resolve())]).resolve() == ch1_p.resolve()
    assert Path(ch2_map[str((shared_out / "ch2" / "01.png").resolve())]).resolve() == ch2_p.resolve()

    # 2c. Same-directory format collision (01.png + 01.jpg forced to png) fails fast instead of overwriting
    fmt_cfg = tmp_path / "fmt_png_cfg.json"
    fmt_cfg.write_text(
        json.dumps({"cli": {"format": "png"}, "render": {"renderer": "default", "font_family": "Source Han Sans SC"}}),
        encoding="utf-8",
    )
    same_dir = tmp_path / "same_dir_collision"
    p_png = _make_png(same_dir / "01.png", size=(300, 300), color=(255, 255, 255))
    p_jpg = same_dir / "01.jpg"
    Image.new("RGB", (300, 300), (255, 255, 255)).save(p_jpg, format="JPEG")
    for p in (p_png, p_jpg):
        _make_png(Path(get_inpainted_path(str(p), create_dir=True)), size=(300, 300), color=(255, 255, 255))
        _write_page_json(p, [_make_region(x1=20, y1=20, x2=140, y2=100, text="a", translation="好")])
    with pytest.raises(ValueError, match="Output path collision"):
        service.rerender_page(
            image_paths=[str(p_png), str(p_jpg)],
            output_dir=str(tmp_path / "collision_out"),
            config_path=str(fmt_cfg),
        )

    # 2d. PermissionError during batch rerender propagates (never swallowed into issue_pages)
    outside_dir = tmp_path / "outside_secret"
    outside_p = _make_png(outside_dir / "99.png", size=(200, 200), color=(255, 255, 255))
    restricted_service = AgentPageService(allowed_roots=[str(book_dir), str(out_dir)], default_config_path=str(cfg_path))
    with pytest.raises(PermissionError):
        restricted_service.rerender_page(image_paths=[str(p_clean), str(outside_p)], output_dir=str(out_dir))

    # 3. Strict validation guardrails
    with pytest.raises(ValueError, match="not both"):
        service.rerender_page(image_path=str(p_clean), image_paths=[str(p_clean)])
    with pytest.raises(ValueError, match="Provide either"):
        service.rerender_page()
    with pytest.raises(ValueError, match="output_path"):
        service.rerender_page(image_paths=[str(p_clean)], output_path=str(out_dir / "single.png"))
    with pytest.raises(ValueError, match="include_image_data"):
        service.rerender_page(image_paths=[str(p_clean)], include_image_data=True)


def test_mcp_notifications_cancelled_mid_flight_queued_and_busy_ping(tmp_path: Path, monkeypatch):
    import asyncio
    import queue
    import threading
    import time
    from types import SimpleNamespace
    import manga_translator.manga_translator as mt_mod
    import manga_translator.rendering as rendering_mod

    class _QueuedBinaryStream:
        def __init__(self):
            self._q: "queue.Queue[bytes]" = queue.Queue()

        def push_json(self, obj: dict) -> None:
            self._q.put((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

        def close_eof(self) -> None:
            self._q.put(b"")

        def readline(self) -> bytes:
            return self._q.get()

    class _NotifyingOutputStream:
        def __init__(self):
            self._lock = threading.Lock()
            self.frames: list[dict] = []
            self.frame_event = threading.Event()

        def write(self, data: bytes) -> int:
            with self._lock:
                for line in data.decode("utf-8").splitlines():
                    if line.strip():
                        self.frames.append(json.loads(line))
                self.frame_event.set()
            return len(data)

        def flush(self) -> None:
            pass

        def wait_for(self, predicate, timeout: float = 5.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                with self._lock:
                    for frame in self.frames:
                        if predicate(frame):
                            return frame
                    self.frame_event.clear()
                self.frame_event.wait(timeout=0.05)
            raise AssertionError("Timed out waiting for expected MCP output frame")

    book_dir = tmp_path / "manga"
    p1 = _make_png(book_dir / "01.png", size=(240, 320), color=(255, 255, 255))
    p2 = _make_png(book_dir / "02.png", size=(240, 320), color=(255, 255, 255))
    p3 = _make_png(book_dir / "03.png", size=(240, 320), color=(255, 255, 255))

    # --- Case A: Mid-flight run_detect cancellation + busy ping liveness + queued cancel ---
    entered_page2 = threading.Event()
    detect_visited: list[str] = []

    class FakeCancellableDetectTranslator:
        def __init__(self, params=None):
            self.params = params or {}
            self._cancel_cb = None
            self._progress_hooks = []

        def set_cancel_check_callback(self, cb):
            self._cancel_cb = cb

        def add_progress_hook(self, hook):
            self._progress_hooks.append(hook)

        async def translate_batch(self, items, save_info=None):
            out = []
            for idx, (img_path, _cfg) in enumerate(items, start=1):
                if idx == 2:
                    entered_page2.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if self._cancel_cb and self._cancel_cb():
                            raise asyncio.CancelledError("Task cancelled")
                        await asyncio.sleep(0.01)
                    raise AssertionError("Expected cancellation signal before timeout")
                detect_visited.append(Path(img_path).name)
                _write_page_json(
                    Path(img_path),
                    [_make_region(text="", translation="")],
                    extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
                )
                for ph in self._progress_hooks:
                    await ph(f"batch:{idx}:{idx}:{len(items)}:0:0", False)
                out.append(SimpleNamespace(image_name=img_path, success=True, skipped=False))
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeCancellableDetectTranslator)

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    server = MangaTranslatorMcpServer(service)
    in_stream = _QueuedBinaryStream()
    out_stream = _NotifyingOutputStream()

    ctrl_errors: list[BaseException] = []

    def _controller_a():
        try:
            in_stream.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": 101,
                    "method": "tools/call",
                    "params": {
                        "name": "run_detect",
                        "arguments": {
                            "image_paths": [str(p1), str(p2), str(p3)],
                            "draw_overlay": False,
                            "use_gpu": False,
                        },
                        "_meta": {"progressToken": "tok-c1"},
                    },
                }
            )
            assert entered_page2.wait(timeout=5.0)
            # While id=101 is blocked on page 2:
            # 1) ping must be answered immediately on the reader thread
            in_stream.push_json({"jsonrpc": "2.0", "id": 200, "method": "ping"})
            pong = out_stream.wait_for(lambda f: f.get("id") == 200)
            assert pong["result"] == {}
            # 2) Queue another tools/call (id=103) and cancel it BEFORE it starts
            in_stream.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": 103,
                    "method": "tools/call",
                    "params": {"name": "list_pages", "arguments": {"folder": str(book_dir)}},
                }
            )
            in_stream.push_json(
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 103}}
            )
            # 3) Cancel the in-flight id=101 and immediately queue a healthy follow-up id=102
            in_stream.push_json(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 101, "reason": "user stopped"},
                }
            )
            in_stream.push_json(
                {
                    "jsonrpc": "2.0",
                    "id": 102,
                    "method": "tools/call",
                    "params": {"name": "list_pages", "arguments": {"folder": str(book_dir)}},
                }
            )
        except BaseException as exc:
            ctrl_errors.append(exc)
        finally:
            in_stream.close_eof()

    ctrl_thread = threading.Thread(target=_controller_a, daemon=True)
    ctrl_thread.start()
    assert server.serve_streams(in_stream, out_stream) == 0
    ctrl_thread.join(timeout=5.0)
    assert not ctrl_errors, f"Controller thread failed: {ctrl_errors!r}"

    assert detect_visited == ["01.png"]
    ids_emitted = [f.get("id") for f in out_stream.frames if "id" in f]
    # Cancelled requests 101 & 103 MUST NOT receive responses per MCP spec; ping 200 & follow-up 102 DO.
    assert 101 not in ids_emitted
    assert 103 not in ids_emitted
    assert ids_emitted == [200, 102]
    follow_up = next(f for f in out_stream.frames if f.get("id") == 102)
    assert follow_up["result"]["isError"] is False

    # --- Case B: Mid-flight skip_translation cancellation keeps completed page 1 cleanly 'inpainted' ---
    # Seed page 2 as detect_only as well
    _write_page_json(
        p2,
        [_make_region(text="", translation="")],
        extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
    )
    skip_cancel_ev = threading.Event()
    bubble_b64_sample = "eJwDAAAAAAE="

    class FakeSkipTransCancelTranslator:
        def __init__(self, params=None):
            self.params = params or {}
            self._cancel_cb = None
            self._file_hooks = []

        def set_cancel_check_callback(self, cb):
            self._cancel_cb = cb

        def add_file_completed_hook(self, hook):
            self._file_hooks.append(hook)

        async def translate_batch(self, items, save_info=None):
            # Page 1 completes: simulates _save_text_to_file stamping skip_text_replacements=True on Renderer.none
            first_path = items[0][0]
            _write_page_json(
                Path(first_path),
                [_make_region(text="原文1", translation="原文1")],
                extra_page_fields={
                    "detect_only": False,
                    "skip_text_replacements": True,
                    "skip_font_scaling": True,
                    "detect_bubble_mask": bubble_b64_sample,
                },
            )
            ctx1 = SimpleNamespace(image_name=first_path, success=True, skipped=False)
            for fh in self._file_hooks:
                fh(ctx1)
            # Cancel triggers before page 2 runs
            skip_cancel_ev.set()
            if self._cancel_cb and self._cancel_cb():
                raise asyncio.CancelledError("Task cancelled")
            return [ctx1]

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeSkipTransCancelTranslator)
    resp_skip = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 104,
            "method": "tools/call",
            "params": {
                "name": "run_translate_from_boxes",
                "arguments": {
                    "image_paths": [str(p1), str(p2)],
                    "skip_translation": True,
                    "use_gpu": False,
                },
            },
        },
        cancel_event=skip_cancel_ev,
    )
    assert resp_skip is None
    pages_after_cancel = {p["name"]: p for p in service.list_pages(str(book_dir))["pages"]}
    assert pages_after_cancel["01.png"]["status"] == "inpainted"
    assert pages_after_cancel["02.png"]["status"] == "detected"

    # --- Case C: Mid-flight batch rerender_page cancellation preserves rendered page 1 and skips page 2+ ---
    rerender_out = tmp_path / "rerender_cancel_out"
    for p in (p1, p2, p3):
        _make_png(Path(get_inpainted_path(str(p), create_dir=True)), size=(240, 320), color=(255, 255, 255))
        _write_page_json(p, [_make_region(text="a", translation="已译")])

    batch_cancel_ev = threading.Event()
    rendered_order: list[str] = []

    async def fake_cancel_dispatch(img, text_regions, config=None, **kwargs):
        rendered_order.append("page")
        # Cancel after page 1 renders so page 2 & 3 never execute
        batch_cancel_ev.set()
        for b in text_regions:
            b.dst_points = b.min_rect
        return img.copy()

    monkeypatch.setattr(rendering_mod, "dispatch", fake_cancel_dispatch)
    resp_rerender_cancel = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 105,
            "method": "tools/call",
            "params": {
                "name": "rerender_page",
                "arguments": {
                    "image_paths": [str(p1), str(p2), str(p3)],
                    "output_dir": str(rerender_out),
                },
            },
        },
        cancel_event=batch_cancel_ev,
    )
    assert resp_rerender_cancel is None
    assert len(rendered_order) == 1
    assert (rerender_out / "01.png").is_file()
    assert not (rerender_out / "02.png").exists()
    assert not (rerender_out / "03.png").exists()

    # --- Case D: skip_translation cancellation during post-loop still finalizes remaining completed pages ---
    post_p1 = _make_png(tmp_path / "post_cancel" / "01.png", size=(240, 320), color=(255, 255, 255))
    post_p2 = _make_png(tmp_path / "post_cancel" / "02.png", size=(240, 320), color=(255, 255, 255))
    for p in (post_p1, post_p2):
        _write_page_json(
            p,
            [_make_region(text="", translation="")],
            extra_page_fields={"detect_only": True, "mask_raw": None, "mask_is_refined": False},
        )
    post_cancel_ev = threading.Event()

    class FakeSkipTransPostLoopTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def translate_batch(self, items, save_info=None):
            out = []
            for img_path, _cfg in items:
                _write_page_json(
                    Path(img_path),
                    [_make_region(text="原文", translation="原文")],
                    extra_page_fields={
                        "detect_only": False,
                        "skip_text_replacements": True,
                        "skip_font_scaling": True,
                    },
                )
                out.append(SimpleNamespace(image_name=img_path, success=True, skipped=False))
            return out

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeSkipTransPostLoopTranslator)
    orig_draw_overlay = service._draw_page_overlay_safe

    def _cancel_on_first_overlay(*args, **kwargs):
        post_cancel_ev.set()
        return orig_draw_overlay(*args, **kwargs)

    monkeypatch.setattr(service, "_draw_page_overlay_safe", _cancel_on_first_overlay)
    resp_post = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 106,
            "method": "tools/call",
            "params": {
                "name": "run_translate_from_boxes",
                "arguments": {
                    "image_paths": [str(post_p1), str(post_p2)],
                    "skip_translation": True,
                    "draw_overlay": True,
                    "use_gpu": False,
                },
            },
        },
        cancel_event=post_cancel_ev,
    )
    monkeypatch.setattr(service, "_draw_page_overlay_safe", orig_draw_overlay)
    assert resp_post is None
    post_pages = {p["name"]: p for p in service.list_pages(str(tmp_path / "post_cancel"))["pages"]}
    assert post_pages["01.png"]["status"] == "inpainted"
    assert post_pages["02.png"]["status"] == "inpainted"

    # --- Case E: re_inpaint_page cancelled during _run_inpainting preserves disk base & JSON + unloads ---
    inp_dir = tmp_path / "inp_cancel"
    p_inp = _make_png(inp_dir / "01.png", size=(240, 320), color=(240, 240, 240))
    old_inp_path = Path(get_inpainted_path(str(p_inp), create_dir=True))
    _make_png(old_inp_path, size=(240, 320), color=(11, 22, 33))
    old_inp_bytes = old_inp_path.read_bytes()
    json_inp_path = _write_page_json(p_inp, [_make_region(text="a", translation="旧译")])
    old_json_text = json_inp_path.read_text(encoding="utf-8")

    inp_cancel_ev = threading.Event()
    unloaded_called = []

    class FakeInpaintCancelTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def _run_mask_refinement(self, cfg, ctx):
            return ctx.mask_raw

        async def _run_inpainting(self, cfg, ctx):
            inp_cancel_ev.set()
            return np.full_like(ctx.img_rgb, 200)

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeInpaintCancelTranslator)
    orig_unload = service._unload_models_unlocked

    async def _track_unload(categories):
        unloaded_called.append(categories)
        return {"unloaded": []}

    monkeypatch.setattr(service, "_unload_models_unlocked", _track_unload)
    resp_inp_cancel = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 107,
            "method": "tools/call",
            "params": {
                "name": "re_inpaint_page",
                "arguments": {
                    "image_path": str(p_inp),
                    "output_dir": str(tmp_path / "inp_out"),
                    "use_gpu": False,
                    "unload_after": True,
                },
            },
        },
        cancel_event=inp_cancel_ev,
    )
    monkeypatch.setattr(service, "_unload_models_unlocked", orig_unload)
    assert resp_inp_cancel is None
    assert old_inp_path.read_bytes() == old_inp_bytes
    assert json_inp_path.read_text(encoding="utf-8") == old_json_text
    assert len(unloaded_called) == 1

    # --- Case F: requestId type isolation (1 vs "1" vs True) & unhandled Exception suppressed when cancelled ---
    ev_int = threading.Event()
    ev_str = threading.Event()
    k_int = server._register_cancel_event(1, ev_int)
    k_str = server._register_cancel_event("1", ev_str)
    try:
        assert server.cancel_request(True) is False
        assert not ev_int.is_set() and not ev_str.is_set()
        assert server.cancel_request("1") is True
        assert ev_str.is_set() and not ev_int.is_set()
        assert server.cancel_request(1) is True
        assert ev_int.is_set()
    finally:
        server._unregister_cancel_event(k_int, ev_int)
        server._unregister_cancel_event(k_str, ev_str)

    unhandled_cancel_ev = threading.Event()

    def _raise_key_error_after_cancel(*args, **kwargs):
        unhandled_cancel_ev.set()
        raise KeyError("simulated non-whitelisted error")

    orig_call_tool = service.call_tool
    monkeypatch.setattr(service, "call_tool", _raise_key_error_after_cancel)
    resp_unhandled = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 108,
            "method": "tools/call",
            "params": {"name": "list_pages", "arguments": {"folder": str(book_dir)}},
        },
        cancel_event=unhandled_cancel_ev,
    )
    monkeypatch.setattr(service, "call_tool", orig_call_tool)
    assert resp_unhandled is None


def test_mcp_server_isolated_stdin_prevents_windows_dll_loader_deadlock(tmp_path: Path):
    """Keeping MCP stdin open while a tool lazy-imports scipy must not deadlock on Windows fd 0."""
    import importlib.util
    import threading

    book_dir = tmp_path / "manga"
    _make_png(book_dir / "01.png", size=(64, 64), color=(240, 240, 240))

    bootstrap = r"""
import ctypes, importlib.util, os, sys, time
try:
    import torch  # noqa: F401
except ImportError:
    pass
from manga_translator import mcp_server
from manga_translator.agent_service import AgentPageService

assert "scipy.linalg.blas" not in sys.modules
orig_list_pages = AgentPageService.list_pages

def _list_pages_with_scipy_probe(self, *args, **kwargs):
    time.sleep(0.15)  # Give mcp-stdin-reader time to block on the open stdin pipe
    scipy_loaded = False
    if importlib.util.find_spec("scipy.linalg.blas") is not None:
        import scipy.linalg.blas  # noqa: F401
        scipy_loaded = True
    stdin_is_pipe = False
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        stdin_is_pipe = (k32.GetFileType(k32.GetStdHandle(-10)) == 3)
    res = orig_list_pages(self, *args, **kwargs)
    res["_probe"] = {"scipy_loaded": scipy_loaded, "stdin_is_pipe": stdin_is_pipe}
    return res

AgentPageService.list_pages = _list_pages_with_scipy_probe
raise SystemExit(mcp_server.main(sys.argv[1:]))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)

    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", bootstrap, "--allowed-roots", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(ROOT),
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    threading.Thread(target=_drain_stderr, daemon=True).start()

    def _send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def _read_response(timeout_sec: float = 20.0) -> dict:
        out: list[bytes] = []

        def _reader() -> None:
            out.append(proc.stdout.readline())

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        th.join(timeout=timeout_sec)
        if th.is_alive():
            proc.kill()
            raise AssertionError("MCP server deadlocked while stdin remained open")
        assert out and out[0], (
            f"Unexpected EOF; stderr={b''.join(stderr_chunks).decode('utf-8', 'replace')}"
        )
        return json.loads(out[0].decode("utf-8"))

    try:
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-open-stdin", "version": "1"},
                },
            }
        )
        init_resp = _read_response(timeout_sec=20.0)
        assert init_resp["id"] == 1

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "list_pages",
                    "arguments": {"folder": str(book_dir)},
                },
            }
        )
        call_resp = _read_response(timeout_sec=20.0)
        assert call_resp["id"] == 2
        assert call_resp["result"]["isError"] is False
        payload = json.loads(call_resp["result"]["content"][0]["text"])
        assert payload["page_count"] == 1
        assert payload["_probe"]["stdin_is_pipe"] is False
        if importlib.util.find_spec("scipy.linalg.blas") is not None:
            assert payload["_probe"]["scipy_loaded"] is True

        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_mcp_polish_overlay_jpeg_add_fontsize_book_subdir_and_force_mask(tmp_path: Path, monkeypatch):
    """Verify 4 production MCP polish items:
    1) Overlay previews downscale to <=1600px JPEG (avoiding high-res blank-page PNG bombs);
    2) edit_regions(action='add') scales initial font_size cleanly for 4K titles without exploding on huge blocks;
    3) Default output_dir auto-appends <last_output_path>/<book_name> without duplicating <book_name>/<book_name>;
    4) re_inpaint_page(force_mask_region_ids=...) covers full polygons even when limit_mask_dilation_to_bubble_mask=True,
       and SERVER_INSTRUCTIONS documents batching, risky handwriting, blank-line spacers, and force_mask_region_ids.
    """
    import manga_translator.manga_translator as mt_mod
    from manga_translator.mcp_server import SERVER_INSTRUCTIONS
    from manga_translator.utils.box_workflow import encode_single_channel_mask_b64

    # --- Item 1: 4K pure-white page overlay is downscaled <=1600px JPEG ---
    book_dir = tmp_path / "MyMangaVol1"
    blank_4k = _make_png(book_dir / "01.png", size=(3200, 4400), color=(255, 255, 255))
    _write_page_json(blank_4k, [_make_region(text="テスト", translation="测试", x1=200, y1=200, x2=600, y2=400)])

    service = AgentPageService(allowed_roots=[str(tmp_path)])
    insp = service.inspect_page(str(blank_4k), draw_overlay=True, overlay_on="source")
    ov_path = Path(insp["overlay_path"])
    assert ov_path.suffix.lower() == ".jpg"
    assert ov_path.is_file()
    with Image.open(ov_path) as ov_img:
        assert ov_img.format == "JPEG"
        assert max(ov_img.size) == 1600
        assert ov_img.size == (1164, 1600)

    # --- Item 2: edit_regions(action="add") smart initial font_size ---
    small_page = _make_png(book_dir / "02.png", size=(4000, 4000), color=(240, 240, 240))
    _write_page_json(small_page, [])
    service.edit_regions(
        str(small_page),
        operations=[
            # Slender 4K single-line title -> > 48px
            {"action": "add", "bbox": [100, 100, 550, 240], "translation": "后记"},
            # Huge empty square-ish full-page box -> safely capped (<= 96, never 1000+)
            {"action": "add", "bbox": [100, 300, 3700, 2700]},
            # Huge 10-line afterword box -> sensible per-line size (not 48, not 1000)
            {
                "action": "add",
                "bbox": [100, 2800, 2500, 3900],
                "direction": "h",
                "translation": "\n".join([f"这是一段较长的后记正文第{i}行内容说明" for i in range(10)]),
            },
            # Explicit font_size still respected verbatim
            {"action": "add", "bbox": [10, 10, 100, 60], "font_size": 33},
        ],
    )
    after_add = service.inspect_page(str(small_page), draw_overlay=False)["regions"]
    assert 80 <= after_add[0]["font_size"] <= 120
    assert 48 <= after_add[1]["font_size"] <= 96
    assert 50 <= after_add[2]["font_size"] <= 120
    assert after_add[3]["font_size"] == 33

    # --- Item 3: Default output_dir auto-appends <last_output_path>/<book_name> (and avoids Book/Book) ---
    out_root = tmp_path / "manga_outputs"
    out_root.mkdir(parents=True, exist_ok=True)
    cfg_root = tmp_path / "cfg_root.json"
    cfg_root.write_text(
        json.dumps(
            {
                "app": {"last_output_path": str(out_root)},
                "cli": {"save_to_source_dir": False, "format": "png"},
                "render": {"renderer": "none"},
            }
        ),
        encoding="utf-8",
    )
    p3 = _make_png(book_dir / "03.png", size=(240, 320), color=(240, 240, 240))
    _make_png(Path(get_inpainted_path(str(p3), create_dir=True)), size=(240, 320), color=(255, 255, 255))
    _write_page_json(p3, [_make_region(text="a", translation="甲")])

    # Subdir does not exist yet: rerender_page & _build_batch_save_info must target out_root/MyMangaVol1 and auto-create it
    raw_cfg = service._load_raw_config_dict(str(cfg_root))
    save_info = service._build_batch_save_info([str(p3)], raw_cfg, output_dir=None, overwrite=True)
    assert Path(save_info["output_folder"]) == out_root / "MyMangaVol1"

    rr = service.rerender_page(str(p3), config_path=str(cfg_root), draw_overlay=True)
    assert Path(rr["output_path"]) == out_root / "MyMangaVol1" / "03.png"
    assert Path(rr["output_path"]).is_file()
    assert rr["overlay_path"].endswith("_rendered_overlay.jpg")

    # Anti-duplication: when last_output_path ALREADY ends with MyMangaVol1, do not create MyMangaVol1/MyMangaVol1
    existing_book_out = out_root / "MyMangaVol1"
    cfg_same_name = tmp_path / "cfg_same.json"
    cfg_same_name.write_text(
        json.dumps(
            {
                "app": {"last_output_path": str(existing_book_out)},
                "cli": {"save_to_source_dir": False, "format": "png"},
                "render": {"renderer": "none"},
            }
        ),
        encoding="utf-8",
    )
    raw_same = service._load_raw_config_dict(str(cfg_same_name))
    save_info_same = service._build_batch_save_info([str(p3)], raw_same, output_dir=None, overwrite=True)
    assert Path(save_info_same["output_folder"]) == existing_book_out
    resolved_same = service._resolve_rerender_output_path(
        str(p3), page_data={}, raw_config=raw_same, output_dir=None, output_path=None
    )
    assert Path(resolved_same) == existing_book_out / "03.png"

    # --- Item 4: re_inpaint_page(force_mask_region_ids=...) bypasses stale seeds & bubble clipping ---
    p4 = _make_png(book_dir / "04.png", size=(240, 320), color=(230, 230, 230))
    _make_png(Path(get_inpainted_path(str(p4), create_dir=True)), size=(240, 320), color=(230, 230, 230))
    # Tiny stale detect_mask_raw (only 25px inside region 0) + empty bubble_mask (out-of-bubble handwriting)
    tiny_seed = np.zeros((320, 240), dtype=np.uint8)
    tiny_seed[40:45, 40:45] = 255
    empty_bubble = np.zeros((320, 240), dtype=np.uint8)
    _write_page_json(
        p4,
        [
            _make_region(text="手写残影", translation="手写", x1=30, y1=30, x2=110, y2=110),
            _make_region(text="普通框", translation="普通", x1=140, y1=180, x2=210, y2=250),
        ],
        extra_page_fields={
            "detect_mask_raw": encode_single_channel_mask_b64(tiny_seed),
            "detect_bubble_mask": encode_single_channel_mask_b64(empty_bubble),
        },
    )
    cfg_bubble_limit = tmp_path / "cfg_bubble.json"
    cfg_bubble_limit.write_text(
        json.dumps(
            {
                "ocr": {"limit_mask_dilation_to_bubble_mask": True},
                "render": {"renderer": "none"},
            }
        ),
        encoding="utf-8",
    )

    captured_masks: list[np.ndarray] = []

    class FakeClipMaskTranslator:
        def __init__(self, params=None):
            self.params = params or {}

        async def _run_mask_refinement(self, cfg, ctx):
            # Simulate limit_mask_dilation_to_bubble_mask clipping out-of-bubble regions to tiny pixels
            clipped = np.zeros_like(ctx.mask_raw)
            clipped[40:45, 40:45] = 255
            clipped[200:210, 160:170] = 255
            return clipped

        async def _run_inpainting(self, cfg, ctx):
            captured_masks.append(ctx.mask.copy())
            return np.full_like(ctx.img_rgb, 245)

    monkeypatch.setattr(mt_mod, "MangaTranslator", FakeClipMaskTranslator)

    # Invalid force_mask_region_ids fail fast
    with pytest.raises(ValueError, match="out-of-range"):
        service.re_inpaint_page(str(p4), output_dir=str(out_root), config_path=str(cfg_bubble_limit), force_mask_region_ids=[5])
    with pytest.raises(ValueError, match="integer region_ids"):
        service.re_inpaint_page(str(p4), output_dir=str(out_root), config_path=str(cfg_bubble_limit), force_mask_region_ids=[True])

    re_res = service.re_inpaint_page(
        str(p4),
        output_dir=str(out_root),
        config_path=str(cfg_bubble_limit),
        use_gpu=False,
        force_mask_region_ids=[0],
    )
    assert re_res["forced_mask_region_ids"] == [0]
    assert len(captured_masks) == 1
    mask_used = captured_masks[0]
    # Region 0 [30..110, 30..110] must be 100% covered (including corners outside the 5x5 stale seed & outside bubble)
    assert int(np.count_nonzero(mask_used[30:110, 30:110] > 0)) == 80 * 80
    # Region 1 was NOT forced -> keeps its small refined mask (not forced to full 70x70 box)
    assert int(np.count_nonzero(mask_used[180:250, 140:210] > 0)) == 100

    # Also verify already_refined_only branch (no detect_mask_raw) respects force_mask_region_ids
    json_p4 = Path(get_json_path(str(p4), create_dir=False))
    doc_p4 = json.loads(json_p4.read_text(encoding="utf-8"))
    k4 = next(iter(doc_p4.keys()))
    doc_p4[k4].pop("detect_mask_raw", None)
    doc_p4[k4]["mask_raw"] = encode_single_channel_mask_b64(tiny_seed)
    doc_p4[k4]["mask_is_refined"] = True
    json_p4.write_text(json.dumps(doc_p4, ensure_ascii=False, indent=2), encoding="utf-8")

    re_res2 = service.re_inpaint_page(
        str(p4),
        output_dir=str(out_root),
        config_path=str(cfg_bubble_limit),
        use_gpu=False,
        force_mask_region_ids=[0],
    )
    assert re_res2["forced_mask_region_ids"] == [0]
    assert int(np.count_nonzero(captured_masks[-1][30:110, 30:110] > 0)) == 80 * 80

    # SERVER_INSTRUCTIONS includes all updated practical guidelines
    assert "8-12 pages" in SERVER_INSTRUCTIONS
    assert "dashed bubble borders" in SERVER_INSTRUCTIONS
    assert "\\n\\u3000\\n" in SERVER_INSTRUCTIONS
    assert "force_mask_region_ids" in SERVER_INSTRUCTIONS


def test_list_fonts_project_only_mapping_and_opt_in_guard(tmp_path: Path, monkeypatch):
    import manga_translator.agent_service as agent_mod
    from manga_translator.mcp_server import SERVER_INSTRUCTIONS

    book_dir = tmp_path / "manga"
    book_dir.mkdir()
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "render": {
                    "font_family": "Source Han Sans SC::Bold",
                    "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
                }
            }
        ),
        encoding="utf-8",
    )

    service = AgentPageService(allowed_roots=[str(tmp_path)])

    # 1. Real project fonts/ directory: maps filename -> Qt family, excludes OS system fonts, no host paths
    real_res = service.call_tool("list_fonts", {"config_path": str(cfg_path)})
    assert real_res["configured_fonts"] == {
        "font_family": "Source Han Sans SC::Bold",
        "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
    }
    assert real_res["count"] == len(real_res["fonts"])
    assert real_res["total_fonts"] == real_res["count"]
    assert real_res["count"] > 0
    by_file = {item["file"]: item for item in real_res["fonts"]}
    assert "anime_ace.ttf" in by_file
    assert by_file["anime_ace.ttf"]["font_family"].startswith("Anime Ace")
    for item in real_res["fonts"]:
        assert "/" not in item["file"] and "\\" not in item["file"]
        assert "path" not in item
        assert item["font_family"]

    # Optional query filters by filename or Qt font_family (multi-token, case-insensitive)
    q_res = service.call_tool("list_fonts", {"query": "anime v05", "config_path": str(cfg_path)})
    assert q_res["query"] == "anime v05"
    assert q_res["total_fonts"] == real_res["total_fonts"]
    assert q_res["count"] == 1
    assert q_res["fonts"][0]["file"] == "anime_ace.ttf"

    # 2. Isolated custom fonts/ dir: skips non-font files, subdirectories, and corrupt fonts cleanly
    custom_fonts = tmp_path / "custom_fonts"
    custom_fonts.mkdir()
    (custom_fonts / "notes.txt").write_text("ignore me", encoding="utf-8")
    (custom_fonts / "nested_dir").mkdir()
    (custom_fonts / "corrupt.ttf").write_bytes(b"not-a-valid-font")
    real_anime_ace = Path(agent_mod._get_project_fonts_dir()) / "anime_ace.ttf"
    if real_anime_ace.is_file():
        (custom_fonts / "自定义测试黑体.ttf").write_bytes(real_anime_ace.read_bytes())

    monkeypatch.setattr(agent_mod, "_get_project_fonts_dir", lambda: str(custom_fonts))
    iso_res = service.list_fonts(config_path=str(cfg_path))
    assert iso_res["count"] == (1 if real_anime_ace.is_file() else 0)
    if real_anime_ace.is_file():
        assert iso_res["fonts"] == [
            {
                "file": "自定义测试黑体.ttf",
                "font_family": by_file["anime_ace.ttf"]["font_family"],
            }
        ]
        zh_q = service.list_fonts(query="黑体", config_path=str(cfg_path))
        assert zh_q["count"] == 1
        assert zh_q["fonts"][0]["file"] == "自定义测试黑体.ttf"
        miss_q = service.list_fonts(query="不存在的字体", config_path=str(cfg_path))
        assert miss_q["count"] == 0
        assert miss_q["total_fonts"] == 1

    # 3. Missing fonts/ dir returns empty cleanly
    monkeypatch.setattr(agent_mod, "_get_project_fonts_dir", lambda: str(tmp_path / "no_such_fonts"))
    empty_res = service.list_fonts(config_path=str(cfg_path))
    assert empty_res == {
        "configured_fonts": {
            "font_family": "Source Han Sans SC::Bold",
            "outside_bubble_font_family": "toolboxHuaFeng-JF::Bold",
        },
        "total_fonts": 0,
        "count": 0,
        "fonts": [],
    }

    # 4. Guardrail wording forbids proactive calling during normal translation/QA
    list_fonts_def = next(t for t in AGENT_TOOL_DEFINITIONS if t["name"] == "list_fonts")
    assert "DO NOT call proactively" in list_fonts_def["description"]
    assert "do NOT call proactively" in SERVER_INSTRUCTIONS


def test_mcp_tool_count_and_install_prompt_stay_in_sync():
    """MCP_TOOL_COUNT, CLI AI install prompt, and all 7 locale templates stay synced with AGENT_TOOL_DEFINITIONS."""
    from manga_translator.agent_service import AGENT_TOOL_DEFINITIONS
    from manga_translator.mcp_server import (
        MCP_TOOL_COUNT,
        build_ai_install_prompt,
        get_mcp_tool_count,
    )

    expected = len(AGENT_TOOL_DEFINITIONS)
    assert MCP_TOOL_COUNT == expected
    assert get_mcp_tool_count() == expected

    zh_prompt = build_ai_install_prompt(language="zh")
    en_prompt = build_ai_install_prompt(language="en")
    assert f"{expected} 个工具" in zh_prompt
    assert f"all {expected} tools" in en_prompt

    locales_dir = Path(__file__).resolve().parents[1] / "desktop_qt_ui" / "locales"
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 7
    for locale_path in locale_files:
        data = json.loads(locale_path.read_text(encoding="utf-8"))
        tpl = data["MCP AI Install Prompt Template"]
        assert "{tool_count}" in tpl, f"Missing {{tool_count}} placeholder in {locale_path.name}"
        assert "{config_json}" in tpl, f"Missing {{config_json}} placeholder in {locale_path.name}"
        rendered = tpl.format(config_json='{"mcpServers": {}}', tool_count=expected)
        assert str(expected) in rendered


def test_check_rendered_missing_glyphs_passes_configured_default_fallback(monkeypatch):
    """Missing region fonts in glyph check fall back to configured default_font_family, matching rendering."""
    from manga_translator.agent_service import _check_rendered_missing_glyphs
    from manga_translator.rendering.text_render import _fonts as tr_fonts
    from manga_translator.rendering.text_render import _glyphs as tr_glyphs
    from manga_translator.utils import TextBlock

    calls: list[tuple[str, str]] = []
    orig_set_font = tr_fonts.set_font

    def _spy_set_font(font: str, fallback: str = ""):
        calls.append((font, fallback))
        return orig_set_font(font, fallback=fallback)

    monkeypatch.setattr(tr_fonts, "set_font", _spy_set_font)
    monkeypatch.setattr(tr_glyphs, "_glyph_spec_via_layout", lambda ch, sz: object())

    block = TextBlock(
        lines=[[[0, 0], [100, 0], [100, 100], [0, 100]]],
        texts=["原文"],
        translation="测试",
        font_family="NonExistentLegacyFont-XYZ",
    )
    block._agent_region_idx = 0

    findings = _check_rendered_missing_glyphs([block], "Arial Unicode MS")
    assert findings == []
    assert calls == [("NonExistentLegacyFont-XYZ", "Arial Unicode MS")]



