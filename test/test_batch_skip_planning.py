import _bootstrap  # noqa: F401, I001

import asyncio
import json
from pathlib import Path
from PIL import Image
import pytest

from _batch_fixtures import _config, _save_info, _saved_image, _translator, _write_history

from manga_translator.config import Config, Translator, TranslatorConfig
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


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("own", [False, True])
def test_exact_match_rechecks_owner_when_output_appears_after_planning(tmp_path, forced, own):
    source = tmp_path / "page.png"
    _saved_image(source)
    out = tmp_path / "out"
    out.mkdir()
    translator = _translator()
    options = _save_info(out)
    options["format"] = "png" if forced else None
    plan_path = translator._calculate_output_path

    def publish_after_planning(*args, **kwargs):
        target = plan_path(*args, **kwargs)
        _saved_image(Path(target))
        owner = source if own else tmp_path / "other.png"
        (out / "translation_map.json").write_text(json.dumps({target: str(owner)}), encoding="utf-8")
        return target

    translator._calculate_output_path = publish_after_planning
    plan = plan_batch_inputs(translator, [(str(source), _config())], options)
    assert plan.skipped_count == int(own)
    assert len(plan.pending_items) == int(not own)


def test_backend_plan_owns_existing_output_skip_and_resume_order(tmp_path):
    source_paths = [tmp_path / f"page-{index}.png" for index in range(1, 4)]
    for path in source_paths:
        path.write_bytes(b"source")

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _saved_image(output_dir / source_paths[1].name)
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
    _saved_image(output_path)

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
    prior_bytes = _saved_image(output_path)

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
    assert output_path.read_bytes() == prior_bytes


