import _bootstrap  # noqa: F401

"""Regression tests for Issue #291: load_text editor white-frame fidelity & non-destructive JSON updates."""

import asyncio
import copy
import json
import os
import tempfile

import numpy as np
import pytest
from PIL import Image

from editor.controller_export_service import EditorControllerExportService
from editor.region_geometry_state import RegionGeometryState
from editor.region_render_snapshot import RegionRenderSnapshot
from manga_translator.config import Config, InpainterConfig, RenderConfig, TranslatorConfig
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils.path_manager import get_json_path
from manga_translator.utils.textblock import (
    TextBlock,
    apply_saved_render_frame_to_region_dict,
)


def _rotated_custom_region():
    return {
        "lines": [
            [
                [1234.16811802008, -31.752058079439053],
                [1381.83186345011, -31.105308069501007],
                [1381.83188197992, 1202.752058079439],
                [1234.16813654989, 1202.105308079439],
            ]
        ],
        "texts": ["hello"],
        "text": "hello",
        "translation": "测试文本",
        "angle": -31.6805128525027,
        "font_size": 48,
        "direction": "vertical",
        "alignment": "center",
        "white_frame_rect_local": [-60.0, -626.0, 64.0, 394.0],
        "has_custom_white_frame": True,
        "render_box_rect_local": [-50.0, -610.0, 54.0, 380.0],
    }


def test_apply_saved_render_frame_matches_editor_export_for_rotated_white_frame():
    region = _rotated_custom_region()
    editor_snapshot = RegionRenderSnapshot.from_sources(
        0,
        region,
        RegionGeometryState.from_region_data(region),
    )

    editor_copy = copy.deepcopy(region)
    EditorControllerExportService.apply_white_frame_center(editor_copy)

    backend_copy = copy.deepcopy(region)
    apply_saved_render_frame_to_region_dict(backend_copy)

    assert backend_copy["center"] == pytest.approx(editor_copy["center"])
    assert backend_copy["center"] == pytest.approx(editor_snapshot.render_center)


def test_apply_saved_render_frame_matches_editor_export_for_perspective_quad():
    region = {
        "lines": [[[100.0, 100.0], [300.0, 100.0], [300.0, 180.0], [100.0, 180.0]]],
        "center": [200.0, 140.0],
        "angle": 18.5,
        "has_custom_white_frame": True,
        "white_frame_quad_local": [
            [-110.0, -45.0],
            [95.0, -30.0],
            [120.0, 50.0],
            [-95.0, 42.0],
        ],
    }
    expected_quad = EditorControllerExportService._perspective_quad_world(region)
    assert expected_quad is not None

    backend_copy = copy.deepcopy(region)
    apply_saved_render_frame_to_region_dict(backend_copy)

    assert np.allclose(
        np.asarray(backend_copy["perspective_quad"], dtype=np.float64),
        np.asarray(expected_quad, dtype=np.float64),
    )
    assert backend_copy["center"] == pytest.approx([
        float(np.mean([p[0] for p in expected_quad])),
        float(np.mean([p[1] for p in expected_quad])),
    ])


def test_apply_saved_render_frame_respects_has_custom_white_frame_precedence():
    region = {
        "lines": [[[100.0, 100.0], [200.0, 100.0], [200.0, 140.0], [100.0, 140.0]]],
        "center": [150.0, 120.0],
        "angle": 0.0,
        "has_custom_white_frame": False,
        "white_frame_rect_local": [-200.0, -20.0, -100.0, 20.0],
        "render_box_rect_local": [10.0, -10.0, 50.0, 10.0],
    }
    apply_saved_render_frame_to_region_dict(region)
    # Must prefer render_box_rect_local (local center x=30) over stale white_frame_rect_local
    assert region["center"] == pytest.approx([180.0, 120.0])

    # Legacy JSON without has_custom_white_frame or render_box_rect_local falls back to white_frame_rect_local
    legacy = {
        "lines": [[[100.0, 100.0], [200.0, 100.0], [200.0, 140.0], [100.0, 140.0]]],
        "center": [150.0, 120.0],
        "angle": 0.0,
        "white_frame_rect_local": [-90.0, -20.0, 10.0, 20.0],
    }
    apply_saved_render_frame_to_region_dict(legacy)
    assert legacy["center"] == pytest.approx([110.0, 120.0])


