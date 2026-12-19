import _bootstrap  # noqa: F401, I001

import asyncio
import json
from pathlib import Path
from PIL import Image
import pytest

from manga_translator.config import Config, Translator, TranslatorConfig
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils import Context
from manga_translator.utils.batch_skip import (
    input_path,
    plan_batch_inputs,
    slice_batch_indices,
)
from manga_translator.utils.concurrent_pipeline import ConcurrentPipeline
from manga_translator.utils.path_manager import (
    get_json_path,
    get_original_txt_path,
    get_translated_txt_path,
)


def _translator(**params) -> MangaTranslator:
    return MangaTranslator(
        params={
            "translator": "none",
            "use_gpu": False,
            "filter_text_enabled": False,
            **params,
        }
    )


def _config() -> Config:
    return Config(translator=TranslatorConfig(translator=Translator.openai))


def _save_info(output_dir: Path) -> dict:
    return {
        "output_folder": str(output_dir),
        "format": None,
        "overwrite": False,
        "input_folders": set(),
    }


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
                            "lines": [[[0, 0], [1, 0], [1, 1], [0, 1]]],
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_backend_plan_owns_existing_output_skip_and_resume_order(tmp_path):
    source_paths = [tmp_path / f"page-{index}.png" for index in range(1, 4)]
    for path in source_paths:
        path.write_bytes(b"source")

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / source_paths[1].name).write_bytes(b"existing output")
    _write_history(source_paths[1], "前文", "Previous line")

    translator = _translator(context_size=2)
    items = [(str(path), _config()) for path in source_paths]
    plan = plan_batch_inputs(translator, items, _save_info(output_dir))

    assert [input_path(item) for item in plan.pending_items] == [
        str(source_paths[0]),
        str(source_paths[2]),
    ]
    assert len(plan.skipped_contexts) == 1
    skipped = plan.skipped_contexts[0]
    assert skipped.image_name == str(source_paths[1])
    assert skipped.skip_reason == "existing_output"
    assert skipped.skip_message == f"Output file already exists: {source_paths[1].name}"
    assert skipped.output_path == str(output_dir / source_paths[1].name)
    assert plan.resume_pages[0][0] == 1
    assert plan.resume_pages[0][2][0]["translation"] == "Previous line"

    slices = slice_batch_indices(
        plan.pending_items,
        3,
        plan.resume_pages,
        plan.resume_order,
    )
    translator._prepare_resume_context(plan)
    translator._resume_context_cursor = 1
    translator._prepare_resume_context(plan)
    merged = plan.merge_results(
        [
            Context(image_name=str(source_paths[2])),
            Context(image_name=str(source_paths[0])),
        ]
    )
    assert [ctx.image_name for ctx in merged] == [str(path) for path in source_paths]
    assert translator._resume_context_cursor == 0
    assert slices == [(0, 1), (1, 2)]


def test_translate_batch_returns_backend_skip_without_materializing_image(
    tmp_path, monkeypatch
):
    image_path = tmp_path / "page.png"
    image_path.write_bytes(b"source")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    output_path = output_dir / image_path.name
    output_path.write_bytes(b"existing output")

    translator = _translator(context_size=0)
    monkeypatch.setattr(
        translator,
        "_materialize_batch_inputs",
        lambda _items: (_ for _ in ()).throw(
            AssertionError(
                "an existing output must be skipped before image materialization"
            )
        ),
    )
    progress = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            progress.append(state)

    translator.add_progress_hook(progress_hook)
    contexts = asyncio.run(
        translator.translate_batch(
            [(str(image_path), _config())],
            save_info=_save_info(output_dir),
        )
    )

    assert len(contexts) == 1
    assert contexts[0].success is True
    assert contexts[0].skipped is True
    assert contexts[0].skip_reason == "existing_output"
    assert contexts[0].output_path == str(output_path)
    assert progress[-1] == "batch:1:1:1:0:1"


def test_save_race_is_reported_as_skip_without_overwriting(tmp_path):
    image_path = tmp_path / "page.png"
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    output_path = output_dir / image_path.name
    output_path.write_bytes(b"winner")

    translator = _translator(context_size=0)
    ctx = Context(
        image_name=str(image_path),
        input=Image.new("RGB", (2, 2), "white"),
        result=Image.new("RGB", (2, 2), "black"),
    )
    try:
        success = translator._save_and_cleanup_context(
            ctx,
            _save_info(output_dir),
            _config(),
        )
    finally:
        ctx.input.close()

    assert success is True
    assert ctx.success is True
    assert ctx.skipped is True
    assert ctx.skip_reason == "existing_output_race"
    assert output_path.read_bytes() == b"winner"


