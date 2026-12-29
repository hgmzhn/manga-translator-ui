import _bootstrap  # noqa: F401, I001

import asyncio
import json
import os
import queue
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from manga_translator.config import (
    Colorizer,
    ColorizerConfig,
    Config,
    Translator,
    TranslatorConfig,
)
from manga_translator.manga_translator import MangaTranslator
from manga_translator.mode import local as local_mode
from manga_translator.mode import subprocess_manager
from manga_translator.utils import Context, TextBlock
from manga_translator.utils.batch_skip import (
    normalize_path,
    resolve_context_group,
    split_items_by_context_group,
)
from manga_translator.utils.path_manager import get_json_path


def _translator(**params) -> MangaTranslator:
    return MangaTranslator(
        params={
            "translator": "none",
            "use_gpu": False,
            "filter_text_enabled": False,
            **params,
        }
    )


def _config(
    translator_type: Translator = Translator.openai,
    *,
    colorizer: Colorizer = Colorizer.none,
    ai_colorizer_history_pages: int = 0,
) -> Config:
    return Config(
        translator=TranslatorConfig(translator=translator_type),
        colorizer=ColorizerConfig(
            colorizer=colorizer,
            ai_colorizer_history_pages=ai_colorizer_history_pages,
        ),
    )


def _make_png(path: Path, color: tuple[int, int, int] = (255, 255, 255)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16), color)
    try:
        img.save(path)
    finally:
        img.close()
    return path


def _make_region(text: str, translation: str = "") -> TextBlock:
    region = TextBlock(
        lines=[[[0, 0], [10, 0], [10, 10], [0, 10]]],
        texts=[text],
        translation=translation,
    )
    region.text = text
    region.text_raw = text
    return region