def test_load_text_disk_matches_editor_export_and_preserves_editor_json():
    """Disk load_text on an editor-saved JSON renders identically to editor export and never wipes white frames."""
    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "sample.png")
        out_dir = os.path.join(tmp, "out")
        os.makedirs(out_dir, exist_ok=True)
        Image.new("RGB", (600, 300), (245, 245, 245)).save(img_path)

        # Save inpainted image so load_text uses the same clean background without running ML inpainting
        inpainted_dir = os.path.join(tmp, "manga_translator_work", "inpainted")
        os.makedirs(inpainted_dir, exist_ok=True)
        inpainted_path = os.path.join(inpainted_dir, "sample_inpainted.png")
        inpainted_rgb = np.full((300, 600, 3), 245, dtype=np.uint8)
        Image.fromarray(inpainted_rgb).save(inpainted_path)

        import base64
        import cv2

        mask = np.zeros((300, 600), dtype=np.uint8)
        mask[110:190, 200:460] = 255
        _, buf = cv2.imencode(".png", mask)
        mask_b64 = base64.b64encode(buf).decode("utf-8")

        authored_region = {
            "lines": [[[200.0, 120.0], [460.0, 120.0], [460.0, 180.0], [200.0, 180.0]]],
            "center": [330.0, 150.0],
            "texts": ["original"],
            "text": "original",
            "translation": "测试平移文字",
            "translation_raw": "测试平移文字",
            "angle": 0,
            "font_size": 36,
            "direction": "horizontal",
            "alignment": "left",
            "target_lang": "CHS",
            "source_lang": "ENG",
            "line_spacing": 1.0,
            "letter_spacing": 1.0,
            "stroke_width": 0.08,
            "prob": 1.0,
            "font_family": "SimHei",
            "font_color": "#112233",
            "bg_color": [255, 255, 255],
            "has_custom_white_frame": True,
            # Shifted -150 px in X and +30 px in Y relative to center [330, 150] -> world center [180, 180]
            "white_frame_rect_local": [-260.0, 10.0, -40.0, 50.0],
            "render_box_rect_local": [-260.0, 10.0, -40.0, 50.0],
            "custom_user_meta": {"keep": True},
        }
        original_json_payload = {
            os.path.abspath(img_path): {
                "regions": [copy.deepcopy(authored_region)],
                "mask_raw": mask_b64,
                "mask_is_refined": True,
                "skip_text_replacements": True,
                "last_export_dir": os.path.join(tmp, "old_out"),
            }
        }
        json_path = get_json_path(img_path, create_dir=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(original_json_payload, f, ensure_ascii=False, indent=4)

        cfg = Config(
            translator=TranslatorConfig(translator="none", target_lang="CHS"),
            inpainter=InpainterConfig(inpainter="none"),
            render=RenderConfig(direction="vertical", alignment="right", font_family="SimHei"),
        )

        # 1) Run main-page disk load_text
        disk_translator = MangaTranslator(params={"load_text": True, "save_text": True, "translator": "none"})
        with Image.open(img_path) as im:
            im.name = img_path
            ctx_disk = asyncio.run(
                disk_translator.translate(
                    im,
                    cfg,
                    image_name=img_path,
                    save_info={
                        "output_folder": out_dir,
                        "format": "png",
                        "overwrite": True,
                        "save_to_source_dir": False,
                    },
                )
            )
        assert ctx_disk.output_path and os.path.exists(ctx_disk.output_path)
        with Image.open(ctx_disk.output_path) as disk_im:
            disk_arr = np.array(disk_im.convert("RGB"))

        # 2) Run editor-style preloaded export on the exact same authored region
        editor_region = copy.deepcopy(authored_region)
        EditorControllerExportService.apply_white_frame_center(editor_region)
        preloaded_translator = MangaTranslator(params={"load_text": True, "save_text": False, "translator": "none"})
        preloaded_translator.set_preloaded_load_text_payload(
            img_path,
            {
                "regions": [editor_region],
                "mask_raw": mask,
                "mask_is_refined": True,
                "skip_font_scaling": True,
                "skip_text_replacements": True,
                "editor_export_base_kind": "paired",
                "inpainted_rgb": inpainted_rgb,
            },
        )
        with Image.open(img_path) as im:
            im.name = img_path
            ctx_editor = asyncio.run(preloaded_translator.translate(im, cfg, image_name=img_path))
        assert ctx_editor.result is not None
        editor_arr = np.array(ctx_editor.result.convert("RGB"))

        # Rendered pixels must match editor export pixel-for-pixel
        assert np.array_equal(disk_arr, editor_arr)
        # Verify text actually rendered near shifted x=180 (not unshifted x=330)
        diff_mask = np.any(disk_arr != 245, axis=2)
        ys, xs = np.where(diff_mask)
        assert len(xs) > 0
        assert abs(float(xs.mean()) - 180.0) < 25.0
        assert abs(float(ys.mean()) - 180.0) < 20.0

        # Disk JSON regions must be completely preserved (white_frame, direction, alignment, custom keys)
        with open(json_path, "r", encoding="utf-8") as f:
            after_json = json.load(f)
        after_entry = next(iter(after_json.values()))
        assert after_entry["regions"] == [authored_region]
        assert after_entry["last_export_dir"] == out_dir
        assert after_entry["last_output_path"] == os.path.join(out_dir, "sample.png")
        assert after_entry["mask_raw"] == mask_b64

        # Second run to same output_dir should not even rewrite the JSON file
        mtime_before = os.path.getmtime(json_path)
        with Image.open(img_path) as im:
            im.name = img_path
            ctx_disk_2 = asyncio.run(
                disk_translator.translate(
                    im,
                    cfg,
                    image_name=img_path,
                    save_info={
                        "output_folder": out_dir,
                        "format": "png",
                        "overwrite": True,
                        "save_to_source_dir": False,
                    },
                )
            )
        assert ctx_disk_2.output_path and os.path.exists(ctx_disk_2.output_path)
        with Image.open(ctx_disk_2.output_path) as disk_im_2:
            assert np.array_equal(np.array(disk_im_2.convert("RGB")), editor_arr)
        assert os.path.getmtime(json_path) == mtime_before


def test_json_loaded_angled_textblock_to_dict_does_not_double_unrotate():
    """Loaded JSON regions already hold unrotated lines; re-serializing via to_dict must not unrotate again."""
    # Fresh detector-produced rotated polygon at +30 deg around (200, 100)
    cx, cy = 200.0, 100.0
    angle = 30.0
    unrotated_rect = np.array([
        [150.0, 80.0],
        [250.0, 80.0],
        [250.0, 120.0],
        [150.0, 120.0],
    ])
    rad = np.deg2rad(angle)
    cos_a, sin_a = np.cos(rad), np.sin(rad)
    rotated_rect = np.array([
        [cx + (x - cx) * cos_a - (y - cy) * sin_a, cy + (x - cx) * sin_a + (y - cy) * cos_a]
        for x, y in unrotated_rect
    ])

    # 1) Fresh TextBlock unrotates lines on to_dict()
    fresh = TextBlock(lines=np.array([rotated_rect]), texts=["a"], angle=angle, font_size=20)
    first_saved = fresh.to_dict()
    assert np.allclose(np.array(first_saved["lines"][0]), unrotated_rect, atol=1e-3)

    # 2) Reloaded via _load_text_and_regions_from_file must NOT unrotate a second time on to_dict()
    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "angled.png")
        Image.new("RGB", (400, 200), "white").save(img_path)
        json_path = get_json_path(img_path, create_dir=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(
                {os.path.abspath(img_path): {"regions": [first_saved], "skip_font_scaling": False}},
                f,
                ensure_ascii=False,
                indent=4,
            )

        translator = MangaTranslator(params={"translate_json_only": True, "translator": "none"})
        cfg = Config(translator=TranslatorConfig(translator="none", target_lang="CHS"))
        loaded_regions, *_ = translator._load_text_and_regions_from_file(img_path, cfg)
        assert len(loaded_regions) == 1
        second_saved = loaded_regions[0].to_dict()
        assert np.allclose(np.array(second_saved["lines"][0]), np.array(first_saved["lines"][0]), atol=1e-4)
        assert second_saved["center"] == pytest.approx(first_saved["center"], abs=1e-4)


def test_load_text_metadata_update_backfills_missing_mask_without_touching_regions():
    """When an authored JSON lacks mask_raw, load_text backfills mask_raw while keeping regions verbatim."""
    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "nomask.png")
        out_dir = os.path.join(tmp, "out")
        os.makedirs(out_dir, exist_ok=True)
        Image.new("RGB", (320, 180), (240, 240, 240)).save(img_path)

        authored_region = {
            "lines": [[[40.0, 50.0], [220.0, 50.0], [220.0, 110.0], [40.0, 110.0]]],
            "center": [130.0, 80.0],
            "texts": ["src"],
            "text": "src",
            "translation": "测试文本",
            "angle": 0,
            "font_size": 28,
            "direction": "horizontal",
            "alignment": "center",
            "target_lang": "CHS",
            "font_family": "SimHei",
            "has_custom_white_frame": True,
            "white_frame_rect_local": [-100.0, -25.0, 60.0, 25.0],
        }
        json_path = get_json_path(img_path, create_dir=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(
                {os.path.abspath(img_path): {"regions": [copy.deepcopy(authored_region)]}},
                f,
                ensure_ascii=False,
                indent=4,
            )

        cfg = Config(
            translator=TranslatorConfig(translator="none", target_lang="CHS"),
            inpainter=InpainterConfig(inpainter="none"),
            render=RenderConfig(font_family="SimHei"),
        )
        translator = MangaTranslator(params={"load_text": True, "save_text": True, "translator": "none"})
        with Image.open(img_path) as im:
            im.name = img_path
            asyncio.run(
                translator.translate(
                    im,
                    cfg,
                    image_name=img_path,
                    save_info={
                        "output_folder": out_dir,
                        "format": "png",
                        "overwrite": True,
                        "save_to_source_dir": False,
                    },
                )
            )

        with open(json_path, "r", encoding="utf-8") as f:
            after_entry = next(iter(json.load(f).values()))
        assert after_entry["regions"] == [authored_region]
        assert isinstance(after_entry.get("mask_raw"), str) and len(after_entry["mask_raw"]) > 0
        assert after_entry.get("mask_is_refined") is True
        assert after_entry.get("last_export_dir") == out_dir