@pytest.mark.parametrize(
    ("translator_params", "artifact_kind", "expected_reason"),
    [
        ({"template": True, "save_text": True}, "original", "existing_original_text"),
        ({"generate_and_export": True}, "translated", "existing_translated_text"),
        ({"load_text": True}, "image", "existing_output"),
        ({"colorize_only": True}, "image", "existing_output"),
        ({"upscale_only": True}, "image", "existing_output"),
        ({"inpaint_only": True}, "image", "existing_output"),
        ({"replace_translation": True}, "image", "existing_output"),
    ],
)
def test_backend_applies_workflow_specific_skip_conditions(
    tmp_path,
    translator_params,
    artifact_kind,
    expected_reason,
):
    image_path = tmp_path / "page.png"
    image_path.write_bytes(b"source")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    if artifact_kind == "original":
        artifact_path = Path(get_original_txt_path(str(image_path), create_dir=True))
    elif artifact_kind == "translated":
        artifact_path = Path(get_translated_txt_path(str(image_path), create_dir=True))
    else:
        artifact_path = output_dir / image_path.name
    artifact_path.write_bytes(b"existing")

    plan = plan_batch_inputs(
        _translator(**translator_params),
        [(str(image_path), _config())],
        _save_info(output_dir),
    )

    assert plan.pending_items == []
    assert plan.skipped_contexts[0].skip_reason == expected_reason
    assert plan.skipped_contexts[0].context_eligible is False


def test_missing_json_only_input_is_not_resume_context(tmp_path):
    image_path = tmp_path / "page.png"
    image_path.write_bytes(b"source")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_history(image_path, "原文", "Translation")

    translator = _translator(translate_json_only=True, context_size=3)
    plan = plan_batch_inputs(
        translator,
        [(str(image_path), _config())],
        _save_info(output_dir),
    )

    assert plan.skipped_contexts[0].skip_reason == "missing_required_original_text"
    assert plan.skipped_contexts[0].context_eligible is False
    assert plan.resume_pages == []
    assert plan.resume_order == {}


def test_concurrent_translation_splits_at_resume_boundary(tmp_path, monkeypatch):
    source_paths = [tmp_path / f"page-{index}.png" for index in range(1, 4)]
    for path in source_paths:
        path.write_bytes(b"source")
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / source_paths[1].name).write_bytes(b"existing output")
    _write_history(source_paths[1], "跳过页", "Skipped page")

    translator = _translator(context_size=3)
    plan = plan_batch_inputs(
        translator,
        [(str(path), _config()) for path in source_paths],
        _save_info(output_dir),
    )
    translator._prepare_resume_context(plan)
    observed = []

    async def fake_translate(batch, _batch_size):
        observed.append(
            (
                [ctx.image_name for ctx, _config_value in batch],
                [
                    page[0]["translation"]
                    for page in translator.all_page_translations
                    if page
                ],
            )
        )
        for ctx, _config_value in batch:
            translator.all_page_translations.append(
                [{"text": ctx.image_name, "translation": ctx.image_name}]
            )
        return batch

    monkeypatch.setattr(translator, "_batch_translate_contexts", fake_translate)
    contexts = [
        (Context(image_name=str(source_paths[0]), text_regions=[]), _config()),
        (Context(image_name=str(source_paths[2]), text_regions=[]), _config()),
    ]
    pipeline = ConcurrentPipeline(translator, batch_size=2)
    try:
        asyncio.run(pipeline._process_translation_batch(contexts))
    finally:
        pipeline._detection_executor.shutdown(wait=False)
        pipeline._translation_executor.shutdown(wait=False)
        pipeline._inpaint_executor.shutdown(wait=False)
        pipeline._render_executor.shutdown(wait=False)

    assert [item[0] for item in observed] == [
        [str(source_paths[0])],
        [str(source_paths[2])],
    ]
    assert observed[0][1] == []
    assert observed[1][1] == [str(source_paths[0]), "Skipped page"]


def test_load_failures_each_emit_one_notification(tmp_path):
    translator = _translator(batch_size=4, ignore_errors=True)
    files = [str(tmp_path / name) for name in ("missing-a.png", "missing-b.png")]
    failures = []
    translator.add_file_failed_hook(lambda ctx: failures.append(ctx.image_name))
    contexts = asyncio.run(translator.translate_batch([(p, _config()) for p in files]))
    assert [ctx.image_name for ctx in contexts] == files
    assert failures == files


def test_gap_planning_is_per_occurrence_for_repeated_paths(tmp_path):
    pending, skipped = str(tmp_path / "a.png"), str(tmp_path / "b.png")
    output = tmp_path / "out"
    output.mkdir()
    (output / "b.png").write_bytes(b"done")
    items = [(p, _config()) for p in (pending, skipped, pending)]
    plan = plan_batch_inputs(_translator(), items, _save_info(output))
    assert slice_batch_indices(
        plan.pending_items, 4, plan.resume_pages, plan.resume_order,
        pending_orders=plan.pending_orders,
    ) == [(0, 1), (1, 2)]


def test_text_export_write_error_is_not_a_success_path(tmp_path, monkeypatch):
    from desktop_qt_ui.services import workflow_service

    translator = _translator(template=True, save_text=True)
    image = tmp_path / "page.png"
    image.write_bytes(b"input")
    ctx = Context(image_name=str(image), text_regions=[])
    monkeypatch.setattr(workflow_service, "get_template_path_from_config", lambda: str(image))
    monkeypatch.setattr(workflow_service, "generate_original_text", lambda *_: "Error writing to output file: disk full")
    asyncio.run(translator._handle_template_and_save_text(ctx, _config()))
    assert not ctx.success and not ctx.output_path
    assert "disk full" in ctx.translation_error