def _write_history(image_path: Path, text: str, translation: str) -> None:
    json_path = Path(get_json_path(str(image_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(image_path): {
                    "regions": [
                        {
                            "text": text,
                            "translation": translation,
                            "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]],
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. Context group resolution & contiguous splitting
# ---------------------------------------------------------------------------


def test_split_items_by_context_group_covers_folders_chapters_archives_loose_bare_memory_and_case(
    tmp_path,
):
    manga_a = tmp_path / "MangaA"
    ch01_p1 = manga_a / "ch01" / "01.png"
    ch02_p1 = manga_a / "ch02" / "01.png"
    manga_b = tmp_path / "MangaB"
    b_p1 = manga_b / "01.png"

    # Top-level MangaA/ + MangaB/: ch01 and ch02 stay in one MangaA group, MangaB separate.
    items = [(str(ch01_p1), _config()), (str(ch02_p1), _config()), (str(b_p1), _config())]
    top_save_info = {
        "context_groups": {
            str(ch01_p1): str(manga_a),
            str(ch02_p1): str(manga_a),
            str(b_p1): str(manga_b),
        }
    }
    assert split_items_by_context_group(items, top_save_info) == [
        (os.path.normcase(normalize_path(str(manga_a))), 0, 2),
        (os.path.normcase(normalize_path(str(manga_b))), 2, 3),
    ]

    # Separate chapter imports (or no explicit map) split ch01 and ch02 into distinct groups.
    assert [(s, e) for _g, s, e in split_items_by_context_group(items)] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]

    # Archives extracted into a shared dir are isolated via explicit archive paths;
    # loose files mapped to None fall back to immediate parent directory.
    arc_a = tmp_path / "BookA.cbz"
    arc_b = tmp_path / "BookB.cbz"
    ext_a = tmp_path / "extract" / "01.png"
    ext_b = tmp_path / "extract" / "02.png"
    loose1_a = tmp_path / "loose1" / "1.png"
    loose1_b = tmp_path / "loose1" / "2.png"
    loose2 = tmp_path / "loose2" / "1.png"
    mixed_items = [(str(p), _config()) for p in (ext_a, ext_b, loose1_a, loose1_b, loose2)]
    mixed_save_info = {
        "file_to_folder_map": {
            str(ext_a): str(arc_a),
            str(ext_b): str(arc_b),
            str(loose1_a): None,
            str(loose1_b): None,
            str(loose2): None,
        }
    }
    assert split_items_by_context_group(mixed_items, mixed_save_info) == [
        (os.path.normcase(normalize_path(str(arc_a))), 0, 1),
        (os.path.normcase(normalize_path(str(arc_b))), 1, 2),
        (os.path.normcase(normalize_path(str(tmp_path / "loose1"))), 2, 4),
        (os.path.normcase(normalize_path(str(tmp_path / "loose2"))), 4, 5),
    ]

    # Non-contiguous same group produces separate runs (A, B, A -> 3 runs).
    interleaved = [(str(ch01_p1), _config()), (str(b_p1), _config()), (str(ch02_p1), _config())]
    assert [(s, e) for _g, s, e in split_items_by_context_group(interleaved, top_save_info)] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]

    # Bare filenames and unnamed in-memory PIL images map to "__default__" (NOT os.getcwd());
    # explicit relative paths like "./page1.png" and "a/../page1.png" map to cwd!
    mem1 = Image.new("RGB", (4, 4))
    mem2 = Image.new("RGB", (4, 4))
    try:
        assert resolve_context_group("page1.png") == "__default__"
        assert resolve_context_group("page1.png") != os.path.normcase(os.getcwd())
        assert resolve_context_group("./page1.png") == os.path.normcase(os.getcwd())
        assert resolve_context_group("a/../page1.png") == os.path.normcase(os.getcwd())
        assert resolve_context_group("./page1.png") == resolve_context_group(
            os.path.abspath("page2.png")
        )
        assert resolve_context_group((mem1, _config())) == "__default__"
        assert resolve_context_group(Context()) == "__default__"
        assert split_items_by_context_group([("p1.png", _config()), ("p2.png", _config())]) == [
            ("__default__", 0, 2)
        ]
        assert split_items_by_context_group([(mem1, _config()), (mem2, _config())]) == [
            ("__default__", 0, 2)
        ]
    finally:
        mem1.close()
        mem2.close()

    # PathLike inputs/values, blank/whitespace explicit values, and abstract non-path group IDs.
    assert resolve_context_group(ch01_p1, {ch01_p1: manga_a}) == os.path.normcase(
        normalize_path(str(manga_a))
    )
    assert resolve_context_group(str(loose1_a), {str(loose1_a): "   "}) == os.path.normcase(
        normalize_path(str(tmp_path / "loose1"))
    )
    assert resolve_context_group(str(loose1_a), {str(loose1_a): ""}) == os.path.normcase(
        normalize_path(str(tmp_path / "loose1"))
    )
    # Abstract non-path IDs must not collide with <cwd>/book_1 or trailing-dot variants.
    abstract_g = resolve_context_group(str(ext_a), {str(ext_a): "book_1"})
    assert abstract_g == "group:book_1"
    assert abstract_g != resolve_context_group(str(ext_b), {str(ext_b): "book_1."})
    assert abstract_g != resolve_context_group(os.path.join(os.getcwd(), "book_1", "01.png"))
    assert resolve_context_group(str(ext_a), {str(ext_a): "__default__"}) == "__default__"

    # Windows case & separator normalization (both via split and direct un-normalized dict call).
    if os.name == "nt":
        upper_p = str(ext_a).upper().replace("\\", "/")
        lower_map = {str(ext_a).lower(): str(arc_a).lower()}
        groups = split_items_by_context_group(
            [(upper_p, _config()), (str(ext_a), _config())],
            {"context_groups": lower_map},
        )
        assert groups == [(os.path.normcase(normalize_path(str(arc_a))), 0, 2)]
        assert resolve_context_group(
            str(ch01_p1).lower().replace("\\", "/"),
            {str(ch01_p1).upper(): str(manga_a).upper()},
        ) == os.path.normcase(normalize_path(str(manga_a)))


# ---------------------------------------------------------------------------
# 2. Standard batch, HQ batch, overwrite=False resume, ConcurrentPipeline, progress & colorizer
# ---------------------------------------------------------------------------


def test_standard_batch_isolates_groups_history_and_accumulates_global_progress(
    tmp_path, monkeypatch
):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    a1 = _make_png(book_a / "01.png")  # skipped (overwrite=False)
    a2 = _make_png(book_a / "02.png")  # fails (ignore_errors=True)
    a3 = _make_png(book_a / "03.png")  # succeeds
    b1 = _make_png(book_b / "01.png")  # skipped (overwrite=False)
    b2 = _make_png(book_b / "02.png")  # succeeds
    b3 = _make_png(book_b / "03.png")  # succeeds

    _write_history(a1, "A1-orig", "A1-skipped")
    _write_history(b1, "B1-orig", "B1-skipped")

    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": False,
        "input_folders": {str(book_a), str(book_b)},
        "context_groups": {
            str(a1): str(book_a),
            str(a2): str(book_a),
            str(a3): str(book_a),
            str(b1): str(book_b),
            str(b2): str(book_b),
            str(b3): str(book_b),
        },
    }

    translator = _translator(batch_size=1, context_size=3, ignore_errors=True)
    for skipped_src in (a1, b1):
        Path(translator._calculate_output_path(str(skipped_src), save_info)).write_bytes(b"done")

    observed = []
    progress_events = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress_events.append(state)

    translator.add_progress_hook(progress_hook)

    async def fake_until_translation(image, config):
        if image.name == str(a2):
            raise RuntimeError("preprocess failed on a2")
        return Context(
            input=image,
            image_name=image.name,
            config=config,
            img_rgb=np.asarray(image),
            img_alpha=None,
            text_regions=[_make_region(f"SRC:{os.path.relpath(image.name, tmp_path)}")],
        )

    async def fake_translate_texts(texts, config, merged_ctx, batch_contexts=None, **_kwargs):
        history = [e["translation"] for page in translator.all_page_translations for e in page]
        observed.append(([os.path.relpath(c.image_name, tmp_path) for c in (batch_contexts or [])], history))
        return [f"TR:{t}" for t in texts]

    async def fake_post_process(ctx, _config):
        return ctx.text_regions

    async def fake_complete(ctx, _config):
        ctx.result = ctx.input.copy()
        return ctx

    monkeypatch.setattr(translator, "_translate_until_translation", fake_until_translation)
    monkeypatch.setattr(translator, "_batch_translate_texts", fake_translate_texts)
    monkeypatch.setattr(translator, "_apply_post_translation_processing", fake_post_process)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", fake_complete)

    items = [(str(p), _config()) for p in (a1, a2, a3, b1, b2, b3)]
    results = asyncio.run(translator.translate_batch(items, batch_size=1, save_info=save_info))

    assert [r.image_name for r in results] == [str(p) for p in (a1, a2, a3, b1, b2, b3)]
    # BookA resume context works for A3; BookB starts cleanly with ONLY B1-skipped (zero A1/A3 leak);
    # B3 inherits B1-skipped + B2.
    assert observed == [
        ([os.path.join("BookA", "03.png")], ["A1-skipped"]),
        ([os.path.join("BookB", "02.png")], ["B1-skipped"]),
        (
            [os.path.join("BookB", "03.png")],
            ["B1-skipped", f"TR:SRC:{os.path.join('BookB', '02.png')}"],
        ),
    ]
    # Progress events continuously count completed/total/failed/skipped across groups,
    # including inter-group transition frames!
    assert progress_events == [
        "batch:1:1:6:0:1",
        "batch:2:2:6:1:1",
        "batch:3:3:6:1:1",
        "batch:4:4:6:1:2",
        "batch:5:5:6:1:2",
        "batch:6:6:6:1:2",
    ]
    assert translator._batch_progress_offsets == (0, 0)


def test_all_skipped_group_before_pending_group_and_nested_offsets(tmp_path, monkeypatch):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    a1 = _make_png(book_a / "01.png")
    a2 = _make_png(book_a / "02.png")
    b1 = _make_png(book_b / "01.png")
    _write_history(a1, "A1", "A1-skipped")
    _write_history(a2, "A2", "A2-skipped")

    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": False,
        "input_folders": {str(book_a), str(book_b)},
        "context_groups": {str(a1): str(book_a), str(a2): str(book_a), str(b1): str(book_b)},
    }
    translator = _translator(batch_size=2, context_size=3)
    for skipped_src in (a1, a2):
        Path(translator._calculate_output_path(str(skipped_src), save_info)).write_bytes(b"done")

    progress_events = []
    seen_history = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress_events.append(state)

    translator.add_progress_hook(progress_hook)

    async def fake_until_translation(image, config):
        return Context(
            input=image,
            image_name=image.name,
            config=config,
            img_rgb=np.asarray(image),
            img_alpha=None,
            text_regions=[_make_region("B1")],
        )

    async def fake_translate_texts(texts, config, merged_ctx, batch_contexts=None, **_kwargs):
        seen_history.append([e["translation"] for page in translator.all_page_translations for e in page])
        return [f"TR:{t}" for t in texts]

    async def fake_post_process(ctx, _config):
        return ctx.text_regions

    async def fake_complete(ctx, _config):
        ctx.result = ctx.input.copy()
        return ctx

    monkeypatch.setattr(translator, "_translate_until_translation", fake_until_translation)
    monkeypatch.setattr(translator, "_batch_translate_texts", fake_translate_texts)
    monkeypatch.setattr(translator, "_apply_post_translation_processing", fake_post_process)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", fake_complete)

    # Start with nested/existing progress offsets & global_offset/global_total.
    translator._batch_progress_offsets = (2, 1)
    results = asyncio.run(
        translator.translate_batch(
            [(str(p), _config()) for p in (a1, a2, b1)],
            save_info=save_info,
            global_offset=10,
            global_total=20,
        )
    )

    assert len(results) == 3
    assert results[0].skipped and results[1].skipped and not results[2].skipped
    # BookA's skipped resume pages MUST NOT leak into BookB.
    assert seen_history == [[]]
    # BookA (all skipped): completed=12/20, failed=0+2, skipped=2+1 -> 12:12:20:2:3
    # BookB (1 pending): completed=13/20, failed=0+2, skipped=0+3 -> 13:13:20:2:3
    assert progress_events == ["batch:12:12:20:2:3", "batch:13:13:20:2:3"]
    # Previous offsets restored by finally.
    assert translator._batch_progress_offsets == (2, 1)


def test_inter_group_cancellation_and_exception_restore_offsets(tmp_path, monkeypatch):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    a1 = _make_png(book_a / "01.png")
    b1 = _make_png(book_b / "01.png")  # already skipped on disk
    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": False,
        "input_folders": {str(book_a), str(book_b)},
    }

    translator = _translator(batch_size=1, context_size=2)
    Path(translator._calculate_output_path(str(a1), save_info)).write_bytes(b"done")
    Path(translator._calculate_output_path(str(b1), save_info)).write_bytes(b"done")

    cancelled = {"value": False}
    notified = []
    progress_events = []

    translator.set_cancel_check_callback(lambda: cancelled["value"])
    translator.add_file_completed_hook(lambda ctx: (notified.append(ctx.image_name), cancelled.__setitem__("value", True)))

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress_events.append(state)

    translator.add_progress_hook(progress_hook)
    translator._batch_progress_offsets = (1, 1)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(translator.translate_batch([(str(a1), _config()), (str(b1), _config())], save_info=save_info))

    # Group 2 (even though all-skipped) must NEVER run after cancellation!
    assert notified == [str(a1)]
    assert progress_events == ["batch:1:1:2:1:2"]
    assert translator._batch_progress_offsets == (1, 1)

    # Mid-group exception also restores _batch_progress_offsets via finally.
    cancelled["value"] = False
    translator2 = _translator(batch_size=1, ignore_errors=False)
    translator2._batch_progress_offsets = (3, 4)

    async def ok_until(image, config):
        return Context(input=image, image_name=image.name, config=config, text_regions=[_make_region("X")])

    async def boom(*_args, **_kwargs):
        raise RuntimeError("mid-group boom")

    monkeypatch.setattr(translator2, "_translate_until_translation", ok_until)
    monkeypatch.setattr(translator2, "_batch_translate_contexts", boom)
    with pytest.raises(RuntimeError, match="mid-group boom"):
        asyncio.run(translator2.translate_batch([(str(a1), _config()), (str(b1), _config())]))
    assert translator2._batch_progress_offsets == (3, 4)


def test_replace_translation_multi_group_progress_and_success_false_failures(
    tmp_path, monkeypatch
):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    a1 = _make_png(book_a / "01.png")
    b1 = _make_png(book_b / "01.png")

    translator = _translator(replace_translation=True)
    progress_events = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress_events.append(state)

    translator.add_progress_hook(progress_hook)

    async def fake_replace(images_with_configs, save_info=None, global_offset=0, global_total=None):
        total = global_total if global_total is not None else len(images_with_configs)
        idx = global_offset + 1
        # Simulate replace_translation failure: success=False (no translation_error) + 5-part batch event.
        await translator._report_progress(f"batch:{idx}:{idx}:{total}:1")
        return [Context(image_name=images_with_configs[0][0], success=False)]

    monkeypatch.setattr(translator, "_translate_batch_replace_translation", fake_replace)

    results = asyncio.run(translator.translate_batch([(str(a1), _config()), (str(b1), _config())]))

    assert len(results) == 2
    assert progress_events == ["batch:1:1:2:1", "batch:2:2:2:2"]

    # Also verify 4-part and 5-part progress adjustment when skipped_offset > 0.
    progress_events.clear()
    translator._batch_progress_offsets = (1, 2)
    asyncio.run(translator._report_progress("batch:3:3:5"))
    asyncio.run(translator._report_progress("batch:4:4:5:1"))
    assert progress_events == ["batch:3:3:5:1:2", "batch:4:4:5:2:2"]
    translator._batch_progress_offsets = (0, 0)


def test_hq_rolling_batch_isolates_groups_and_history(tmp_path, monkeypatch):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    pages = [
        _make_png(book_a / "01.png"),
        _make_png(book_a / "02.png"),
        _make_png(book_a / "03.png"),
        _make_png(book_b / "01.png"),
        _make_png(book_b / "02.png"),
    ]
    translator = _translator(batch_size=2, context_size=3)
    observed = []

    async def fake_until_translation(image, config):
        return Context(
            input=image,
            image_name=image.name,
            config=config,
            img_rgb=np.asarray(image),
            img_alpha=None,
            text_regions=[_make_region(f"{Path(image.name).parent.name}-{Path(image.name).stem}")],
        )

    async def fake_translate_texts(texts, config, enhanced_ctx, **_kwargs):
        names = [
            os.path.relpath(item["image"].name, tmp_path)
            for item in enhanced_ctx.high_quality_batch_data
        ]
        history = [e["translation"] for page in translator.all_page_translations for e in page]
        observed.append((names, history))
        return [f"HQ:{t}" for t in texts]

    async def fake_post_process(ctx, _config):
        return ctx.text_regions

    async def fake_complete(ctx, _config):
        ctx.result = ctx.input.copy()
        return ctx

    monkeypatch.setattr(translator, "_translate_until_translation", fake_until_translation)
    monkeypatch.setattr(translator, "_batch_translate_texts", fake_translate_texts)
    monkeypatch.setattr(translator, "_apply_post_translation_processing", fake_post_process)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", fake_complete)

    hq_cfg = _config(Translator.openai_hq)
    results = asyncio.run(translator.translate_batch([(str(p), hq_cfg) for p in pages], batch_size=2))

    assert len(results) == 5
    assert observed == [
        ([os.path.join("BookA", "01.png"), os.path.join("BookA", "02.png")], []),
        ([os.path.join("BookA", "03.png")], ["HQ:BookA-01", "HQ:BookA-02"]),
        ([os.path.join("BookB", "01.png"), os.path.join("BookB", "02.png")], []),
    ]


def test_concurrent_pipeline_isolates_groups_and_preserves_within_group_history(
    tmp_path, monkeypatch
):
    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    a0 = _make_png(book_a / "00.png")  # skipped (overwrite=False)
    a1 = _make_png(book_a / "01.png")  # succeeds
    a2 = _make_png(book_a / "02.png")  # fails (ignore_errors=True)
    a3 = _make_png(book_a / "03.png")  # succeeds
    a4 = _make_png(book_a / "04.png")  # succeeds (2nd batch within BookA -> inherits history!)
    b1 = _make_png(book_b / "01.png")  # succeeds
    b2 = _make_png(book_b / "02.png")  # succeeds
    pages = [a0, a1, a2, a3, a4, b1, b2]

    save_info = {
        "output_folder": str(out_dir),
        "format": None,
        "overwrite": False,
        "input_folders": {str(book_a), str(book_b)},
    }
    translator = _translator(batch_concurrent=True, batch_size=2, context_size=3, ignore_errors=True)
    Path(translator._calculate_output_path(str(a0), save_info)).write_bytes(b"done")
    observed = []
    progress_events = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress_events.append(state)

    translator.add_progress_hook(progress_hook)

    async def fake_detection(_config, ctx):
        if ctx.image_name == str(a2):
            raise RuntimeError("detect failed on a2")
        label = f"{Path(ctx.image_name).parent.name}-{Path(ctx.image_name).stem}"
        return [label], np.zeros((16, 16), dtype=np.uint8), np.zeros((16, 16), dtype=np.uint8)

    async def fake_passthrough(_config, ctx):
        return ctx.textlines

    async def fake_merge(_config, ctx):
        return [_make_region(t) for t in (ctx.textlines or [])]

    async def fake_img_copy(_config, ctx):
        return ctx.img_rgb.copy()

    async def fake_translate_texts(texts, config, merged_ctx, batch_contexts=None, **_kwargs):
        history = [e["translation"] for page in translator.all_page_translations for e in page]
        observed.append(([os.path.relpath(c.image_name, tmp_path) for c in (batch_contexts or [])], history))
        return [f"TR:{t}" for t in texts]

    async def fake_post_process(ctx, _config):
        return ctx.text_regions

    monkeypatch.setattr(translator, "_run_detection", fake_detection)
    monkeypatch.setattr(translator, "_run_ocr", fake_passthrough)
    monkeypatch.setattr(translator, "_run_text_color", fake_passthrough)
    monkeypatch.setattr(translator, "_run_textline_merge", fake_merge)
    monkeypatch.setattr(translator, "_run_inpainting", fake_img_copy)
    monkeypatch.setattr(translator, "_run_text_rendering", fake_img_copy)
    monkeypatch.setattr(translator, "_batch_translate_texts", fake_translate_texts)
    monkeypatch.setattr(translator, "_apply_post_translation_processing", fake_post_process)

    results = asyncio.run(
        translator.translate_batch([(str(p), _config()) for p in pages], batch_size=2, save_info=save_info)
    )

    assert [r.image_name for r in results] == [str(p) for p in pages]
    assert results[0].skipped is True
    assert getattr(results[2], "translation_error", None)
    assert observed == [
        ([os.path.join("BookA", "01.png"), os.path.join("BookA", "03.png")], []),
        ([os.path.join("BookA", "04.png")], ["TR:BookA-01", "TR:BookA-03"]),
        ([os.path.join("BookB", "01.png"), os.path.join("BookB", "02.png")], []),
    ]
    assert progress_events[0] == "batch:1:1:7:0:1"
    # Final concurrent event from Group B carries Group A's failed=1 and skipped=1 offsets!
    assert progress_events[-1] == "batch:1:7:7:1:1"
    assert translator._batch_progress_offsets == (0, 0)


def test_ai_colorizer_history_resets_across_groups_and_across_tasks(tmp_path, monkeypatch):
    import manga_translator.manga_translator as mt_mod

    book_a = tmp_path / "BookA"
    book_b = tmp_path / "BookB"
    a1 = _make_png(book_a / "01.png")
    a2 = _make_png(book_a / "02.png")
    b1 = _make_png(book_b / "01.png")
    b2 = _make_png(book_b / "02.png")
    b3 = _make_png(book_b / "03.png")

    seen_counts = []

    async def fake_dispatch_colorization(
        colorizer, *, image, colorizer_history_images=None, **kwargs
    ):
        seen_counts.append((os.path.relpath(image.name, tmp_path), len(colorizer_history_images or [])))
        return image.copy()

    monkeypatch.setattr(mt_mod, "dispatch_colorization", fake_dispatch_colorization)

    translator = _translator(colorize_only=True)
    cfg = _config(
        Translator.none,
        colorizer=Colorizer.openai_colorizer,
        ai_colorizer_history_pages=2,
    )

    asyncio.run(translator.translate_batch([(str(p), cfg) for p in (a1, a2, b1, b2)]))
    asyncio.run(translator.translate_batch([(str(b3), cfg)]))

    assert seen_counts == [
        (os.path.join("BookA", "01.png"), 0),
        (os.path.join("BookA", "02.png"), 1),
        (os.path.join("BookB", "01.png"), 0),
        (os.path.join("BookB", "02.png"), 1),
        (os.path.join("BookB", "03.png"), 0),
    ]


# ---------------------------------------------------------------------------
# 3. Desktop TranslationWorker & CLI local / subprocess_manager propagation
# ---------------------------------------------------------------------------


def test_desktop_translation_worker_passes_context_groups_in_save_info(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import manga_translator.manga_translator as mt_mod
    from desktop_qt_ui.app_logic import TranslationWorker

    _ = QApplication.instance() or QApplication([])

    manga_a = tmp_path / "MangaA"
    p_a1 = _make_png(manga_a / "ch01" / "01.png")
    archive_b = tmp_path / "BookB.cbz"
    p_b1 = _make_png(tmp_path / "out" / "BookB" / "original_images" / "01.png")
    p_loose = _make_png(tmp_path / "loose" / "01.png")
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)

    file_to_folder_map = {
        str(p_a1): str(manga_a),
        str(p_b1): str(archive_b),
        str(p_loose): None,
    }
    captured = {}

    class _FakeTranslator:
        def __init__(self, params=None):
            pass

        def add_progress_hook(self, _hook):
            pass

        def add_file_completed_hook(self, _hook):
            pass

        def set_cancel_check_callback(self, _cb):
            pass

        async def translate_batch(self, items, save_info=None, **_kwargs):
            captured["save_info"] = dict(save_info or {})
            return [Context(image_name=item[0], success=True) for item in items]

    monkeypatch.setattr(mt_mod, "MangaTranslator", _FakeTranslator)

    worker = TranslationWorker(
        files=[str(p_a1), str(p_b1), str(p_loose)],
        config_dict={
            "cli": {"batch_size": 3, "overwrite": True, "verbose": False},
            "translator": {"translator": "none", "target_lang": "CHS"},
            "render": {},
            "upscale": {},
            "detector": {},
            "colorizer": {},
            "inpainter": {},
            "ocr": {},
        },
        output_folder=str(out_dir),
        root_dir=str(tmp_path),
        file_to_folder_map=file_to_folder_map,
    )
    asyncio.run(worker._do_processing())

    assert captured["save_info"]["context_groups"] == file_to_folder_map


def test_cli_local_and_subprocess_manager_propagate_context_groups_and_input_folders(
    tmp_path, monkeypatch
):
    import manga_translator as mt_pkg

    manga_a = tmp_path / "MangaA"
    manga_b = tmp_path / "MangaB"
    a_ch1 = _make_png(manga_a / "ch01" / "01.png")
    a_ch2 = _make_png(manga_a / "ch02" / "01.png")
    b1 = _make_png(manga_b / "01.png")
    loose = _make_png(tmp_path / "single" / "page.png")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    expected_folders = {os.path.normpath(str(manga_a)), os.path.normpath(str(manga_b))}
    expected_groups = {
        str(a_ch1): os.path.normpath(str(manga_a)),
        str(a_ch2): os.path.normpath(str(manga_a)),
        str(b1): os.path.normpath(str(manga_b)),
    }

    # 1. Direct CLI mode (`local.translate_files`)
    direct_captured = {}

    class _FakeDirectTranslator:
        def __init__(self, params=None):
            pass

        async def translate_batch(self, items, save_info=None, **_kwargs):
            direct_captured["save_info"] = dict(save_info or {})
            return [Context(image_name=item[0], success=True) for item in items]

    monkeypatch.setattr(mt_pkg, "MangaTranslator", _FakeDirectTranslator)

    cfg_dict = {
        "cli": {"batch_size": 3, "overwrite": True, "verbose": False, "use_gpu": False},
        "translator": {"translator": "none", "target_lang": "CHS"},
        "render": {},
        "upscale": {},
        "detector": {},
        "colorizer": {},
        "inpainter": {},
        "ocr": {},
        "app": {},
    }
    fake_cfg_service = SimpleNamespace(
        get_config=lambda: SimpleNamespace(model_dump=lambda: dict(cfg_dict))
    )
    asyncio.run(
        local_mode.translate_files(
            [str(manga_b), str(manga_a), str(manga_a / "ch01"), str(loose)],
            str(out_dir),
            fake_cfg_service,
            verbose=False,
            overwrite=True,
            args=SimpleNamespace(),
        )
    )
    assert direct_captured["save_info"]["input_folders"] == expected_folders | {
        os.path.normpath(str(manga_a / "ch01"))
    }
    # Nested subfolder passed after parent folder must NOT overwrite outer folder group.
    assert direct_captured["save_info"]["context_groups"] == expected_groups
    assert str(loose) not in direct_captured["save_info"]["context_groups"]

    # 2. Subprocess manager slicing & worker save_info injection
    launched = []

    class _FakeQueue:
        def __init__(self):
            self._q = queue.Queue()

        def put(self, item):
            self._q.put(item)

        def get(self, timeout=None):
            return self._q.get(timeout=timeout)

    class _FakeProcess:
        def __init__(self, target, args):
            self.args = args

        def start(self):
            batch_files = self.args[0]
            launched.append((list(batch_files), set(self.args[8]), dict(self.args[9])))
            self.args[7].put(
                {"status": "success", "completed": list(batch_files), "skipped": [], "failed": []}
            )

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return False

    monkeypatch.setattr(subprocess_manager.multiprocessing, "Queue", _FakeQueue)
    monkeypatch.setattr(subprocess_manager.multiprocessing, "Process", _FakeProcess)

    # Pass mixed-case/slash keys in context_groups to confirm normalized matching on slice.
    mixed_key_groups = (
        {k.upper().replace("\\", "/"): v for k, v in expected_groups.items()}
        if os.name == "nt"
        else expected_groups
    )
    counts = asyncio.run(
        subprocess_manager.translate_with_subprocess(
            all_files=[str(a_ch1), str(a_ch2), str(b1), str(loose)],
            output_dir=str(out_dir),
            config_dict={"cli": {}},
            verbose=False,
            overwrite=True,
            batch_per_restart=2,
            input_folders=expected_folders,
            context_groups=mixed_key_groups,
        )
    )
    assert counts == (4, 0, 0)
    assert launched == [
        (
            [str(a_ch1), str(a_ch2)],
            expected_folders,
            {
                str(a_ch1): os.path.normpath(str(manga_a)),
                str(a_ch2): os.path.normpath(str(manga_a)),
            },
        ),
        (
            [str(b1), str(loose)],
            expected_folders,
            {str(b1): os.path.normpath(str(manga_b))},
        ),
    ]

    # 3. worker_translate_batch injects non-empty input_folders and context_groups into save_info
    worker_captured = {}

    class _FakeWorkerTranslator:
        def __init__(self, params=None):
            pass

        async def translate_batch(self, items, save_info=None, **_kwargs):
            worker_captured["save_info"] = dict(save_info or {})
            return [Context(image_name=item[0], success=True) for item in items]

    monkeypatch.setattr(mt_pkg, "MangaTranslator", _FakeWorkerTranslator)

    rq = _FakeQueue()
    subprocess_manager.worker_translate_batch(
        file_paths=[str(b1), str(loose)],
        output_dir=str(out_dir),
        verbose=False,
        overwrite=True,
        config_dict=dict(cfg_dict),
        memory_limit_mb=0,
        memory_limit_percent=80,
        result_queue=rq,
        input_folders=expected_folders,
        context_groups={str(b1): os.path.normpath(str(manga_b))},
    )
    assert rq.get(timeout=5)["status"] == "success"
    assert worker_captured["save_info"]["input_folders"] == expected_folders
    assert worker_captured["save_info"]["context_groups"] == {
        str(b1): os.path.normpath(str(manga_b))
    }


def main() -> int:
    return pytest.main([__file__])


if __name__ == "__main__":
    raise SystemExit(main())