@pytest.mark.parametrize(
    ("translator_params", "artifact_kind", "expected_reason"),
    [
        ({"template": True, "save_text": True}, "original", "existing_original_text"),
        ({"generate_and_export": True}, "translated", "existing_translated_text"),
        ({"load_text": True}, "image", "existing_output_without_project"),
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
        _saved_image(artifact_path)
    if artifact_kind != "image":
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
    _saved_image(output_dir / source_paths[1].name)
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
    _saved_image(output / "b.png")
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
    monkeypatch.setattr(
        workflow_service, "generate_original_text", lambda *_, **_kw: "Error writing to output file: disk full",
    )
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
    _saved_image(output / middle.name)
    _write_history(middle, "prior", "history")
    translator = _translator(context_size=2)
    plan = plan_batch_inputs(translator, [(str(p), _config()) for p in (first, middle, first)], _save_info(output))
    translator._prepare_resume_context(plan)
    translator._append_resume_context_before(str(first), plan.pending_orders[0])
    assert not translator.all_page_translations
    translator._append_resume_context_before(str(first), plan.pending_orders[1])
    assert translator.all_page_translations[0][0]["translation"] == "history"


@pytest.mark.parametrize("engine", [Translator.openai, Translator.openai_hq])
def test_historical_image_is_not_paired_with_a_new_translation(tmp_path, monkeypatch, engine):
    source = tmp_path / "page.png"
    Image.new("RGB", (6, 6), "white").save(source)
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "page.jpg"
    prior_bytes = _saved_image(existing)
    (out / "translation_map.json").write_text(json.dumps({str(existing): str(source)}), encoding="utf-8")
    translator = _translator(save_text=True)
    config = Config(translator=TranslatorConfig(translator=engine))

    async def must_not_translate(*args, **kwargs):
        pytest.fail("a previous translation may use a different target language")

    monkeypatch.setattr(translator, "_translate_until_translation", must_not_translate)
    items = [(str(source), config)]
    results = asyncio.run(translator.translate_batch(items, save_info=_save_info(out)))
    assert len(results) == 1 and results[0].skipped
    assert results[0].skip_reason == "existing_output_without_project"
    assert results[0].output_path == str(existing)
    assert existing.read_bytes() == prior_bytes
    assert not (out / source.name).exists()
    assert not Path(get_json_path(str(source), create_dir=False)).exists()


def test_no_json_repair_for_direct_paste(tmp_path):
    source = tmp_path / "page.png"
    existing = tmp_path / "out" / "page.png"
    existing.parent.mkdir()
    _saved_image(existing)
    translator = _translator(save_text=True, replace_translation=True)
    config = _config()
    config.render.enable_template_alignment = True
    plan = plan_batch_inputs(translator, [(str(source), config)], _save_info(existing.parent))
    assert plan.skipped_count == 1


def test_project_json_exception_preserves_prior_output_and_reports_file_error(tmp_path, monkeypatch):
    source = str(tmp_path / "page.png")
    image = tmp_path / "output.png"
    prior_bytes = _saved_image(image)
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
    assert image.read_bytes() == prior_bytes


def test_incremental_skip_distinguishes_truncated_nonempty_project(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    _saved_image(out / source.name)
    project = Path(get_json_path(str(source)))
    project.write_bytes(b'{"page.png":{"regions":[')
    translator = _translator(save_text=True)
    config = _config()
    items = [(str(source), config)]
    plan = plan_batch_inputs(translator, items, _save_info(out))
    assert plan.skipped_contexts[0].skip_reason == "existing_output_without_project"
    assert project.read_bytes() == b'{"page.png":{"regions":['
    _write_history(source, "valid", "confirmed")
    assert plan_batch_inputs(translator, items, _save_info(out)).skipped_contexts[0].skip_reason == "existing_output"


def test_project_commit_failure_preserves_previous_json(tmp_path, monkeypatch):
    import os

    source = tmp_path / "page.png"
    _write_history(source, "old", "preserved")
    project = Path(get_json_path(str(source)))
    original = project.read_bytes()
    translator = _translator(save_text=True)
    ctx = Context(image_name=str(source), text_regions=[], success=True)
    replace = os.replace
    attempted = []

    def fail_install(temp, dest):
        if Path(dest) == project:
            attempted.append((Path(temp), Path(temp).read_bytes()))
            raise PermissionError("project is in use")
        return replace(temp, dest)

    monkeypatch.setattr(os, "replace", fail_install)
    translator._write_project_metadata(ctx, _config())
    assert len(attempted) == 1
    assert not ctx.success and ctx.translation_error
    assert project.read_bytes() == original
    staged, contents = attempted[0]
    assert staged.parent == project.parent and not staged.exists()
    assert json.loads(contents)[str(source)]["regions"] == []


def test_same_stem_projects_and_text_exports_have_distinct_owners(tmp_path):
    from services.file_list_data_service import build_file_catalog_snapshot
    from services.workflow_service import (
        generate_original_text,
        generate_translated_text,
    )

    from manga_translator.utils.path_manager import find_json_path

    sources = [tmp_path / name for name in ("page.png", "page.jpg", "page.jpg.png")]
    for source in sources:
        source.write_bytes(b"source")
    translator = _translator(save_text=True)
    out = tmp_path / "out"
    out.mkdir()
    for source in sources:
        _saved_image(out / source.name)
        ctx = Context(image_name=str(source), text_regions=[], success=True)
        translator._write_project_metadata(ctx, _config())
        assert ctx.success
    files = [str(p) for p in sources]
    projects = [find_json_path(p) for p in files]
    assert len(set(projects)) == len(files)
    assert [list(json.loads(Path(project).read_bytes())) for project in projects] == [[p] for p in files]
    assert build_file_catalog_snapshot(files).json_by_file == dict(zip(files, projects))
    for generate, resolve in (
        (generate_original_text, get_original_txt_path), (generate_translated_text, get_translated_txt_path),
    ):
        outputs = [generate(project) for project in projects]
        assert outputs == [resolve(p, create_dir=False) for p in files]
        assert len(set(outputs)) == len(files) and all(Path(p).is_file() for p in outputs)
    assert plan_batch_inputs(translator, [(p, _config()) for p in files], _save_info(out)).skipped_count == 3
    sources[1].rename(tmp_path / "moved.jpg")
    assert find_json_path(files[0]) == projects[0]


def test_existing_project_belongs_only_to_its_recorded_source_after_sibling_added(tmp_path):
    from manga_translator.utils.path_manager import find_json_path

    first, second = tmp_path / "page.jpg", tmp_path / "page.png"
    first.write_bytes(b"first")
    _write_history(first, "first", "preserved")
    original = get_json_path(str(first))
    second.write_bytes(b"second")
    assert find_json_path(str(first)) == original
    assert not find_json_path(str(second))
    assert get_json_path(str(second), create_dir=False) != original
    _write_history(second, "second", "new")
    assert list(json.loads(Path(original).read_bytes())) == [str(first)]


@pytest.mark.parametrize("label", ["BATCH", "HQ", "CONCURRENT", "REPLACE", "LOAD_TEXT"])
def test_project_failure_never_publishes_a_new_image_or_replaces_a_previous_one(tmp_path, monkeypatch, label):
    source = tmp_path / "page.png"
    Image.new("RGB", (5, 5), "white").save(source)
    output = tmp_path / "out"
    output.mkdir()
    previous = output / source.name
    translator = _translator(save_text=False, save_text_file=str(tmp_path / "custom.json"))
    write_project = translator._save_text_to_file

    def context():
        image = Image.new("RGB", (5, 5), "white")
        return Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])

    monkeypatch.setattr(translator, "_save_text_to_file", lambda *_: False)
    for overwrite in (False, True):
        if overwrite:
            prior_bytes = _saved_image(previous)
        ctx = context()
        info = dict(_save_info(output), overwrite=overwrite)
        assert not translator._save_and_cleanup_context(ctx, info, _config(), label)
        assert ctx.translation_error and not ctx.skipped and not ctx.success
        if overwrite:
            assert previous.read_bytes() == prior_bytes
        else:
            assert not previous.exists()
    monkeypatch.setattr(translator, "_save_text_to_file", write_project)
    ctx = context()
    assert translator._save_and_cleanup_context(ctx, info, _config(), label)
    assert ctx.success and Path(ctx.json_path) == tmp_path / "custom.json"
    assert json.loads(Path(ctx.json_path).read_bytes())[str(source)]["last_output_path"] == str(previous)
    assert list(output.glob("*.png")) == [previous]


def test_supported_legacy_json_is_accepted_for_incremental_output(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"source")
    out = tmp_path / "output"
    out.mkdir()
    _saved_image(out / source.name)
    (tmp_path / "page_translations.json").write_text(json.dumps({str(source): {"regions": []}}), encoding="utf-8")
    plan = plan_batch_inputs(_translator(save_text=True), [(str(source), _config())], _save_info(out))
    assert plan.skipped_contexts[0].skip_reason == "existing_output"
    assert not (tmp_path / "manga_translator_work").exists()


def test_result_order_matches_each_occurrence_even_if_second_is_skipped(tmp_path):
    source = str(tmp_path / "a.png")
    other = str(tmp_path / "b.png")
    out = tmp_path / "out"
    out.mkdir()
    _saved_image(out / "a.png")
    raw = [(source, _config()), (other, _config()), (source, _config())]
    plan = plan_batch_inputs(_translator(), raw, _save_info(out))
    # A per-page decision may skip a different occurrence of the same path.
    plan.skipped_contexts = [plan.skipped_contexts[-1]]
    plan.skipped_orders = frozenset({2})
    plan.pending_orders = (0, 1)
    plan.pending_items = raw[:2]
    first = Context(image_name=source)
    middle = Context(image_name=other)
    assert plan.merge_results([middle, first]) == [first, middle, plan.skipped_contexts[0]]


@pytest.mark.parametrize("prior", [False, True])
def test_late_image_publish_failure_rolls_back_only_its_own_metadata(tmp_path, monkeypatch, prior):
    import os

    source = tmp_path / "page.png"
    output = tmp_path / "out"
    output.mkdir()
    destination = output / source.name
    project = Path(get_json_path(str(source)))
    translator = _translator(save_text=True)
    old = b'{"old": {"regions": []}}'
    if prior:
        project.write_bytes(old)
        prior_bytes = _saved_image(destination)
    image = Image.new("RGB", (6, 6), "white")
    ctx = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])
    replace = os.replace

    observed = []

    def fail_image(temp, target):
        if Path(target) == destination:
            observed.append((Path(temp), project.read_bytes()))
            raise PermissionError("file is open by another program")
        return replace(temp, target)

    monkeypatch.setattr(os, "replace", fail_image)
    assert not translator._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert ctx.translation_error and not ctx.skipped
    (staged, contents), = observed
    assert staged.parent == destination.parent and not staged.exists()
    assert json.loads(contents)[str(source)]["last_output_path"] == str(destination)
    if prior:
        assert destination.read_bytes() == prior_bytes
        assert project.read_bytes() == old
    else:
        assert not destination.exists() and not project.exists()
    assert all(p.name == destination.name for p in output.iterdir())


