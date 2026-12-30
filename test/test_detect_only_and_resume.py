import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import cv2
import numpy as np
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = REPO_ROOT / "desktop_qt_ui"
for p in (str(REPO_ROOT), str(DESKTOP_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from manga_translator.config import Config, Ocr, Translator
from manga_translator.manga_translator import MangaTranslator
from manga_translator.mask_refinement.text_mask_utils import _complete_mask_core
from manga_translator.utils import Quadrilateral, TextBlock
from manga_translator.utils.batch_skip import plan_batch_inputs
from manga_translator.utils.box_workflow import (
    ensure_mask_raw_covers_regions,
    load_detected_boxes_payload,
    resolve_saved_region_world_lines,
)
from manga_translator.utils.path_manager import get_json_path


@pytest.fixture(autouse=True)
def _mock_model_preloads(monkeypatch):
    import manga_translator.manga_translator as mt_mod

    for fn_name in (
        "prepare_detection",
        "prepare_ocr",
        "prepare_text_color",
        "prepare_inpainting",
        "prepare_translation",
        "prepare_upscaling",
        "prepare_colorization",
    ):
        monkeypatch.setattr(mt_mod, fn_name, AsyncMock())


def _make_rect_pts(x0: float, y0: float, x1: float, y1: float) -> np.ndarray:
    return np.array(
        [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
        dtype=np.float64,
    )


def test_resolve_saved_region_world_lines_roundtrip_and_custom_box():
    # 1. Rotated box serialized via TextBlock.to_dict() should restore accurately.
    world_rect = _make_rect_pts(100.0, 120.0, 180.0, 240.0)
    center = np.mean(world_rect, axis=0)
    angle = 22.5
    rad = np.deg2rad(angle)
    rot_mat = np.array([[np.cos(rad), -np.sin(rad)], [np.sin(rad), np.cos(rad)]])
    rotated_world = ((world_rect - center) @ rot_mat.T) + center

    tb = TextBlock(lines=[rotated_world], texts=["テスト"], angle=angle)
    serialized = tb.to_dict()

    restored, is_custom = resolve_saved_region_world_lines(serialized)
    assert is_custom is False
    assert restored is not None
    assert restored.shape == (1, 4, 2)
    assert np.allclose(restored[0], rotated_world, atol=1e-2)

    # 2. Editor alignment center shift without touching lines should shift world lines.
    shifted = dict(serialized)
    shifted["center"] = [serialized["center"][0] + 35.0, serialized["center"][1] - 15.0]
    restored_shifted, is_custom_shifted = resolve_saved_region_world_lines(shifted)
    assert is_custom_shifted is False
    assert np.allclose(restored_shifted[0], rotated_world + np.array([35.0, -15.0]), atol=1e-2)

    # 3. User-edited custom white frame takes precedence over stale lines.
    edited = {
        "lines": [world_rect.tolist()],
        "center": [300.0, 400.0],
        "angle": 0.0,
        "has_custom_white_frame": True,
        "white_frame_rect_local": [-40.0, -60.0, 40.0, 60.0],
    }
    custom_world, is_custom = resolve_saved_region_world_lines(edited)
    assert is_custom is True
    assert custom_world is not None
    assert custom_world.shape == (1, 4, 2)
    assert np.allclose(
        custom_world[0],
        np.array([[260.0, 340.0], [340.0, 340.0], [340.0, 460.0], [260.0, 460.0]]),
        atol=1e-3,
    )


def test_ensure_mask_raw_covers_user_added_box_and_drops_deleted_box_in_refinement():
    img = np.full((300, 300, 3), 255, dtype=np.uint8)
    # Draw dark fake text strokes inside box A (kept) and box B (deleted), plus box C (user-added, missed by detector).
    cv2.rectangle(img, (28, 28), (72, 72), (10, 10, 10), -1)
    cv2.rectangle(img, (218, 28), (262, 72), (10, 10, 10), -1)
    cv2.rectangle(img, (128, 178), (172, 222), (10, 10, 10), -1)

    # Detector produced strokes only for box A and box B (box C was missed).
    detect_mask_raw = np.zeros((300, 300), dtype=np.uint8)
    cv2.rectangle(detect_mask_raw, (30, 30), (70, 70), 255, -1)
    cv2.rectangle(detect_mask_raw, (220, 30), (260, 70), 255, -1)

    box_a = TextBlock(lines=[_make_rect_pts(20, 20, 80, 80)], texts=["A"])
    box_c_added = TextBlock(lines=[_make_rect_pts(120, 170, 180, 230)], texts=["C"])

    seeded = ensure_mask_raw_covers_regions(detect_mask_raw, (300, 300), [box_a, box_c_added])
    # Box A preserves exact detector strokes; box C receives inset fallback pixels.
    assert np.count_nonzero(seeded[20:80, 20:80]) == np.count_nonzero(detect_mask_raw[20:80, 20:80])
    assert np.count_nonzero(seeded[170:230, 120:180]) > 100

    # Refine mask using only kept box A + user-added box C (box B was deleted by user).
    tls = [
        Quadrilateral(box_a.lines[0].astype(np.int64), "A", 1.0),
        Quadrilateral(box_c_added.lines[0].astype(np.int64), "C", 1.0),
    ]
    refined = _complete_mask_core(img, seeded.copy(), tls, show_progress=False)
    assert refined is not None
    # Kept box A and newly added box C both receive refined mask pixels.
    assert np.count_nonzero(refined[20:80, 20:80]) > 100
    assert np.count_nonzero(refined[170:230, 120:180]) > 100
    # Deleted false-positive box B receives ZERO mask pixels (art untouched!).
    assert np.count_nonzero(refined[20:80, 210:270]) == 0


def test_detect_only_editor_save_and_translate_from_boxes_end_to_end(tmp_path):
    img_path = tmp_path / "page_01.png"
    img_arr = np.full((320, 320, 3), 255, dtype=np.uint8)
    # Bubble box A (inside bubble) & outside box C (missed initially) & false positive box B (to be deleted).
    cv2.rectangle(img_arr, (30, 30), (110, 110), (20, 20, 20), 3)
    cv2.rectangle(img_arr, (200, 30), (280, 110), (20, 20, 20), 3)
    cv2.rectangle(img_arr, (40, 200), (120, 270), (20, 20, 20), 3)
    Image.fromarray(img_arr).save(img_path)

    # --- Phase 1: Detect Only ---
    detect_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(detect_mask, (35, 35), (105, 105), 255, -1)
    cv2.rectangle(detect_mask, (205, 35), (275, 105), 255, -1)

    bubble_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(bubble_mask, (15, 15), (135, 135), 255, -1)  # Only box A is inside a bubble.
    panels = [(0, 0, 320, 320)]

    tl_a = Quadrilateral(_make_rect_pts(30, 30, 110, 110).astype(np.int64), "", 0.95)
    tl_b = Quadrilateral(_make_rect_pts(200, 30, 280, 110).astype(np.int64), "", 0.92)

    async def fake_run_detection(self, config, ctx):
        ctx.bubble_mask = bubble_mask.copy()
        ctx.detected_panels = list(panels)
        return [tl_a, tl_b], detect_mask.copy(), None

    async def fake_merge(textlines, width, height, config, **kwargs):
        return [
            TextBlock(lines=[tl.pts], texts=[tl.text], font_size=24, angle=0.0, prob=tl.prob)
            for tl in textlines
        ]

    cfg = Config()
    cfg.translator.translator = Translator.openai_hq  # Verify detect_only still skips HQ translation!
    cfg.ocr.ocr = Ocr.mocr
    cfg.render.font_family = "MainFont"
    cfg.render.outside_bubble_font_family = "OutsideFont"

    detect_translator = MangaTranslator(
        params={"detect_only": True, "save_text": True, "use_gpu": False}
    )

    with patch.object(MangaTranslator, "_run_detection", fake_run_detection), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ), patch.object(
        MangaTranslator, "_run_ocr", new_callable=AsyncMock
    ) as mock_ocr, patch.object(
        MangaTranslator, "_batch_translate_contexts", new_callable=AsyncMock
    ) as mock_trans:
        detect_results = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(detect_results) == 1
    assert detect_results[0].success is True
    assert os.path.normpath(detect_results[0].output_path) == os.path.normpath(str(img_path))
    mock_ocr.assert_not_awaited()
    mock_trans.assert_not_awaited()

    json_path = Path(get_json_path(str(img_path), create_dir=False))
    assert json_path.exists()
    raw_json = json.loads(json_path.read_text(encoding="utf-8"))
    image_entry = next(iter(raw_json.values()))
    assert image_entry["detect_only"] is True
    assert "mask_raw" not in image_entry
    assert image_entry.get("detect_mask_raw")
    assert image_entry.get("detect_bubble_mask")
    assert image_entry.get("detect_panels") == [[0, 0, 320, 320]]
    assert len(image_entry["regions"]) == 2
    assert all(r["text"] == "" and r["translation"] == "" and r["font_family"] == "" for r in image_entry["regions"])

    # Verify batch_skip skips already-detected image when overwrite=False.
    skip_plan = plan_batch_inputs(
        detect_translator,
        [(str(img_path), cfg)],
        {"output_folder": str(tmp_path / "out"), "overwrite": False},
    )
    assert skip_plan.skipped_count == 1
    assert skip_plan.skipped_contexts[0].skip_reason == "existing_detected_json"

    # --- Phase 2: Simulate Editor Review (delete box B, add box C outside bubble) ---
    from desktop_qt_ui.services.export_service import ExportService

    kept_regions = [
        r for r in image_entry["regions"] if r["center"][0] < 150.0
    ]
    assert len(kept_regions) == 1
    added_region = {
        "text": "",
        "texts": [""],
        "translation": "",
        "translation_raw": "",
        "lines": [_make_rect_pts(40, 200, 120, 270).tolist()],
        "center": [80.0, 235.0],
        "angle": 0.0,
        "has_custom_white_frame": True,
        "white_frame_rect_local": [-40.0, -35.0, 40.0, 35.0],
        "font_family": "MainFont",
        "font_size": 24,
        "direction": "vertical",
    }
    ExportService().save_editor_project(
        str(img_path),
        kept_regions + [added_region],
        mask=None,
        config={"render": {"font_family": "MainFont"}},
    )

    edited_payload = load_detected_boxes_payload(str(img_path))
    assert edited_payload is not None
    assert edited_payload["detect_only"] is True
    assert edited_payload["detect_mask_raw"] is not None
    assert edited_payload["detect_bubble_mask"] is not None
    assert edited_payload["detect_panels"] == [(0, 0, 320, 320)]
    assert len(edited_payload["regions"]) == 2

    # --- Phase 3: Translate from Existing Boxes (skip detection, reuse masks + bubble_mask) ---
    resume_translator = MangaTranslator(
        params={"translate_from_boxes": True, "save_text": True, "use_gpu": False}
    )
    cfg_resume = Config()
    cfg_resume.translator.translator = Translator.openai
    cfg_resume.ocr.ocr = Ocr.mocr
    cfg_resume.render.font_family = "MainFont"
    cfg_resume.render.outside_bubble_font_family = "OutsideFont"

    ocr_seen_centers = []

    async def fake_run_ocr(self, config, ctx):
        for tl in ctx.textlines:
            c = np.mean(tl.pts, axis=0)
            ocr_seen_centers.append((float(c[0]), float(c[1])))
            tl.text = "こんにちは" if c[1] < 150 else "わくわく"
            tl.prob = 0.99
        return ctx.textlines

    async def fake_run_text_color(self, config, ctx):
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 10, 10, 10
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    async def fake_batch_translate(self, preprocessed, batch_size):
        for ctx, _ in preprocessed:
            for r in ctx.text_regions:
                r.translation = "你好" if r.text == "こんにちは" else "好期待"
        return preprocessed

    async def fake_inpaint(self, config, ctx):
        return ctx.img_rgb.copy()

    async def fake_render(self, config, ctx, **kwargs):
        self._assign_default_region_fonts(config, ctx)
        return ctx.img_inpainted.copy()

    out_dir = tmp_path / "out"
    with patch.object(
        MangaTranslator, "_run_detection", new_callable=AsyncMock
    ) as mock_detect, patch.object(
        MangaTranslator, "_run_ocr", fake_run_ocr
    ), patch.object(
        MangaTranslator, "_run_text_color", fake_run_text_color
    ), patch.object(
        MangaTranslator, "_batch_translate_contexts", fake_batch_translate
    ), patch.object(
        MangaTranslator, "_run_inpainting", fake_inpaint
    ), patch.object(
        MangaTranslator, "_run_text_rendering", fake_render
    ):
        resume_results = asyncio.run(
            resume_translator.translate_batch(
                [(str(img_path), cfg_resume)],
                save_info={"output_folder": str(out_dir), "overwrite": True},
            )
        )

    # Detection must NOT be called at all.
    mock_detect.assert_not_awaited()
    assert len(resume_results) == 1
    res_ctx = resume_results[0]
    assert res_ctx.success is True
    # Only the 2 surviving/added boxes went to OCR (deleted box B around x=240 never touched).
    assert len(ocr_seen_centers) == 2
    assert all(cx < 150.0 for cx, _ in ocr_seen_centers)
    # Bubble mask was reused so box A gets MainFont and user-added box C (outside bubble) gets OutsideFont!
    fonts_by_text = {r.text: r.font_family for r in res_ctx.text_regions}
    assert fonts_by_text == {"こんにちは": "MainFont", "わくわく": "OutsideFont"}
    # Final JSON upgraded out of detect_only into normal translated JSON.
    final_json = json.loads(json_path.read_text(encoding="utf-8"))
    final_entry = next(iter(final_json.values()))
    assert "detect_only" not in final_entry
    assert len(final_entry["regions"]) == 2
    assert (out_dir / "page_01.png").exists()


def test_editor_detection_draft_blocks_auto_export_on_switch(tmp_path):
    from desktop_qt_ui.editor.controller_document_service import (
        EditorControllerDocumentService,
    )
    from desktop_qt_ui.editor.document_state import DocumentSnapshot, EditorDocument

    img_path = tmp_path / "draft_01.png"
    pil_img = Image.fromarray(np.full((64, 64, 3), 255, dtype=np.uint8))
    pil_img.save(img_path)

    snap = DocumentSnapshot(
        source_path=str(img_path),
        image=pil_img,
        regions=[
            {
                "lines": [_make_rect_pts(5, 5, 30, 30).tolist()],
                "text": "",
                "translation": "",
            }
        ],
        detect_only=True,
    )
    doc = EditorDocument.from_snapshot(1, snap)
    assert doc.detect_only is True

    fake_model = SimpleNamespace(
        is_detect_only=lambda: doc.detect_only,
        get_refined_mask=lambda: None,
        get_raw_mask=lambda: None,
        get_regions=lambda: [{"text": "", "translation": ""}],
    )
    fake_controller = SimpleNamespace(model=fake_model)
    svc = EditorControllerDocumentService.__new__(EditorControllerDocumentService)
    svc.controller = fake_controller

    # Pure in-memory check (no JSON file exists on disk at all!).
    assert svc._is_untranslated_detection_draft() is True

    # Once a region has a translation, it is no longer a pure detection draft.
    fake_model.get_regions = lambda: [{"text": "a", "translation": "译"}]
    assert svc._is_untranslated_detection_draft() is False

    # If detect_only is False, not a detection draft even if regions are empty.
    fake_model.get_regions = lambda: [{"text": "", "translation": ""}]
    doc.detect_only = False
    assert svc._is_untranslated_detection_draft() is False


def test_main_window_prompts_editor_for_detect_only_and_translate_from_boxes():
    from desktop_qt_ui.ui.main_window import MainWindow

    for flag in ("detect_only", "translate_from_boxes"):
        cli = SimpleNamespace(
            replace_translation=False,
            load_text=False,
            detect_only=(flag == "detect_only"),
            translate_from_boxes=(flag == "translate_from_boxes"),
            translate_json_only=False,
            template=False,
            generate_and_export=False,
            colorize_only=False,
            upscale_only=False,
            inpaint_only=False,
        )
        dummy = SimpleNamespace(
            config_service=SimpleNamespace(get_config=lambda: SimpleNamespace(cli=cli)),
            logger=SimpleNamespace(warning=lambda *a, **kw: None),
        )
        assert MainWindow._should_prompt_open_results_in_editor(dummy) is True


def test_file_catalog_distinguishes_untranslated_detected_and_translated(tmp_path):
    from desktop_qt_ui.services.file_list_data_service import (
        _CatalogBuilder,
        is_detect_only_json,
    )

    img_untranslated = tmp_path / "01_raw.png"
    img_detected = tmp_path / "02_detected.png"
    img_translated = tmp_path / "03_done.png"
    for p in (img_untranslated, img_detected, img_translated):
        Image.fromarray(np.full((32, 32, 3), 255, dtype=np.uint8)).save(p)

    det_json = Path(get_json_path(str(img_detected), create_dir=True))
    det_json.write_text(
        json.dumps(
            {
                str(img_detected): {
                    "detect_only": True,
                    "regions": [],
                    "detect_mask_raw": "A" * 20000,
                }
            }
        ),
        encoding="utf-8",
    )
    done_json = Path(get_json_path(str(img_translated), create_dir=True))
    done_json.write_text(
        json.dumps({str(img_translated): {"regions": [{"text": "a", "translation": "b"}]}}),
        encoding="utf-8",
    )

    assert is_detect_only_json(str(det_json)) is True
    assert is_detect_only_json(str(done_json)) is False

    snapshot = _CatalogBuilder(1, [str(tmp_path)], (), (), None).build()
    nodes_by_name = {}
    for root in snapshot.roots:
        for child in root.children:
            nodes_by_name[os.path.basename(child.path)] = child

    assert nodes_by_name["01_raw.png"].json_path is None
    assert nodes_by_name["01_raw.png"].detect_only is False
    assert nodes_by_name["02_detected.png"].json_path is not None
    assert nodes_by_name["02_detected.png"].detect_only is True
    assert nodes_by_name["03_done.png"].json_path is not None
    assert nodes_by_name["03_done.png"].detect_only is False

    # Incremental transition: untranslated -> detected -> translated
    snap2 = snapshot.with_file_translated(
        str(img_untranslated),
        json_path=str(det_json),
        output_path=str(img_untranslated),
        detect_only=True,
    )
    node_raw = next(c for c in snap2.roots[0].children if os.path.basename(c.path) == "01_raw.png")
    assert node_raw.detect_only is True
    assert node_raw.output_path is None

    snap3 = snap2.with_file_translated(
        str(img_untranslated),
        json_path=str(done_json),
        output_path=str(img_untranslated),
        detect_only=False,
    )
    node_raw2 = next(c for c in snap3.roots[0].children if os.path.basename(c.path) == "01_raw.png")
    assert node_raw2.detect_only is False
    assert node_raw2.output_path is not None

    # BatchEditPanel must exclude detect_only drafts from translated scope.
    from desktop_qt_ui.ui.secondary_pages.batch_edit_panel import BatchEditPanel

    panel_stub = SimpleNamespace(_json_by_file={}, _update_scope_label=lambda: None)
    BatchEditPanel.set_catalog_snapshot(panel_stub, snapshot)
    included_jsons = {os.path.normcase(os.path.abspath(p)) for p in panel_stub._json_by_file.values()}
    assert os.path.normcase(os.path.abspath(str(done_json))) in included_jsons
    assert os.path.normcase(os.path.abspath(str(det_json))) not in included_jsons


def test_expanded_custom_box_seeds_uncovered_wing_while_preserving_original_strokes():
    img = np.full((240, 320, 3), 255, dtype=np.uint8)
    # Right column (detected) + left column (originally missed, user expanded box leftwards).
    cv2.rectangle(img, (185, 65), (215, 155), (15, 15, 15), -1)
    cv2.rectangle(img, (95, 65), (125, 155), (15, 15, 15), -1)

    detect_mask_raw = np.zeros((240, 320), dtype=np.uint8)
    cv2.rectangle(detect_mask_raw, (185, 65), (215, 155), 255, -1)

    expanded_region = TextBlock(lines=[_make_rect_pts(80, 50, 230, 170)], texts=["expanded"])
    expanded_region._is_custom_box = True

    seeded = ensure_mask_raw_covers_regions(detect_mask_raw, (240, 320), [expanded_region])
    # Right original stroke area stays crisp (exact same pixels as detector mask).
    assert np.array_equal(seeded[65:155, 185:215], detect_mask_raw[65:155, 185:215])
    # Newly exposed left wing gets seeded so missed left-column glyphs will be erased.
    assert np.count_nonzero(seeded[65:155, 95:125]) > 100

    tls = [Quadrilateral(expanded_region.lines[0].astype(np.int64), "expanded", 1.0)]
    refined = _complete_mask_core(img, seeded.copy(), tls, show_progress=False)
    assert refined is not None
    assert np.count_nonzero(refined[65:155, 95:125]) > 100
    assert np.count_nonzero(refined[65:155, 185:215]) > 100


def test_translate_from_boxes_runs_text_color_before_fallback_mask_seeding(tmp_path):
    img_path = tmp_path / "color_order.png"
    img_arr = np.full((200, 200, 3), 255, dtype=np.uint8)
    cv2.rectangle(img_arr, (40, 40), (140, 120), (15, 15, 15), 4)
    Image.fromarray(img_arr).save(img_path)

    # JSON has NO detect_mask_raw (simulates user-drawn box from scratch).
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 200,
                    "original_height": 200,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(40, 40, 140, 120).tolist()],
                            "center": [90.0, 80.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-50.0, -40.0, 50.0, 40.0],
                            "text": "",
                            "translation": "",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    seen_mask_at_text_color = []

    async def fake_ocr(self, config, ctx):
        for tl in ctx.textlines:
            tl.text = "テスト"
            tl.prob = 0.99
        return ctx.textlines

    async def spy_text_color(self, config, ctx):
        seen_mask_at_text_color.append(ctx.mask_raw)
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 15, 15, 15
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    translator = MangaTranslator(params={"translate_from_boxes": True, "use_gpu": False})
    cfg = Config()
    cfg.ocr.ocr = Ocr.mocr
    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        with patch.object(MangaTranslator, "_run_ocr", fake_ocr), patch.object(
            MangaTranslator, "_run_text_color", spy_text_color
        ):
            ctx = asyncio.run(translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    # At text_color time, mask_raw was NOT polluted with solid fallback blocks.
    assert seen_mask_at_text_color == [None]
    # After preprocess finishes, mask_raw IS seeded for inpainting refinement.
    assert ctx.mask_raw is not None
    assert np.count_nonzero(ctx.mask_raw[40:120, 40:140]) > 500


def test_translate_from_boxes_restores_block_sub_lines_and_rescales_coordinates(tmp_path):
    # Saved JSON was detected at 100x100, then resumed at 200x200 (2x scale change).
    img_path = tmp_path / "rescaled.png"
    Image.fromarray(np.full((200, 200, 3), 255, dtype=np.uint8)).save(img_path)

    sub1 = _make_rect_pts(10, 10, 25, 45).tolist()
    sub2 = _make_rect_pts(26, 10, 40, 45).tolist()
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 100,
                    "original_height": 100,
                    "detect_panels": [[0, 0, 100, 100]],
                    "regions": [
                        {
                            "lines": [_make_rect_pts(10, 10, 40, 45).tolist()],
                            "center": [25.0, 27.5],
                            "angle": 0.0,
                            "is_block_box": True,
                            "sub_lines": [sub1, sub2],
                            "text": "",
                            "translation": "",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    seen_sub_counts = []
    seen_pts = []

    async def spy_ocr(self, config, ctx):
        for tl in ctx.textlines:
            seen_sub_counts.append(len(getattr(tl, "sub_textlines", None) or []))
            seen_pts.append(np.asarray(tl.pts, dtype=np.float64).copy())
            tl.text = "（テスト"  # Unpaired bracket should be cleaned
            tl.prob = 0.98
        return ctx.textlines

    async def fake_color(self, config, ctx):
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 0, 0, 0
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    translator = MangaTranslator(params={"translate_from_boxes": True, "use_gpu": False})
    cfg = Config()
    cfg.ocr.ocr = Ocr.ocr48px
    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        with patch.object(MangaTranslator, "_run_ocr", spy_ocr), patch.object(
            MangaTranslator, "_run_text_color", fake_color
        ):
            ctx = asyncio.run(translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    assert seen_sub_counts == [2]
    # Box rescaled 2x from [10..40, 10..45] to [20..80, 20..90]
    assert np.allclose(seen_pts[0], _make_rect_pts(20, 20, 80, 90), atol=1.0)
    assert ctx.detected_panels == [(0, 0, 200, 200)]
    assert len(ctx.text_regions) == 1
    # Unpaired opening bracket removed consistently with standard _run_textline_merge
    assert ctx.text_regions[0].text == "テスト"


def test_translate_from_boxes_preserves_block_font_size_cap_on_resized_box(tmp_path):
    img_path = tmp_path / "resized_block.png"
    Image.fromarray(np.full((240, 240, 3), 255, dtype=np.uint8)).save(img_path)

    # Box 0: detected multi-column block box (saved font_size=16) resized slightly in editor.
    # Box 1: brand-new user-drawn single-line title box (no is_block_box, editor default font_size=24) spanning 80x200.
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 240,
                    "original_height": 240,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(20, 20, 82, 91).tolist()],
                            "center": [47.0, 55.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-27.0, -35.0, 27.0, 35.0],
                            "is_block_box": True,
                            "font_size": 16,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(120, 20, 200, 220).tolist()],
                            "center": [160.0, 120.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-40.0, -100.0, 40.0, 100.0],
                            "font_size": 24,
                            "text": "",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    seen_color_font_sizes = {}

    async def fake_ocr(self, config, ctx):
        for tl in ctx.textlines:
            cx = float(np.mean(tl.pts[:, 0]))
            tl.text = "小さなセリフ" if cx < 100 else "大見出し"
            tl.prob = 0.99
        return ctx.textlines

    async def spy_color(self, config, ctx):
        for tl in ctx.textlines:
            seen_color_font_sizes[tl.text] = float(tl.font_size)
            tl.fg_r, tl.fg_g, tl.fg_b = 15, 15, 15
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    translator = MangaTranslator(params={"translate_from_boxes": True, "use_gpu": False})
    cfg = Config()
    cfg.ocr.ocr = Ocr.mocr
    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        with patch.object(MangaTranslator, "_run_ocr", fake_ocr), patch.object(
            MangaTranslator, "_run_text_color", spy_color
        ):
            ctx = asyncio.run(translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    # Resized detected block box keeps its single-glyph font_size cap (16, not box width 54).
    assert seen_color_font_sizes["小さなセリフ"] == pytest.approx(16.0)
    # Brand-new user-drawn single-line box (not is_block_box) is NOT capped to the editor default 24.
    assert seen_color_font_sizes["大見出し"] == pytest.approx(80.0)

    by_text = {r.text: r.font_size for r in ctx.text_regions}
    assert by_text["小さなセリフ"] == 16
    assert by_text["大見出し"] == 80


def test_translate_from_boxes_refines_estimated_line_count_after_ocr(tmp_path):
    from manga_translator.translators.common import CommonTranslator

    img_path = tmp_path / "line_count_resume.png"
    Image.fromarray(np.full((600, 800, 3), 255, dtype=np.uint8)).save(img_path)

    # 1. Resized 4-column detected block box (like R05): custom frame wipes stale count,
    #    post-OCR text-geometry check must recover 4 lines so AI receives original_region_count=4.
    # 2. Resized 3-column small detected block box (like R10): must recover 3 lines and keep font_size=16.
    # 3. Resized detected box narrowed down to 1 column: stale estimated_line_count=3 must drop to 1.
    # 4. Untouched detected block box with under-counted projection (3 -> 4, like R02): upgrades after OCR.
    # 5. Brand-new hand-drawn multi-column box: recovers multi-line count and sane single-column font_size.
    # 6. Untouched detected SFX box (onomatopoeia): preserves saved line count without geometric inflation.
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 800,
                    "original_height": 600,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(20, 20, 220, 240).tolist()],
                            "center": [115.0, 126.5],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-95.0, -106.5, 95.0, 106.5],
                            "is_block_box": True,
                            "estimated_line_count": 4,
                            "detected_direction": "v",
                            "direction": "v",
                            "font_size": 26,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(260, 20, 322, 91).tolist()],
                            "center": [287.0, 55.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-27.0, -35.0, 27.0, 35.0],
                            "is_block_box": True,
                            "estimated_line_count": 3,
                            "detected_direction": "v",
                            "direction": "v",
                            "font_size": 16,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(360, 20, 460, 200).tolist()],
                            "center": [378.0, 110.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-18.0, -90.0, 18.0, 90.0],
                            "is_block_box": True,
                            "estimated_line_count": 3,
                            "detected_direction": "v",
                            "direction": "v",
                            "font_size": 26,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(440, 20, 581, 204).tolist()],
                            "center": [510.5, 112.0],
                            "angle": 0.0,
                            "is_block_box": True,
                            "estimated_line_count": 3,
                            "detected_direction": "v",
                            "direction": "v",
                            "font_size": 26,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(20, 300, 160, 500).tolist()],
                            "center": [90.0, 400.0],
                            "angle": 0.0,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-70.0, -100.0, 70.0, 100.0],
                            "direction": "v",
                            "font_size": 24,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(260, 300, 420, 460).tolist()],
                            "center": [340.0, 380.0],
                            "angle": 0.0,
                            "is_block_box": True,
                            "estimated_line_count": 1,
                            "detected_direction": "v",
                            "direction": "v",
                            "det_label": "onomatopoeia",
                            "font_size": 36,
                            "text": "",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    ocr_by_slot = [
        "えー?別に比名子の寝床であって君のじゃないですか〜",
        "そういう話してない!!",
        "ひとりのセリフ",
        "今日の入浴剤めちゃくちゃいい匂い〜...",
        "大丈夫ですよぴったりくっついてひとり分の範囲で寝るので",
        "ドキドキドキドキ",
    ]

    async def fake_ocr(self, config, ctx):
        for idx, tl in enumerate(ctx.textlines):
            tl.text = ocr_by_slot[idx]
            tl.prob = 0.99
        return ctx.textlines

    async def fake_color(self, config, ctx):
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 15, 15, 15
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    translator = MangaTranslator(params={"translate_from_boxes": True, "use_gpu": False})
    cfg = Config()
    cfg.ocr.ocr = Ocr.mocr
    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        with patch.object(MangaTranslator, "_run_ocr", fake_ocr), patch.object(
            MangaTranslator, "_run_text_color", fake_color
        ):
            ctx = asyncio.run(translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    by_text = {r.text: r for r in ctx.text_regions}
    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[0]]) == 4
    assert by_text[ocr_by_slot[0]].font_size == 26

    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[1]]) == 3
    assert by_text[ocr_by_slot[1]].font_size == 16

    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[2]]) == 1

    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[3]]) == 4

    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[4]]) == 4
    assert 20 <= by_text[ocr_by_slot[4]].font_size <= 50

    assert CommonTranslator._resolve_region_line_count(by_text[ocr_by_slot[5]]) == 1