def test_concurrent_render_save_failure_matches_progress_and_notification(tmp_path, monkeypatch):
    import numpy as np

    translator = _translator(save_text=False)
    translator._current_save_info = _save_info(tmp_path / "out")
    errors, successes = [], []
    translator.add_file_failed_hook(lambda ctx: errors.append(ctx.image_name))
    translator.add_file_completed_hook(lambda ctx: successes.append(ctx.image_name))
    monkeypatch.setattr(translator, "_save_translated_image", lambda *_a, **_kw: False)
    path = str(tmp_path / "page.png")
    image = Image.new("RGB", (12, 12))
    ctx = Context(image_name=path, input=image, img_rgb=np.asarray(image), text_regions=[])
    pipeline = ConcurrentPipeline(translator, batch_size=1)
    pipeline.total_images = 1
    pipeline.base_contexts[path] = ctx
    pipeline.render_queue.put((ctx, _config()))
    try:
        asyncio.run(pipeline._render_async())
        assert not ctx.success and ctx.translation_error
        assert errors == [path] and successes == []
        assert pipeline.failed_images == {path}
        assert pipeline.stats["rendering"] == 1
    finally:
        image.close()
        for pool in (pipeline._detection_executor, pipeline._translation_executor,
                     pipeline._inpaint_executor, pipeline._render_executor):
            pool.shutdown(wait=False)


def main() -> int:
    return pytest.main([__file__])


if __name__ == "__main__":
    raise SystemExit(main())


def test_repeated_page_receives_only_history_from_its_actual_position(tmp_path):
    first, middle = [tmp_path / name for name in ("a.png", "b.png")]
    output = tmp_path / "out"
    output.mkdir()
    (output / middle.name).write_bytes(b"complete")
    _write_history(middle, "prior", "history")
    translator = _translator(context_size=2)
    plan = plan_batch_inputs(translator, [(str(p), _config()) for p in (first, middle, first)], _save_info(output))
    translator._prepare_resume_context(plan)
    translator._append_resume_context_before(str(first), plan.pending_orders[0])
    assert not translator.all_page_translations
    translator._append_resume_context_before(str(first), plan.pending_orders[1])
    assert translator.all_page_translations[0][0]["translation"] == "history"


@pytest.mark.parametrize("engine", [Translator.openai, Translator.openai_hq])
def test_incremental_run_repairs_missing_project_without_overwriting_image(tmp_path, monkeypatch, engine):
    source = tmp_path / "page.png"
    Image.new("RGB", (6, 6), "white").save(source)
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "page.jpg"
    existing.write_bytes(b"previous image")
    translator = _translator(save_text=True)
    config = Config(translator=TranslatorConfig(translator=engine))

    async def preprocess(image, _config):
        return Context(image_name=image.name, input=image, text_regions=[])

    async def render(ctx, _config):
        ctx.result = ctx.input.copy()
        return ctx

    monkeypatch.setattr(translator, "_translate_until_translation", preprocess)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", render)
    monkeypatch.setattr(translator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_restore_image_context", lambda *_: True)
    items = [(str(source), config)]
    results = asyncio.run(translator.translate_batch(items, save_info=_save_info(out)))
    assert len(results) == 1 and results[0].success and not results[0].skipped
    assert results[0].output_path == str(existing)
    assert existing.read_bytes() == b"previous image"
    assert not (out / source.name).exists()
    assert Path(get_json_path(str(source), create_dir=False)).is_file()
    assert plan_batch_inputs(translator, items, _save_info(out)).skipped_count == 1


def test_no_json_repair_for_direct_paste(tmp_path):
    source = tmp_path / "page.png"
    existing = tmp_path / "out" / "page.png"
    existing.parent.mkdir()
    existing.write_bytes(b"winner")
    translator = _translator(save_text=True, replace_translation=True)
    config = _config()
    config.render.enable_template_alignment = True
    plan = plan_batch_inputs(translator, [(str(source), config)], _save_info(existing.parent))
    assert plan.skipped_count == 1


def test_project_json_exception_preserves_prior_output_and_reports_file_error(tmp_path, monkeypatch):
    source = str(tmp_path / "page.png")
    image = tmp_path / "output.png"
    image.write_bytes(b"completed image")
    translator = _translator(save_text=True)
    failed, completed = [], []
    translator.add_file_failed_hook(failed.append)
    translator.add_file_completed_hook(completed.append)

    def failed_write(*_args):
        raise PermissionError("project directory is read-only")

    monkeypatch.setattr(translator, "_save_text_to_file", failed_write)
    ctx = Context(image_name=source, success=True, output_path=str(image), text_regions=[])
    translator._write_project_metadata(ctx, _config())
    translator._notify_file_completed(ctx)
    translator._notify_file_failed(ctx)
    assert not ctx.success and "read-only" in ctx.translation_error
    assert failed == [ctx] and not completed
    assert image.read_bytes() == b"completed image"