@pytest.mark.parametrize("legacy", [False, True])
def test_adding_a_same_stem_sibling_preserves_edited_text_for_the_proven_owner(tmp_path, legacy):
    from manga_translator.utils.path_manager import find_txt_files, get_legacy_json_path

    first, added = tmp_path / "page.jpg", tmp_path / "page.png"
    first.write_bytes(b"original")
    _write_history(first, "one", "two")
    project = Path(get_json_path(str(first)))
    if legacy:
        project.rename(get_legacy_json_path(str(first)))
    paths = [get_original_txt_path(str(first)), get_translated_txt_path(str(first))]
    for p in paths:
        Path(p).write_text("user edited", encoding="utf-8")
    added.write_bytes(b"sibling")
    assert find_txt_files(str(first)) == tuple(paths)
    assert find_txt_files(str(added)) == (None, None)
    for get_path, previous in zip((get_original_txt_path, get_translated_txt_path), paths):
        other = Path(get_path(str(added)))
        assert str(other) != previous
        other.write_text("sibling text", encoding="utf-8")
        assert Path(get_path(str(first))).read_text(encoding="utf-8") == "user edited"
    assert find_txt_files(str(first)) == tuple(paths)


def test_incremental_custom_project_requires_the_current_page(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    _saved_image(out / source.name)
    project = tmp_path / "project.json"
    translator = _translator(save_text_file=str(project))
    items = [(str(source), _config())]
    data = {str(tmp_path / "other.png"): {"regions": []}}
    for reason in ("existing_output_without_project", "existing_output"):
        project.write_text(json.dumps(data), encoding="utf-8")
        plan = plan_batch_inputs(translator, items, _save_info(out))
        assert plan.skipped_contexts[0].skip_reason == reason
        data[str(source)] = {"regions": []}


@pytest.mark.parametrize("translated", [True, False])
def test_local_export_of_legacy_project_uses_incremental_text_path(tmp_path, translated):
    from manga_translator.utils.path_manager import get_legacy_json_path

    source = str(tmp_path / "page.png")
    Path(source).write_bytes(b"source")
    legacy = Path(get_legacy_json_path(source))
    project = json.dumps({source: {"regions": [{"text": "raw", "translation": "edited"}]}})
    legacy.write_text(project, encoding="utf-8")
    get_target = get_translated_txt_path if translated else get_original_txt_path
    translator = _translator(
        template=not translated, generate_and_export=translated, save_text=True, export_from_local_json=True,
    )
    items = [(source, _config())]
    info = _save_info(tmp_path / "out")
    ctx, = asyncio.run(translator.translate_batch(items, save_info=info))
    assert ctx.output_path == get_target(source, create_dir=False)
    assert plan_batch_inputs(translator, items, info).skipped_count == 1
    assert legacy.read_text(encoding="utf-8") == project


@pytest.mark.parametrize("publish", [True, False])
def test_staging_cleanup_cannot_change_the_result_of_image_publication(tmp_path, monkeypatch, publish):
    import os

    import manga_translator.manga_translator as backend

    source = str(tmp_path / "page.png")
    out = tmp_path / "out"
    out.mkdir()
    project = Path(get_json_path(source))
    image = Image.new("RGB", (6, 6), "white")
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
    translator = _translator(save_text=True)
    unlink = os.unlink

    def install(staged, destination, overwrite):
        if not publish:
            raise PermissionError("image locked")
        Path(destination).write_bytes(Path(staged).read_bytes())

    def denied(path, *args, **kwargs):
        if Path(path).parent == out and str(path).endswith(".tmp") and Path(path).exists():
            raise PermissionError("temporary file locked")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(backend, "install_image", install)
    monkeypatch.setattr(os, "unlink", denied)
    assert translator._save_and_cleanup_context(ctx, _save_info(out), _config()) is publish
    assert project.is_file() is publish
    assert (out / "page.png").is_file() is publish


@pytest.mark.parametrize("engine", [Translator.openai, Translator.openai_hq])
def test_repeated_page_second_read_failure_stays_in_its_input_slot(tmp_path, monkeypatch, engine):
    import manga_translator.manga_translator as backend

    page = str(tmp_path / "page.png")
    Image.new("RGB", (8, 8), "white").save(page)
    translator = _translator(batch_size=3, ignore_errors=True)
    original_open = backend.open_pil_image
    reads = []

    def flaky_open(*args, **kwargs):
        reads.append(1)
        if len(reads) == 2:
            raise PermissionError("second read denied")
        return original_open(*args, **kwargs)

    async def preprocess(image, config):
        return Context(image_name=image.name, input=image, text_regions=[])

    async def render(ctx, config):
        ctx.result = ctx.input.copy()
        ctx.success = True
        return ctx

    monkeypatch.setattr(backend, "open_pil_image", flaky_open)
    monkeypatch.setattr(translator, "_translate_until_translation", preprocess)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", render)
    monkeypatch.setattr(translator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_restore_image_context", lambda *_: True)
    config = Config(translator=TranslatorConfig(translator=engine))
    results = asyncio.run(translator.translate_batch([(page, config)] * 3))
    assert len(reads) == len(results) == 3
    assert [bool(ctx.translation_error) for ctx in results] == [False, True, False]
    assert "second read denied" in results[1].translation_error


@pytest.mark.parametrize("insensitive", [False, True])
def test_sidecar_ambiguity_uses_volume_spelling_rules(tmp_path, monkeypatch, insensitive):
    import os

    from manga_translator.utils import path_manager

    for filename in ("Page.png", "page.jpg", "chapter.png", "chapter.jpg"):
        (tmp_path / filename).write_bytes(b"page")
    # Model a POSIX volume that either resolves or rejects a different spelling.
    monkeypatch.setattr(os.path, "normcase", lambda value: str(value))
    monkeypatch.setattr(os.path, "samefile", lambda left, right: insensitive and str(left).lower() == str(right).lower())
    assert path_manager._shared_stem(str(tmp_path / "chapter.png"))
    assert path_manager._shared_stem(str(tmp_path / "page.jpg")) is insensitive
    assert path_manager._shared_stem(str(tmp_path / "Page.png")) is insensitive
    assert path_manager._shared_stem(str(tmp_path / "PAGE.PNG")) is insensitive


@pytest.mark.parametrize("outcome", ["success", "skipped", "failed", "direct"])
def test_replacement_inpaint_is_published_only_with_a_matching_result(tmp_path, monkeypatch, outcome):
    source = str(tmp_path / "page.png")
    output = tmp_path / "out"
    output.mkdir()
    translator = _translator(save_text=True)
    config = _config()
    config.render.enable_template_alignment = outcome == "direct"
    image = Image.new("RGB", (6, 6), "white")
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[], img_inpainted=object())
    saved = []
    monkeypatch.setattr(translator, "_save_inpainted_image", lambda path, data, **_: saved.append((path, data)) or path)
    if outcome == "skipped":
        _saved_image(output / "page.png")
    if outcome == "failed":
        monkeypatch.setattr(translator, "_save_text_to_file", lambda *_: False)
    translator._save_and_cleanup_context(ctx, _save_info(output), config, "REPLACE")
    assert bool(ctx.success) is (outcome != "failed")
    assert bool(ctx.skipped) is (outcome == "skipped")
    assert saved == ([(source, ctx.img_inpainted)] if outcome == "success" else [])


def test_batch_skip_populates_verified_json_path_and_skips_unpaired_project_lookup(tmp_path):
    from manga_translator.utils.batch_skip import plan_batch_inputs
    from manga_translator.utils.path_manager import get_json_path

    src_ok_path = tmp_path / "ok.png"
    src_orphan_path = tmp_path / "orphan.png"
    _saved_image(src_ok_path)
    _saved_image(src_orphan_path)
    src_ok = str(src_ok_path)
    src_orphan = str(src_orphan_path)
    out = tmp_path / "out"
    out.mkdir()
    _saved_image(out / "ok.png")
    _saved_image(out / "orphan.png")
    ok_json = Path(get_json_path(src_ok))
    ok_json.write_text(json.dumps({src_ok: {"regions": []}}), encoding="utf-8")

    translator = _translator(save_text=True)
    plan = plan_batch_inputs(
        translator,
        [(src_ok, _config()), (src_orphan, _config())],
        _save_info(out),
    )
    assert plan.skipped_count == 2
    by_name = {ctx.image_name: ctx for ctx in plan.skipped_contexts}
    assert by_name[src_ok].skip_reason == "existing_output"
    assert by_name[src_ok].json_path == str(ok_json)
    assert getattr(by_name[src_ok], "_json_path_verified", False) is True
    assert by_name[src_orphan].skip_reason == "existing_output_without_project"
    assert by_name[src_orphan].json_path is None
    assert getattr(by_name[src_orphan], "_json_path_verified", False) is False