def test_editor_save_with_painted_mask_clears_detect_only_while_empty_mask_keeps_it(tmp_path):
    from manga_translator.utils.box_workflow import encode_single_channel_mask_b64
    from services.export_service import ExportService
    from services.file_list_data_service import is_detect_only_json

    img_path = tmp_path / "draft_mask.png"
    Image.fromarray(np.full((80, 80, 3), 255, dtype=np.uint8)).save(img_path)
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    detect_mask = np.zeros((80, 80), dtype=np.uint8)
    detect_mask[10:20, 10:20] = 255
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "detect_mask_raw": encode_single_channel_mask_b64(detect_mask),
                    "regions": [
                        {
                            "lines": [_make_rect_pts(10, 10, 40, 30).tolist()],
                            "center": [25.0, 20.0],
                            "angle": 0.0,
                            "text": "",
                            "translation": "",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    export_service = ExportService()
    regions = [
        {
            "lines": [_make_rect_pts(10, 10, 40, 30).tolist()],
            "center": [25.0, 20.0],
            "angle": 0.0,
            "text": "",
            "translation": "",
        }
    ]

    # Saving with an all-zero mask keeps the detect-only draft intact without writing empty mask_raw.
    export_service.save_editor_project(
        str(img_path), regions, np.zeros((80, 80), dtype=np.uint8), config={}
    )
    saved_zero = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert saved_zero.get("detect_only") is True
    assert "mask_raw" not in saved_zero
    assert saved_zero.get("detect_mask_raw")
    assert is_detect_only_json(str(json_path)) is True

    # Painting a real mask (even before entering any translation) clears detect_only on disk.
    painted_mask = np.zeros((80, 80), dtype=np.uint8)
    painted_mask[15:30, 15:35] = 255
    export_service.save_editor_project(str(img_path), regions, painted_mask, config={})
    saved_painted = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "mask_raw" in saved_painted
    assert saved_painted.get("detect_only") is not True
    assert "detect_only" not in saved_painted
    assert is_detect_only_json(str(json_path)) is False


def test_translate_from_boxes_upscale_ratio_reference_and_font_size_rescaling(tmp_path):
    # Case 1: Saved JSON already recorded upscale_ratio=2 without detect_mask_raw;
    # resuming at 200x200 (2x of 100x100) must NOT double-scale boxes to 4x.
    img_path = tmp_path / "upscaled_no_mask.png"
    Image.fromarray(np.full((200, 200, 3), 255, dtype=np.uint8)).save(img_path)
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    box_2x = _make_rect_pts(40, 40, 120, 90).tolist()
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 100,
                    "original_height": 100,
                    "upscale_ratio": "x2",
                    "regions": [
                        {
                            "lines": [box_2x],
                            "center": [80.0, 65.0],
                            "angle": 0.0,
                            "font_size": 24,
                            "text": "こんにちは",
                            "translation": "",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    translator = MangaTranslator(params={"translate_from_boxes": True, "use_gpu": False})
    cfg = Config()
    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        ctx = asyncio.run(translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    assert len(ctx.text_regions) == 1
    assert np.allclose(ctx.text_regions[0].lines[0], _make_rect_pts(40, 40, 120, 90), atol=1.0)
    assert ctx.text_regions[0].font_size == 24

    # Case 2: Saved at 100x100 (1x, no upscale_ratio), resumed at 200x200 (2x):
    # non-custom box font_size scales proportionally in both preset_text and OCR paths.
    img_path2 = tmp_path / "rescaled_font.png"
    Image.fromarray(np.full((200, 200, 3), 255, dtype=np.uint8)).save(img_path2)
    json_path2 = Path(get_json_path(str(img_path2), create_dir=True))
    json_path2.write_text(
        json.dumps(
            {
                str(img_path2): {
                    "detect_only": True,
                    "original_width": 100,
                    "original_height": 100,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(10, 10, 50, 30).tolist()],
                            "center": [30.0, 20.0],
                            "angle": 0.0,
                            "font_size": 16,
                            "text": "プリセット",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(10, 45, 50, 65).tolist()],
                            "center": [30.0, 55.0],
                            "angle": 0.0,
                            "font_size": 18,
                            "text": "",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    async def fake_ocr(self, config, ctx):
        for tl in ctx.textlines:
            tl.text = "テスト"
            tl.prob = 0.99
        return ctx.textlines

    async def fake_color(self, config, ctx):
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 0, 0, 0
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    img2 = Image.open(img_path2)
    img2.name = str(img_path2)
    try:
        with patch.object(MangaTranslator, "_run_ocr", fake_ocr), patch.object(
            MangaTranslator, "_run_text_color", fake_color
        ):
            ctx2 = asyncio.run(translator._translate_until_translation(img2, cfg))
    finally:
        img2.close()

    by_text = {r.text: r for r in ctx2.text_regions}
    assert by_text["プリセット"].font_size == 32
    assert by_text["テスト"].font_size == 36


@pytest.mark.parametrize("translator_kind", [Translator.openai, Translator.openai_hq])
def test_translate_from_boxes_writes_back_detect_only_json_when_save_text_disabled(
    tmp_path, translator_kind
):
    from services.file_list_data_service import is_detect_only_json

    img_path = tmp_path / f"page_no_save_text_{translator_kind.value}.png"
    out_dir = tmp_path / f"out_{translator_kind.value}"
    out_dir.mkdir()
    Image.fromarray(np.full((100, 100, 3), 255, dtype=np.uint8)).save(img_path)

    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 100,
                    "original_height": 100,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(15, 20, 85, 55).tolist()],
                            "center": [50.0, 37.5],
                            "angle": 0.0,
                            "font_size": 20,
                            "text": "こんにちは",
                            "translation": "",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    assert is_detect_only_json(str(json_path)) is True

    async def fake_translate_batch(self, preprocessed_contexts, batch_size):
        for ctx, _cfg in preprocessed_contexts:
            for region in ctx.text_regions or []:
                region.translation = "你好"
        return preprocessed_contexts

    async def fake_batch_translate_texts(self, texts, config, ctx, batch_contexts=None, **kwargs):
        return ["你好" for _ in texts]

    async def fake_complete(self, ctx, config):
        ctx.mask = np.zeros((100, 100), dtype=np.uint8)
        ctx.img_inpainted = np.full((100, 100, 3), 255, dtype=np.uint8)
        ctx.result = Image.fromarray(ctx.img_inpainted)
        return ctx

    translator = MangaTranslator(
        params={
            "translate_from_boxes": True,
            "save_text": False,
            "use_gpu": False,
        }
    )
    cfg = Config()
    cfg.translator.translator = translator_kind
    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": True,
        "input_folders": set(),
    }

    with patch.object(
        MangaTranslator, "_batch_translate_contexts", fake_translate_batch
    ), patch.object(
        MangaTranslator, "_batch_translate_texts", fake_batch_translate_texts
    ), patch.object(
        MangaTranslator, "_complete_translation_pipeline", fake_complete
    ):
        results = asyncio.run(
            translator.translate_batch([(str(img_path), cfg)], batch_size=1, save_info=save_info)
        )

    assert len(results) == 1
    assert getattr(results[0], "translation_error", None) is None
    assert is_detect_only_json(str(json_path)) is False
    updated = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "detect_only" not in updated
    assert updated["regions"][0]["translation"] == "你好"


def test_detect_only_applies_model_bubble_filter_and_empty_bubble_guard(tmp_path):
    from manga_translator.config import Detector

    img_path = tmp_path / "bubble_filter_page.png"
    img_arr = np.full((320, 320, 3), 255, dtype=np.uint8)
    Image.fromarray(img_arr).save(img_path)

    detect_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(detect_mask, (35, 35), (105, 105), 255, -1)
    cv2.rectangle(detect_mask, (205, 35), (275, 105), 255, -1)

    bubble_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(bubble_mask, (15, 15), (135, 135), 255, -1)  # Only box A is inside a bubble.

    async def fake_dispatch_detection(*args, **kwargs):
        tl_a = Quadrilateral(_make_rect_pts(30, 30, 110, 110).astype(np.int64), "", 0.95)
        tl_b = Quadrilateral(_make_rect_pts(200, 30, 280, 110).astype(np.int64), "", 0.92)
        return [tl_a, tl_b], detect_mask.copy(), None

    async def fake_merge(textlines, width, height, config, **kwargs):
        return [
            TextBlock(lines=[tl.pts], texts=[tl.text], font_size=24, angle=0.0, prob=tl.prob)
            for tl in textlines
        ]

    # Case 1: Non-native bubble detector + use_model_bubble_filter=True ->
    # MangaLens primes ctx.bubble_mask during detect_only, caches it, and filters outside-bubble box B.
    cfg = Config()
    cfg.detector.detector = Detector.default
    cfg.ocr.use_model_bubble_filter = True
    cfg.ocr.model_bubble_overlap_threshold = 0.2

    detect_translator = MangaTranslator(
        params={"detect_only": True, "save_text": True, "use_gpu": False}
    )

    mangalens_calls = 0

    def fake_detect_bubbles(image, return_annotated=False, verbose=False):
        nonlocal mangalens_calls
        mangalens_calls += 1
        return SimpleNamespace(detections=[object()])

    with patch(
        "manga_translator.manga_translator.dispatch_detection", fake_dispatch_detection
    ), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ), patch(
        "manga_translator.manga_translator.detect_bubbles_with_mangalens",
        side_effect=fake_detect_bubbles,
    ), patch(
        "manga_translator.manga_translator.build_bubble_mask_from_mangalens_result",
        return_value=bubble_mask.copy(),
    ):
        results = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(results) == 1
    assert results[0].success is True
    assert mangalens_calls == 1
    json_path = Path(get_json_path(str(img_path), create_dir=False))
    entry = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert entry["detect_only"] is True
    assert entry.get("detect_bubble_mask")
    assert len(entry["regions"]) == 1
    assert entry["regions"][0]["center"][0] < 150.0

    # Case 2: Render-only bubble features (balloon_fill / solid_fill_pure_bubbles) WITHOUT
    # use_model_bubble_filter or SFX bubble exemption must NOT trigger MangaLens during detect_only.
    cfg_no_filter = Config()
    cfg_no_filter.detector.detector = Detector.default
    cfg_no_filter.ocr.use_model_bubble_filter = False
    cfg_no_filter.render.layout_mode = "balloon_fill"
    cfg_no_filter.inpainter.solid_fill_pure_bubbles = True
    mangalens_calls = 0

    with patch(
        "manga_translator.manga_translator.dispatch_detection", fake_dispatch_detection
    ), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ), patch(
        "manga_translator.manga_translator.detect_bubbles_with_mangalens",
        side_effect=fake_detect_bubbles,
    ):
        results2 = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg_no_filter)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(results2) == 1
    assert mangalens_calls == 0
    entry2 = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert len(entry2["regions"]) == 2

    # Case 3: Empty (all-zero) bubble_mask (e.g. bubbleless cover page) keeps all regions,
    # matching CommonOCR._should_ignore_region safety guard.
    with patch(
        "manga_translator.manga_translator.dispatch_detection", fake_dispatch_detection
    ), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ), patch(
        "manga_translator.manga_translator.detect_bubbles_with_mangalens",
        side_effect=fake_detect_bubbles,
    ), patch(
        "manga_translator.manga_translator.build_bubble_mask_from_mangalens_result",
        return_value=np.zeros((320, 320), dtype=np.uint8),
    ):
        results3 = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(results3) == 1
    entry3 = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert len(entry3["regions"]) == 2


def test_detect_only_applies_ignore_bubble_filter(tmp_path):
    img_path = tmp_path / "ignore_bubble_page.png"
    # Checkerboard halftone background (~50% light / 50% dark -> non-bubble screentone);
    # left region is a clean white speech bubble interior with dark text strokes inside.
    yy, xx = np.indices((320, 320))
    tone = np.where(((xx // 4) + (yy // 4)) % 2 == 0, 235, 40).astype(np.uint8)
    img_arr = np.stack([tone, tone, tone], axis=-1)
    img_arr[10:150, 10:150] = 255
    cv2.rectangle(img_arr, (55, 55), (95, 95), (20, 20, 20), -1)
    Image.fromarray(img_arr).save(img_path)

    detect_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(detect_mask, (40, 40), (110, 110), 255, -1)
    cv2.rectangle(detect_mask, (200, 40), (270, 110), 255, -1)

    async def fake_run_detection(self, config, ctx):
        tl_bubble = Quadrilateral(_make_rect_pts(40, 40, 110, 110).astype(np.int64), "", 0.95)
        tl_outside = Quadrilateral(_make_rect_pts(200, 40, 270, 110).astype(np.int64), "", 0.92)
        return [tl_bubble, tl_outside], detect_mask.copy(), None

    async def fake_merge(textlines, width, height, config, **kwargs):
        return [
            TextBlock(lines=[tl.pts], texts=[tl.text], font_size=24, angle=0.0, prob=tl.prob)
            for tl in textlines
        ]

    cfg = Config()
    cfg.ocr.ignore_bubble = 0.5

    detect_translator = MangaTranslator(
        params={"detect_only": True, "save_text": True, "use_gpu": False}
    )

    with patch.object(MangaTranslator, "_run_detection", fake_run_detection), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ):
        results = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(results) == 1
    assert results[0].success is True
    json_path = Path(get_json_path(str(img_path), create_dir=False))
    entry = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert len(entry["regions"]) == 1
    assert entry["regions"][0]["center"][0] < 150.0


def test_translate_from_boxes_skips_ocr_bubble_filters_to_preserve_reviewed_boxes(tmp_path):
    from manga_translator.ocr.common import should_ignore_bubble_region
    from manga_translator.utils.box_workflow import encode_single_channel_mask_b64

    img_path = tmp_path / "resume_reviewed_outside_box.png"
    yy, xx = np.indices((320, 320))
    tone = np.where(((xx // 4) + (yy // 4)) % 2 == 0, 235, 40).astype(np.uint8)
    img_arr = np.stack([tone, tone, tone], axis=-1)
    img_arr[10:150, 10:150] = 255
    cv2.rectangle(img_arr, (55, 55), (95, 95), (20, 20, 20), -1)
    Image.fromarray(img_arr).save(img_path)

    bubble_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(bubble_mask, (10, 10), (150, 150), 255, -1)

    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 320,
                    "original_height": 320,
                    "detect_bubble_mask": encode_single_channel_mask_b64(bubble_mask),
                    "regions": [
                        {
                            "lines": [_make_rect_pts(40, 40, 110, 110).tolist()],
                            "center": [75.0, 75.0],
                            "angle": 0.0,
                            "font_size": 24,
                            "text": "",
                            "translation": "",
                        },
                        {
                            "lines": [_make_rect_pts(200, 40, 270, 110).tolist()],
                            "center": [235.0, 75.0],
                            "angle": 0.0,
                            "font_size": 24,
                            "has_custom_white_frame": True,
                            "white_frame_rect_local": [-35.0, -35.0, 35.0, 35.0],
                            "text": "",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    observed_ocr_configs = []

    async def fake_dispatch_ocr(
        ocr_key, image, textlines, ocr_cfg, *args, bubble_mask=None, **kwargs
    ):
        observed_ocr_configs.append(
            (bool(ocr_cfg.use_model_bubble_filter), float(ocr_cfg.ignore_bubble))
        )
        out = []
        for idx, tl in enumerate(textlines):
            if should_ignore_bubble_region(
                image,
                tl,
                ocr_config=ocr_cfg,
                bubble_mask=bubble_mask,
                ignore_bubble=ocr_cfg.ignore_bubble,
            ):
                continue
            # Fail the second box on primary OCR to also exercise hybrid secondary OCR config.
            if len(observed_ocr_configs) == 1 and idx == 1:
                tl.text = ""
                tl.prob = 0.0
            else:
                tl.text = f"台詞{idx}" if tl.aabb.x < 150 else "枠外テキスト"
                tl.prob = 0.99
            out.append(tl)
        return out

    async def fake_color(self, config, ctx):
        for tl in ctx.textlines:
            tl.fg_r, tl.fg_g, tl.fg_b = 0, 0, 0
            tl.bg_r, tl.bg_g, tl.bg_b = 255, 255, 255
        return ctx.textlines

    cfg = Config()
    cfg.ocr.ocr = Ocr.mocr
    cfg.ocr.use_hybrid_ocr = True
    cfg.ocr.secondary_ocr = Ocr.ocr48px
    cfg.ocr.use_model_bubble_filter = True
    cfg.ocr.ignore_bubble = 0.5

    resume_translator = MangaTranslator(
        params={"translate_from_boxes": True, "use_gpu": False}
    )

    img = Image.open(img_path)
    img.name = str(img_path)
    try:
        with patch(
            "manga_translator.manga_translator.dispatch_ocr", fake_dispatch_ocr
        ), patch.object(MangaTranslator, "_run_text_color", fake_color):
            ctx = asyncio.run(resume_translator._translate_until_translation(img, cfg))
    finally:
        img.close()

    # Both primary and hybrid secondary OCR runs received bubble filters disabled.
    assert observed_ocr_configs == [(False, 0.0), (False, 0.0)]
    # Caller's Config object was NOT mutated.
    assert cfg.ocr.use_model_bubble_filter is True
    assert cfg.ocr.ignore_bubble == 0.5
    # Both inside-bubble and manually kept/added outside-bubble boxes survived!
    texts = {r.text for r in ctx.text_regions}
    assert texts == {"台詞0", "枠外テキスト"}


def test_bubble_filter_failure_guard_resume_skip_priming_and_border_clamp(tmp_path):
    from manga_translator.config import Detector
    from manga_translator.ocr.common import should_ignore_bubble_region

    # 1. MangaLens error during detect_only sets bubble_mask_failed=True and must NOT
    # persist an all-zero detect_bubble_mask into JSON.
    img_path = tmp_path / "mangalens_fail_page.png"
    img_arr = np.full((320, 320, 3), 255, dtype=np.uint8)
    Image.fromarray(img_arr).save(img_path)

    detect_mask = np.zeros((320, 320), dtype=np.uint8)
    cv2.rectangle(detect_mask, (40, 40), (110, 110), 255, -1)

    async def fake_dispatch_detection(*args, **kwargs):
        tl = Quadrilateral(_make_rect_pts(40, 40, 110, 110).astype(np.int64), "", 0.95)
        return [tl], detect_mask.copy(), None

    async def fake_merge(textlines, width, height, config, **kwargs):
        return [
            TextBlock(lines=[tl.pts], texts=[tl.text], font_size=24, angle=0.0, prob=tl.prob)
            for tl in textlines
        ]

    cfg = Config()
    cfg.detector.detector = Detector.default
    cfg.ocr.use_model_bubble_filter = True

    detect_translator = MangaTranslator(
        params={"detect_only": True, "save_text": True, "use_gpu": False}
    )

    with patch(
        "manga_translator.manga_translator.dispatch_detection", fake_dispatch_detection
    ), patch(
        "manga_translator.manga_translator.dispatch_textline_merge", fake_merge
    ), patch(
        "manga_translator.manga_translator.detect_bubbles_with_mangalens",
        side_effect=RuntimeError("simulated mangalens OOM"),
    ):
        results = asyncio.run(
            detect_translator.translate_batch(
                [(str(img_path), cfg)],
                save_info={"output_folder": str(tmp_path / "out"), "overwrite": True},
            )
        )

    assert len(results) == 1
    assert results[0].success is True
    json_path = Path(get_json_path(str(img_path), create_dir=False))
    entry = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "detect_bubble_mask" not in entry
    assert len(entry["regions"]) == 1

    # 2. translate_from_boxes without detect_bubble_mask must NOT call MangaLens when
    # only use_model_bubble_filter / use_sfx_filter are enabled (no render/inpaint/mask consumer),
    # nor on 0-box pages even when balloon_fill is enabled.
    resume_translator = MangaTranslator(
        params={"translate_from_boxes": True, "use_gpu": False}
    )
    cfg_resume = Config()
    cfg_resume.ocr.use_model_bubble_filter = True
    cfg_resume.detector.use_yolo_obb = True
    cfg_resume.detector.use_sfx_filter = True
    assert resume_translator._should_prime_bubble_cache(cfg_resume) is False

    # Downstream bubble consumer still primes when boxes exist, but 0-box page returns early first.
    cfg_balloon = Config()
    cfg_balloon.render.layout_mode = "balloon_fill"
    assert resume_translator._should_prime_bubble_cache(cfg_balloon) is True

    empty_img_path = tmp_path / "empty_boxes_page.png"
    Image.fromarray(img_arr).save(empty_img_path)
    empty_json_path = Path(get_json_path(str(empty_img_path), create_dir=True))
    empty_json_path.write_text(
        json.dumps(
            {
                str(empty_img_path): {
                    "detect_only": True,
                    "original_width": 320,
                    "original_height": 320,
                    "regions": [],
                }
            }
        ),
        encoding="utf-8",
    )
    empty_img = Image.open(empty_img_path)
    empty_img.name = str(empty_img_path)
    try:
        with patch(
            "manga_translator.manga_translator.detect_bubbles_with_mangalens",
            side_effect=AssertionError("MangaLens must not run on 0-box resume pages"),
        ):
            empty_ctx = asyncio.run(
                resume_translator._translate_until_translation(empty_img, cfg_balloon)
            )
    finally:
        empty_img.close()
    assert empty_ctx.text_regions == []
    assert empty_ctx._from_detect_only_json is True

    # 3. Border-adjacent box with negative x/y is clamped safely before is_bubble_advanced
    # (no NumPy negative-slice wraparound falsely discarding a white bubble).
    white_page = np.full((320, 320, 3), 255, dtype=np.uint8)
    cv2.rectangle(white_page, (18, 45), (58, 95), (20, 20, 20), 4)
    border_tl = Quadrilateral(_make_rect_pts(-4, 30, 70, 110).astype(np.int64), "", 0.95)
    assert (
        should_ignore_bubble_region(
            white_page,
            border_tl,
            ignore_bubble=0.5,
        )
        is False
    )


def test_detect_only_partial_and_empty_regions_preserve_draft_status_and_block_auto_export(tmp_path):
    from editor.controller_document_service import EditorControllerDocumentService
    from editor.controller_export_service import EditorControllerExportService, ExportJob
    from editor.document_state import ExportBase
    from editor.render_text_value import all_regions_have_translation
    from manga_translator.rendering.rich_text import legacy_line_breaks_to_document
    from services.export_service import BackendRenderResult, ExportService
    from services.file_list_data_service import is_detect_only_json

    assert all_regions_have_translation([]) is False

    img_path = tmp_path / "partial_draft.png"
    img = Image.fromarray(np.full((120, 120, 3), 255, dtype=np.uint8))
    img.save(img_path)
    json_path = Path(get_json_path(str(img_path), create_dir=True))

    box1 = {
        "lines": [_make_rect_pts(10, 10, 50, 40).tolist()],
        "center": [30.0, 25.0],
        "angle": 0.0,
        "text": "",
        "translation": "",
    }
    box2 = {
        "lines": [_make_rect_pts(60, 60, 110, 95).tolist()],
        "center": [85.0, 77.5],
        "angle": 0.0,
        "text": "",
        "translation": "",
    }
    json_path.write_text(
        json.dumps({str(img_path): {"detect_only": True, "regions": [box1, box2]}}),
        encoding="utf-8",
    )

    export_service = ExportService()

    # 1. Empty regions list (0-box page) must NOT trip Python all([]) == True.
    export_service.save_editor_project(str(img_path), [], mask=None, config={})
    assert is_detect_only_json(str(json_path)) is True

    # 2. Partial translation (1 of 2 boxes translated) must keep detect_only=True on disk.
    box1_translated = dict(box1, text="A", translation="手动试翻")
    export_service.save_editor_project(
        str(img_path), [box1_translated, box2], mask=None, config={}
    )
    assert is_detect_only_json(str(json_path)) is True

    # Document service must treat BOTH 0-box and partially translated detect_only drafts
    # as untranslated drafts so switching images never auto-exports a half-finished page.
    class _FakeModel:
        def __init__(self, regions, detect_only=True):
            self._regions = regions
            self._detect_only = detect_only

        def is_detect_only(self):
            return self._detect_only

        def set_detect_only(self, val):
            self._detect_only = bool(val)

        def get_refined_mask(self):
            return None

        def get_raw_mask(self):
            return None

        def get_regions(self):
            return self._regions

    fake_ctrl = SimpleNamespace(model=_FakeModel([], detect_only=True))
    doc_svc = EditorControllerDocumentService.__new__(EditorControllerDocumentService)
    doc_svc.controller = fake_ctrl
    assert doc_svc._is_untranslated_detection_draft() is True

    fake_ctrl.model = _FakeModel([box1_translated, box2], detect_only=True)
    assert doc_svc._is_untranslated_detection_draft() is True

    # 3. Once ALL boxes have translation (including rich-text-only), draft ends and auto-export is allowed.
    box2_rich = dict(
        box2,
        text="",
        translation="",
        translation_rich=legacy_line_breaks_to_document("轰！").to_dict(),
    )
    fake_ctrl.model = _FakeModel([box1_translated, box2_rich], detect_only=True)
    assert doc_svc._is_untranslated_detection_draft() is False

    export_service.save_editor_project(
        str(img_path), [box1_translated, box2_rich], mask=None, config={}
    )
    assert is_detect_only_json(str(json_path)) is False

    # 4. Manual export (automatic=False) on a partially translated detect_only draft clears detect_only
    # and skip_font_scaling while keeping LF line endings.
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "skip_font_scaling": False,
                    "regions": [box1_translated, box2],
                }
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "manual_out.png"
    src_copy = img.copy()
    job = ExportJob(
        automatic=False,
        source_path=str(img_path),
        output_path=str(out_path),
        export_base=ExportBase(
            kind="source",
            source_image=src_copy,
            render_image=src_copy,
            mask=None,
            inpaint_key=None,
        ),
        regions=[box1_translated, box2],
        config={},
    )
    try:
        with patch.object(
            ExportService,
            "_execute_backend_render",
            return_value=BackendRenderResult(image=img.copy(), generated_inpainted_image=None),
        ):
            res = export_service.execute_export_job(job)
    finally:
        job.release_resources()
    assert res.error is None
    assert res.detect_only_cleared is True
    assert out_path.exists()
    assert is_detect_only_json(str(json_path)) is False
    raw_bytes = json_path.read_bytes()
    assert b"\r\n" not in raw_bytes
    cleared_entry = next(iter(json.loads(raw_bytes.decode("utf-8")).values()))
    assert "detect_only" not in cleared_entry
    assert "skip_font_scaling" not in cleared_entry


@pytest.mark.parametrize("translator_kind", [Translator.openai, Translator.openai_hq])
def test_translate_from_boxes_preserves_manual_translations_and_resumes_remaining_boxes(
    tmp_path, translator_kind
):
    from manga_translator.rendering.rich_text import legacy_line_breaks_to_document
    from services.file_list_data_service import is_detect_only_json

    img_path = tmp_path / f"partial_resume_{translator_kind.value}.png"
    out_dir = tmp_path / f"out_partial_{translator_kind.value}"
    out_dir.mkdir()
    Image.fromarray(np.full((240, 240, 3), 255, dtype=np.uint8)).save(img_path)

    rich_doc = legacy_line_breaks_to_document("咚！[BR]轰！").to_dict()
    rich_doc["blocks"][0]["inlines"][0]["style"] = {"color": "#FF0000"}
    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 240,
                    "original_height": 240,
                    "regions": [
                        # Box 0: manually translated numeric/identical text (must NOT be OCR'd, re-translated, or filtered)
                        {
                            "lines": [_make_rect_pts(10, 10, 90, 40).tolist()],
                            "center": [50.0, 25.0],
                            "angle": 0.0,
                            "font_size": 22,
                            "text": "100",
                            "translation": "100",
                        },
                        # Box 1: untouched detection box (must run OCR + translation)
                        {
                            "lines": [_make_rect_pts(10, 60, 110, 95).tolist()],
                            "center": [60.0, 77.5],
                            "angle": 0.0,
                            "font_size": 22,
                            "text": "",
                            "translation": "",
                        },
                        # Box 2: manually translated rich-text SFX with EMPTY source text (must NOT be OCR'd or dropped)
                        {
                            "lines": [_make_rect_pts(10, 120, 110, 160).tolist()],
                            "center": [60.0, 140.0],
                            "angle": 0.0,
                            "font_size": 26,
                            "text": "",
                            "translation": "",
                            "translation_rich": rich_doc,
                        },
                        # Box 3: OCR-only box with preset source text, empty translation (skip OCR, run translation)
                        {
                            "lines": [_make_rect_pts(10, 180, 110, 215).tolist()],
                            "center": [60.0, 197.5],
                            "angle": 0.0,
                            "font_size": 22,
                            "text": "WORLD",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    ocr_seen_counts: list[int] = []
    translated_inputs: list[list[str]] = []
    hq_batch_orders: list[list[int]] = []

    async def fake_run_ocr(self, config, ctx):
        ocr_seen_counts.append(len(ctx.textlines))
        for tl in ctx.textlines:
            tl.text = "HELLO"
            tl.prob = 0.95
        return ctx.textlines

    async def fake_run_text_color(self, config, ctx):
        return ctx.textlines

    async def fake_batch_translate_texts(self, texts, config, ctx, batch_contexts=None, **kwargs):
        translated_inputs.append(list(texts))
        hq_data = getattr(ctx, "high_quality_batch_data", None)
        if hq_data:
            hq_batch_orders.append(list(hq_data[0]["text_order"]))
            assert len(hq_data[0]["text_regions"]) == len(texts)
        return [f"ZH:{t}" for t in texts]

    async def fake_complete(self, ctx, config):
        ctx.mask = np.zeros((240, 240), dtype=np.uint8)
        ctx.img_inpainted = np.full((240, 240, 3), 255, dtype=np.uint8)
        ctx.result = Image.fromarray(ctx.img_inpainted)
        return ctx

    translator = MangaTranslator(
        params={
            "translate_from_boxes": True,
            "save_text": False,
            "use_gpu": False,
        }
    )
    cfg = Config()
    cfg.translator.translator = translator_kind
    cfg.translator.target_lang = "CHS"
    cfg.translator.remove_trailing_period = True
    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": True,
        "input_folders": set(),
    }

    with patch.object(MangaTranslator, "_run_ocr", fake_run_ocr), patch.object(
        MangaTranslator, "_run_text_color", fake_run_text_color
    ), patch.object(
        MangaTranslator, "_batch_translate_texts", fake_batch_translate_texts
    ), patch.object(
        MangaTranslator, "_complete_translation_pipeline", fake_complete
    ):
        results = asyncio.run(
            translator.translate_batch([(str(img_path), cfg)], batch_size=1, save_info=save_info)
        )

    assert len(results) == 1
    assert getattr(results[0], "translation_error", None) is None
    # Only Box 1 needed OCR!
    assert ocr_seen_counts == [1]
    # Only Box 1 ("HELLO") and Box 3 ("WORLD") needed translation!
    assert len(translated_inputs) == 1
    assert set(translated_inputs[0]) == {"HELLO", "WORLD"}
    if translator_kind == Translator.openai_hq:
        assert hq_batch_orders == [[1, 2]]

    assert is_detect_only_json(str(json_path)) is False
    updated = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert "detect_only" not in updated
    regions = updated["regions"]
    assert len(regions) == 4
    translations = [r["translation"] for r in regions]
    assert "100" in translations
    assert "ZH:HELLO" in translations
    assert "ZH:WORLD" in translations
    rich_regions = [r for r in regions if r.get("translation_rich") is not None]
    assert len(rich_regions) == 1
    assert "咚！" in rich_regions[0]["translation"]
    assert "轰！" in rich_regions[0]["translation"]


@pytest.mark.parametrize("translator_kind", [Translator.openai, Translator.openai_hq])
def test_translate_from_boxes_skips_translator_api_when_all_boxes_already_translated(
    tmp_path, translator_kind
):
    from services.file_list_data_service import is_detect_only_json

    img_path = tmp_path / f"all_preset_{translator_kind.value}.png"
    out_dir = tmp_path / f"out_all_preset_{translator_kind.value}"
    out_dir.mkdir()
    Image.fromarray(np.full((120, 120, 3), 255, dtype=np.uint8)).save(img_path)

    json_path = Path(get_json_path(str(img_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(img_path): {
                    "detect_only": True,
                    "original_width": 120,
                    "original_height": 120,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(15, 20, 95, 60).tolist()],
                            "center": [55.0, 40.0],
                            "angle": 0.0,
                            "font_size": 22,
                            "text": "HELLO",
                            "translation": "已经手翻好",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    async def fake_complete(self, ctx, config):
        ctx.mask = np.zeros((120, 120), dtype=np.uint8)
        ctx.img_inpainted = np.full((120, 120, 3), 255, dtype=np.uint8)
        ctx.result = Image.fromarray(ctx.img_inpainted)
        return ctx

    translator = MangaTranslator(
        params={
            "translate_from_boxes": True,
            "save_text": False,
            "use_gpu": False,
        }
    )
    cfg = Config()
    cfg.translator.translator = translator_kind
    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": True,
        "input_folders": set(),
    }

    with patch.object(
        MangaTranslator, "_run_ocr", new_callable=AsyncMock
    ) as mock_ocr, patch.object(
        MangaTranslator, "_batch_translate_texts", new_callable=AsyncMock
    ) as mock_trans, patch.object(
        MangaTranslator, "_complete_translation_pipeline", fake_complete
    ):
        results = asyncio.run(
            translator.translate_batch([(str(img_path), cfg)], batch_size=1, save_info=save_info)
        )

    assert len(results) == 1
    mock_ocr.assert_not_awaited()
    mock_trans.assert_not_awaited()
    assert is_detect_only_json(str(json_path)) is False
    updated = next(iter(json.loads(json_path.read_text(encoding="utf-8")).values()))
    assert updated["regions"][0]["translation"] == "已经手翻好"
    assert len(translator.all_page_translations) == 1
    assert translator.all_page_translations[0][0]["translation"] == "已经手翻好"


def test_translate_from_boxes_hq_mixed_batch_skips_fully_translated_page_without_index_shift(
    tmp_path,
):
    img0 = tmp_path / "hq_mix_0.png"
    img1 = tmp_path / "hq_mix_1.png"
    out_dir = tmp_path / "out_hq_mix"
    out_dir.mkdir()
    for p in (img0, img1):
        Image.fromarray(np.full((160, 160, 3), 255, dtype=np.uint8)).save(p)

    # Page 0: fully pre-translated
    Path(get_json_path(str(img0), create_dir=True)).write_text(
        json.dumps(
            {
                str(img0): {
                    "detect_only": True,
                    "original_width": 160,
                    "original_height": 160,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(15, 20, 100, 60).tolist()],
                            "center": [57.5, 40.0],
                            "angle": 0.0,
                            "font_size": 20,
                            "text": "P0_SRC",
                            "translation": "P0_MANUAL",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    # Page 1: box 0 pre-translated, box 1 untranslated
    Path(get_json_path(str(img1), create_dir=True)).write_text(
        json.dumps(
            {
                str(img1): {
                    "detect_only": True,
                    "original_width": 160,
                    "original_height": 160,
                    "regions": [
                        {
                            "lines": [_make_rect_pts(15, 15, 100, 55).tolist()],
                            "center": [57.5, 35.0],
                            "angle": 0.0,
                            "font_size": 20,
                            "text": "P1_KEEP",
                            "translation": "P1_MANUAL",
                        },
                        {
                            "lines": [_make_rect_pts(15, 90, 100, 130).tolist()],
                            "center": [57.5, 110.0],
                            "angle": 0.0,
                            "font_size": 20,
                            "text": "P1_TODO",
                            "translation": "",
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    seen_hq_payload = {}

    async def fake_batch_translate_texts(self, texts, config, ctx, batch_contexts=None, **kwargs):
        seen_hq_payload["texts"] = list(texts)
        seen_hq_payload["batch_len"] = len(ctx.high_quality_batch_data)
        seen_hq_payload["text_order"] = list(ctx.high_quality_batch_data[0]["text_order"])
        return ["P1_TRANSLATED"]

    async def fake_complete(self, ctx, config):
        ctx.mask = np.zeros((160, 160), dtype=np.uint8)
        ctx.img_inpainted = np.full((160, 160, 3), 255, dtype=np.uint8)
        ctx.result = Image.fromarray(ctx.img_inpainted)
        return ctx

    translator = MangaTranslator(
        params={"translate_from_boxes": True, "save_text": False, "use_gpu": False}
    )
    cfg = Config()
    cfg.translator.translator = Translator.openai_hq
    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": True,
        "input_folders": set(),
    }

    with patch.object(
        MangaTranslator, "_batch_translate_texts", fake_batch_translate_texts
    ), patch.object(
        MangaTranslator, "_complete_translation_pipeline", fake_complete
    ):
        results = asyncio.run(
            translator.translate_batch(
                [(str(img0), cfg), (str(img1), cfg)], batch_size=2, save_info=save_info
            )
        )

    assert len(results) == 2
    assert seen_hq_payload == {
        "texts": ["P1_TODO"],
        "batch_len": 1,
        "text_order": [1],
    }
    j0 = next(iter(json.loads(Path(get_json_path(str(img0), create_dir=False)).read_text(encoding="utf-8")).values()))
    j1 = next(iter(json.loads(Path(get_json_path(str(img1), create_dir=False)).read_text(encoding="utf-8")).values()))
    assert [r["translation"] for r in j0["regions"]] == ["P0_MANUAL"]
    assert set(r["translation"] for r in j1["regions"]) == {"P1_MANUAL", "P1_TRANSLATED"}
    assert len(translator.all_page_translations) == 2


def test_preset_translation_skips_render_replacements_and_handles_malformed_rich_text():
    from editor.render_text_value import region_has_translation
    from manga_translator.rendering.rich_text import legacy_line_breaks_to_document
    from manga_translator.rendering.text_replacement_layout import (
        prepare_text_replacements_for_layout,
        sync_translation_raw_from_layout,
    )

    # 1. Malformed or empty translation_rich must never raise and must fall back to plain translation.
    malformed = {"format": "richtext.v1", "blocks": "corrupted"}
    empty_rich = {"format": "richtext.v1", "blocks": []}
    for bad_rich in (malformed, empty_rich):
        r_with_plain = {"translation": "手翻保底", "translation_rich": bad_rich}
        r_without_plain = {"translation": "", "translation_rich": bad_rich}
        assert region_has_translation(r_with_plain) is True
        assert region_has_translation(r_without_plain) is False
        tr, raw, rich, ok = MangaTranslator._extract_saved_preset_translation(r_with_plain)
        assert (tr, raw, rich, ok) == ("手翻保底", "手翻保底", None, True)
        assert MangaTranslator._extract_saved_preset_translation(r_without_plain) == ("", "", None, False)

    # 2. Render text replacement / rich-text rules must not double-apply on preset-translated regions,
    #    while still running normally on newly translated regions.
    preset_plain = TextBlock(
        lines=[_make_rect_pts(10, 10, 100, 50)],
        texts=["SRC"],
        translation="已替换终稿",
        translation_raw="原始译文",
    )
    preset_plain._preset_translation = True

    styled_rich = legacy_line_breaks_to_document("手动样式").to_dict()
    styled_rich["blocks"][0]["inlines"][0]["style"] = {"color": "#112233"}
    preset_rich = TextBlock(
        lines=[_make_rect_pts(10, 60, 100, 100)],
        texts=[""],
        translation="手动样式",
        translation_rich=styled_rich,
    )
    preset_rich._preset_translation = True

    fresh_region = TextBlock(
        lines=[_make_rect_pts(10, 110, 100, 150)],
        texts=["NEW"],
        translation="新译文",
    )

    with patch(
        "manga_translator.rendering.text_replacements.load_replacements",
        return_value={"已替换终稿": "被二次替换", "新译文": "新译文_已替换"},
    ), patch(
        "manga_translator.rendering.text_replacements.apply_replacements",
        side_effect=lambda txt, _d, rules: rules.get(txt, txt),
    ), patch(
        "manga_translator.rendering.rich_text_rules.apply_rich_text_rules_to_region",
        side_effect=lambda reg: setattr(reg, "_rule_applied", True),
    ):
        cfg_render = Config()
        prepare_text_replacements_for_layout(
            [preset_plain, preset_rich, fresh_region],
            cfg_render,
            resolve_render_horizontal=lambda _r: True,
        )
        sync_translation_raw_from_layout([preset_plain, preset_rich, fresh_region], cfg_render)

    assert preset_plain.translation == "已替换终稿"
    assert preset_plain.translation_raw == "原始译文"
    assert getattr(preset_plain, "_rule_applied", False) is False
    assert preset_rich.translation_rich["blocks"][0]["inlines"][0]["style"] == {"color": "#112233"}
    assert getattr(preset_rich, "_rule_applied", False) is False
    assert fresh_region.translation == "新译文_已替换"
    assert fresh_region.translation_raw == "新译文"
    assert getattr(fresh_region, "_rule_applied", False) is True


