import _bootstrap  # noqa: F401, I001

import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image

from _batch_fixtures import _config, _save_info, _saved_image, _translator, _write_history
from manga_translator.utils import Context
from manga_translator.utils.batch_skip import plan_batch_inputs
from manga_translator.utils.path_manager import get_json_path, get_original_txt_path, get_translated_txt_path


@pytest.mark.parametrize("destination", ["new", "overwrite", "preview"])
def test_missing_import_project_never_publishes_the_fallback(tmp_path, destination):
    source = tmp_path / "page.png"
    Image.new("RGB", (6, 6), "white").save(source)
    output = tmp_path / "out" / source.name
    info = dict(_save_info(output.parent), overwrite=True)
    if destination == "overwrite":
        output.parent.mkdir()
        Image.new("RGB", (6, 6), "blue").save(output)
        previous = output.read_bytes()
    translator = _translator(load_text=True)
    results = asyncio.run(translator.translate_batch(
        [(str(source), _config())], save_info=None if destination == "preview" else info,
    ))
    page, = results
    assert page.translation_error and not page.success and not page.output_path
    if destination == "preview":
        assert page.result.getpixel((0, 0)) == (255, 255, 255)
    if destination == "overwrite":
        assert output.read_bytes() == previous
    else:
        assert not output.exists()


def test_overwrite_respects_a_read_only_image(tmp_path, monkeypatch):
    import os

    from manga_translator.output_publication import install_image

    output = tmp_path / "page.png"
    staged = tmp_path / "staged.png"
    Image.new("RGB", (5, 5), "red").save(output)
    Image.new("RGB", (5, 5), "blue").save(staged)
    original = output.read_bytes()
    output.chmod(0o444)
    try:
        if os.name == "posix" and os.access(output, os.W_OK):
            # Privileged runners can write a read-only file, unlike a desktop user.
            access = os.access
            monkeypatch.setattr(os, "access", lambda p, mode: False if p == str(output) else access(p, mode))
        with pytest.raises(PermissionError):
            install_image(str(staged), str(output), overwrite=True)
        assert output.read_bytes() == original
        assert staged.exists()
    finally:
        output.chmod(0o644)


def test_replacement_keeps_the_inpaint_until_rendered_page_is_saved(tmp_path, monkeypatch):
    import numpy as np

    from manga_translator.utils import replace_translation as replace

    source = tmp_path / "page.png"
    Image.new("RGB", (6, 6), "white").save(source)
    output = tmp_path / "out" / source.name
    translator = _translator(save_text=True, replace_translation=True)
    config = _config()
    config.render.enable_template_alignment = False
    inpaint = np.full((6, 6, 3), 20, dtype=np.uint8)
    calls = []

    async def detect(image, config):
        return Context(input=image, text_regions=[object()], img_rgb=np.asarray(image))

    async def refine(*args):
        return np.zeros((6, 6), dtype=np.uint8)

    async def inpaint_page(*args):
        return inpaint

    async def render(config, ctx):
        ctx.img_inpainted = None
        return np.zeros_like(inpaint)

    monkeypatch.setattr(replace, "find_translated_image", lambda _: str(source))
    monkeypatch.setattr(replace, "scale_regions_to_target", lambda regions, *_: regions)
    monkeypatch.setattr(replace, "match_regions", lambda *a, **kw: [(0, 0, 1)])
    monkeypatch.setattr(replace, "create_matched_regions", lambda *args: ([], [0]))
    monkeypatch.setattr(translator, "_translate_until_translation", detect)
    monkeypatch.setattr(translator, "_run_mask_refinement", refine)
    monkeypatch.setattr(translator, "_run_inpainting", inpaint_page)
    monkeypatch.setattr(translator, "_run_text_rendering", render)
    save_base = translator._save_inpainted_image

    def record_save(path, data, **kwargs):
        calls.append((path, data is inpaint, output.exists(), Path(get_json_path(path, create_dir=False)).exists()))
        return save_base(path, data, **kwargs)

    monkeypatch.setattr(translator, "_save_inpainted_image", record_save)
    page, = asyncio.run(replace.translate_batch_replace_translation(
        translator, [(str(source), config)], _save_info(output.parent)
    ))
    assert page.success, page.translation_error
    assert calls == [(str(source), True, True, True)]
    assert page.img_inpainted is None and not page.inpainted_regeneration_required


@pytest.mark.parametrize("legacy", [False, True])
def test_removed_sibling_keeps_its_own_project_and_edited_text(tmp_path, legacy):
    from manga_translator.utils.path_manager import find_json_path, get_legacy_json_path

    jpg, png = tmp_path / "page.jpg", tmp_path / "page.png"
    jpg.touch()
    _write_history(jpg, "written", "preserved")
    project = Path(get_json_path(str(jpg)))
    if legacy:
        project = project.rename(get_legacy_json_path(str(jpg)))
    texts = [get_original_txt_path, get_translated_txt_path]
    edited = [Path(resolve(str(jpg))) for resolve in texts]
    for path in edited:
        path.write_text("hand edited", encoding="utf-8")
    png.touch()
    jpg.rename(tmp_path / "moved.jpg")
    assert find_json_path(str(png)) is None
    assert get_json_path(str(png), create_dir=False) != str(project)
    _write_history(png, "new", "other")
    assert all(not Path(resolve(str(png), create_dir=False)).exists() for resolve in texts)
    assert all(path.read_text(encoding="utf-8") == "hand edited" for path in edited)
    assert list(json.loads(project.read_bytes())) == [str(jpg)]


@pytest.mark.parametrize("custom", [False, True])
def test_incremental_history_uses_only_the_page_that_qualified(tmp_path, custom):
    source = tmp_path / "page.png"
    out = tmp_path / "out"
    out.mkdir()
    Image.new("RGB", (4, 4), "blue").save(out / source.name)
    _write_history(source, "original", "unselected")
    project = tmp_path / "custom.json" if custom else Path(get_json_path(str(source)))
    translator = _translator(context_size=2, save_text=True, save_text_file=str(project) if custom else None)
    data = {str(tmp_path / "other.png"): {"regions": [{"text": "a", "translation": "other"}]}}
    items = [(str(source), _config())]
    project.write_text(json.dumps(data), encoding="utf-8")
    missing = plan_batch_inputs(translator, items, _save_info(out))
    assert missing.skipped_contexts[0].skip_reason == "existing_output_without_project"
    assert not missing.resume_pages
    data[str(source)] = [{"text": "new", "translation": "selected"}]
    project.write_text(json.dumps(data), encoding="utf-8")
    valid = plan_batch_inputs(translator, items, _save_info(out))
    assert valid.skipped_contexts[0].skip_reason == "existing_output"
    assert valid.resume_pages[0][2][0]["translation"] == "selected"


@pytest.mark.parametrize("original", [False, True])
def test_text_export_reports_unwritable_distinct_directory(tmp_path, original):
    from services.workflow_service import (
        generate_original_text,
        generate_translated_text,
    )

    page = tmp_path / "page.jpg"
    page.touch()
    (tmp_path / "page.png").touch()
    _write_history(page, "text", "translated")
    project = Path(get_json_path(str(page)))
    blocked = project.parents[2] / ("originals" if original else "translations")
    blocked.write_text("blocked", encoding="utf-8")
    generate = generate_original_text if original else generate_translated_text
    assert generate(str(project)).startswith("Error writing to output file:")
    assert blocked.read_text(encoding="utf-8") == "blocked"


def test_a_later_project_writer_wins_even_before_replace_returns(tmp_path, monkeypatch):
    import os

    source = str(tmp_path / "page.png")
    project = Path(get_json_path(source))
    output = tmp_path / "out"
    target = output / "page.png"
    winner = json.dumps({source: {"regions": [], "note": "winner"}}).encode()
    competing = tmp_path / "new.json"
    competing.write_bytes(winner)
    original = os.replace
    calls = []

    def interleave(staged, dest):
        if Path(dest) == target:
            calls.append("image")
            raise PermissionError("image locked")
        original(staged, dest)
        if Path(dest) == project and not calls:
            calls.append("project")
            original(competing, dest)

    monkeypatch.setattr(os, "replace", interleave)
    translator = _translator(save_text=True)
    image = Image.new("RGB", (5, 5))
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
    assert not translator._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert calls[0] == "project" and not target.exists()
    assert project.read_bytes() == winner


@pytest.mark.parametrize("editor", [False, True])
def test_reusing_a_vacated_path_cannot_leave_an_old_alternate_mapping(tmp_path, monkeypatch, editor):
    import os

    from services.export_service import ExportService

    from manga_translator.output_paths import OutputFileIndex

    old, new = str(tmp_path / "page.jpg"), str(tmp_path / "other" / "page.png")
    output = tmp_path / "out"
    output.mkdir()
    target = output / "page.png"  # The old image was removed but its map entry remains.
    mapping = output / "translation_map.json"
    untouched = {str(output / "unrelated.png"): str(tmp_path / "unrelated.png")}
    mapping.write_text(json.dumps({str(target): old, **untouched}), encoding="utf-8")
    translator = _translator()
    stale_index = OutputFileIndex()
    assert stale_index.mapped_source(str(target)) is not None
    original = os.replace
    seen = []

    def inspect_mapping(staged, dest):
        if Path(dest) == target:
            seen.append(json.loads(mapping.read_bytes()).get(str(target)))
        if Path(dest) == mapping and seen and not editor:
            raise OSError("mapping became read-only after image publication")
        original(staged, dest)

    monkeypatch.setattr(os, "replace", inspect_mapping)
    image = Image.new("RGB", (5, 5), "red")
    if editor:
        ExportService()._save_rendered_image(image, str(target), {}, source_path=new)
    else:
        assert translator._save_translated_image(image, str(target), new, overwrite=True)
    assert seen == [None]
    assert not plan_batch_inputs(translator, [(old, _config())], _save_info(output)).skipped_count
    expected = {str(target): new, **untouched} if editor else untouched
    assert json.loads(mapping.read_bytes()) == expected
    assert stale_index.mapped_source(str(target)) == (os.path.normcase(new) if editor else None)
    with Image.open(target) as published:
        assert published.getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.parametrize("editor", [False, True])
def test_overwrite_follows_the_output_symlink_without_replacing_it(tmp_path, editor):
    import os

    from services.export_service import ExportService

    source = str(tmp_path / "result.png")
    _saved_image(Path(source))
    target = tmp_path / "out" / "target.png"
    target.parent.mkdir()
    _saved_image(target)
    if os.name == "posix":
        target.chmod(0o664)
    output = tmp_path / "out" / "result.png"
    try:
        output.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")
    image = Image.new("RGB", (8, 6), "green")
    if editor:
        config = {"app": {"last_output_path": str(output.parent)}}
        ExportService()._save_rendered_image(image, str(output), config, source_path=source)
    else:
        assert _translator()._save_translated_image(image, str(output), source, overwrite=True)
    assert output.is_symlink()
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o664
    with Image.open(target) as published:
        assert published.size == (8, 6)


def test_an_interrupted_project_cannot_validate_a_previous_image(tmp_path, monkeypatch):
    from manga_translator.output_lock import publication_lock
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    source = tmp_path / "page.png"
    _saved_image(source)
    output = tmp_path / "out"
    output.mkdir()
    before = _saved_image(output / source.name)
    _write_history(source, "edited", "manually translated")
    project = Path(get_json_path(str(source)))
    previous = project.read_bytes()
    # Leave the durable checkpoint exactly as it is between the two renames.
    with publication_lock(str(project)):
        ProjectCommit(str(output / source.name)).write(
            str(project), json.dumps({str(source): {"regions": []}}).encode(), source=str(source), sidecar=True,
        )
    checkpoint = Path(pending_project_path(str(project)))
    assert checkpoint.read_bytes().partition(b"\n")[2] == previous
    translator = _translator(save_text=True)
    items = [(str(source), _config())]
    plan = plan_batch_inputs(translator, items, _save_info(output))
    assert plan.skipped_contexts[0].skip_reason == "existing_output_without_project"
    assert not plan.resume_pages and (output / source.name).read_bytes() == before
    from manga_translator.utils.path_manager import find_json_path

    assert find_json_path(str(source)) is None
    image = Image.new("RGB", (8, 8), "red")
    with monkeypatch.context() as patch:
        def fail_image(*args):
            raise PermissionError("output locked")

        patch.setattr("manga_translator.manga_translator.install_image", fail_image)
        failed = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])
        assert not translator._save_and_cleanup_context(failed, dict(_save_info(output), overwrite=True), _config())
    assert checkpoint.read_bytes().partition(b"\n")[2] == previous
    assert plan_batch_inputs(translator, items, _save_info(output)).skipped_contexts[0].skip_reason == "existing_output_without_project"
    ctx = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])
    assert translator._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert not checkpoint.exists()
    assert [p.read_bytes() for p in project.parent.glob(".mt-recovered-*.bak")] == [previous]
    assert plan_batch_inputs(translator, items, _save_info(output)).skipped_contexts[0].skip_reason == "existing_output"


@pytest.mark.parametrize("empty", [False, True])
def test_incremental_save_replaces_damaged_images_only_once(tmp_path, empty):
    source = str(tmp_path / "page.png")
    destination = tmp_path / "result.png"
    destination.write_bytes(b"" if empty else b"not an encoded image")
    translator = _translator()
    image = Image.new("RGB", (8, 6), "red")
    assert translator._save_translated_image(image, str(destination), source, overwrite=False)
    assert translator._save_translated_image(Image.new("RGB", (3, 2)), str(destination), source, overwrite=False) is None
    with Image.open(destination) as result:
        assert result.size == (8, 6)


def test_incremental_save_recovers_broken_png_stream_but_rejects_io_errors(tmp_path, monkeypatch):
    from manga_translator.output_paths import check_image

    source = str(tmp_path / "page.png")
    output = tmp_path / "result.png"
    Image.new("RGB", (20, 30), "red").save(output)
    data = bytearray(output.read_bytes())
    data[data.index(b"IDAT") + 4] = 0  # Invalid compression header inside the image stream.
    output.write_bytes(data)
    assert not check_image(str(output))
    assert _translator()._save_translated_image(Image.new("RGB", (8, 6)), str(output), source, overwrite=False)
    assert check_image(str(output))
    with Image.open(output) as result:
        assert result.size == (8, 6)

    for error in (PermissionError(13, "truncated"), OSError("unknown decoder issue")):
        def unavailable(*_args, reason=error, **_kwargs):
            raise reason

        monkeypatch.setattr(Image, "open", unavailable)
        with pytest.raises(type(error)):
            check_image(str(output))


def test_replanned_output_is_tracked_before_overwrite_on_coarse_filesystems(tmp_path):
    import os
    import time

    from manga_translator.output_paths import OutputLayout, valid_output

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    out = tmp_path / "out"
    out.mkdir()
    target = out / "page.png"
    layout = OutputLayout.from_sources({source: None})
    layout.capture_output(str(target))
    _saved_image(target)
    (out / "translation_map.json").write_text(json.dumps({str(target): "another.png"}), encoding="utf-8")
    info = dict(_save_info(out), output_layout=layout, overwrite=True)
    translator = _translator()
    image = Image.new("RGB", (8, 6), "red")
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
    minimum = time.time_ns()
    assert translator._save_and_cleanup_context(ctx, info, _config())
    assert ctx.output_path != str(target)
    # Coarse timestamps can round a newly written alternate down by one second.
    stamp = minimum - 1_000_000_000
    os.utime(ctx.output_path, ns=(stamp, stamp))
    assert valid_output(ctx.output_path, minimum, layout=layout)


def test_parallel_incremental_writers_publish_one_matching_pair(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    output = tmp_path / "out"
    output.mkdir()
    source = str(tmp_path / "page.png")
    target = output / "page.png"
    target.touch()
    ready = Barrier(2)
    translators = [_translator(save_text=True) for _ in range(2)]

    def publish(size):
        image = Image.new("RGB", (size, size), "red")
        ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
        ready.wait(timeout=10)
        translators[size - 5]._save_and_cleanup_context(ctx, _save_info(output), _config())
        return ctx

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, [5, 6]))
    assert all(result.success for result in results)
    assert sum(bool(result.skipped) for result in results) == 1
    metadata = json.loads(Path(get_json_path(source)).read_bytes())[source]
    with Image.open(target) as published:
        assert published.width == metadata["original_width"]
    assert not list(output.glob("*.tmp"))


@pytest.mark.parametrize("editor", [False, True])
def test_encoder_silent_truncation_never_replaces_an_image(tmp_path, monkeypatch, editor):
    from services import export_service

    import manga_translator.manga_translator as backend

    source = str(tmp_path / "source.png")
    previous = tmp_path / "out.png"
    old_bytes = _saved_image(previous)
    image = Image.new("RGB", (5, 5), "red")

    def bad_encoder(img, path, **kwargs):
        Path(path).write_bytes(old_bytes[:22])

    if editor:
        monkeypatch.setattr(export_service, "save_pil_image", bad_encoder)
        with pytest.raises(OSError):
            export_service.ExportService()._save_rendered_image(image, str(previous), {}, source_path=source)
    else:
        monkeypatch.setattr(backend, "save_pil_image", bad_encoder)
        assert _translator()._save_translated_image(image, str(previous), source, overwrite=True) is False
    assert previous.read_bytes() == old_bytes


def test_failed_image_install_preserves_prior_mapping_and_picture(tmp_path, monkeypatch):
    import os

    target = tmp_path / "page.png"
    prior = _saved_image(target)
    previous = {str(target): "page.jpg"}
    mapping = tmp_path / "translation_map.json"
    mapping.write_text(json.dumps(previous), encoding="utf-8")
    replace = os.replace

    def fail(staged, destination):
        if Path(destination) == target:
            raise PermissionError("busy")
        return replace(staged, destination)

    monkeypatch.setattr(os, "replace", fail)
    assert _translator()._save_translated_image(Image.new("RGB", (4, 5)), str(target), "page.jpg") is False
    assert target.read_bytes() == prior
    assert json.loads(mapping.read_bytes()) == previous


def test_unreadable_output_is_never_overwritten_in_incremental_mode(tmp_path, monkeypatch):
    import builtins

    destination = tmp_path / "result.png"
    prior = _saved_image(destination)
    opened = builtins.open

    def locked(path, *args, **kwargs):
        if isinstance(path, str) and Path(path) == destination:
            raise PermissionError("read access denied")
        return opened(path, *args, **kwargs)

    translator = _translator()
    monkeypatch.setattr(builtins, "open", locked)
    assert translator._save_translated_image(Image.new("RGB", (9, 9)), str(destination), "page.jpg", overwrite=False) is False
    assert destination.read_bytes() == prior


def test_writing_custom_project_preserves_other_pages_and_current_overlays(tmp_path):
    current, other = str(tmp_path / "page.png"), str(tmp_path / "other.png")
    project = tmp_path / "custom.json"
    foreign = {"regions": [], "paint_overlay": "other overlay", "last_export_dir": "foreign"}
    project.write_text(json.dumps({
        other: foreign, current: {"regions": [], "paint_overlay": "mine"},
    }), encoding="utf-8-sig")
    translator = _translator(save_text_file=str(project))
    ctx = Context(image_name=current, text_regions=[], success=True)
    translator._write_project_metadata(ctx, _config())
    result = json.loads(project.read_bytes())
    assert ctx.success and result[other] == foreign
    assert result[current]["paint_overlay"] == "mine"
    assert "last_export_dir" not in result[current]


@pytest.mark.parametrize("problem", ["missing_regions", "bad_region", "invalid_txt", "empty_page"])
def test_import_distinguishes_a_valid_blank_page_from_broken_data(tmp_path, monkeypatch, problem):
    source = tmp_path / "page.png"
    _saved_image(source)
    output = tmp_path / "out"
    output.mkdir()
    before = _saved_image(output / source.name)
    project = Path(get_json_path(str(source)))
    record = {"regions": []}
    if problem == "bad_region":
        record["regions"].append({"text": "damaged", "lines": []})
    elif problem == "missing_regions":
        record = {"last_output_path": str(output / source.name)}
    template = tmp_path / "template.txt"
    template.write_text("<original> => <translated>", encoding="utf-8")
    if problem == "invalid_txt":
        Path(get_original_txt_path(str(source))).write_text("not a translation", encoding="utf-8")
    saved = json.dumps({str(source): record}).encode()
    project.write_bytes(saved)
    translator = _translator(load_text=True)
    monkeypatch.setattr(translator, "_get_default_template_path", lambda: str(template))
    page, = asyncio.run(translator.translate_batch(
        [(str(source), _config())], save_info=dict(_save_info(output), overwrite=True),
    ))
    if problem == "empty_page":
        assert page.success and not page.translation_error and page.output_path
    else:
        assert not page.success and page.translation_error and not page.output_path
        assert project.read_bytes() == saved
        assert (output / source.name).read_bytes() == before


def test_failed_text_import_commit_keeps_original_project_and_user_backups(tmp_path, monkeypatch):
    import os

    from services.workflow_service import safe_update_large_json_from_text

    source = tmp_path / "page.png"
    _write_history(source, "hello", "old")
    project = Path(get_json_path(str(source)))
    old = project.read_bytes()
    template = tmp_path / "template.txt"
    template.write_text("<original> => <translated>", encoding="utf-8")
    edits = tmp_path / "edits.txt"
    edits.write_text(json.dumps({"hello": "new"}), encoding="utf-8")
    backups = [Path(str(project) + f".backup_{i}") for i in range(5)]
    for path in backups:
        path.write_bytes(old)
    attempts = []
    replace = os.replace

    def fail(staged, dest):
        if Path(dest) == project:
            attempts.append((Path(staged).parent, project.exists()))
            raise PermissionError("project still in use")
        return replace(staged, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        result = safe_update_large_json_from_text(str(edits), str(project), str(template))
    assert attempts == [(project.parent, True)]
    assert result.startswith("错误") and project.read_bytes() == old
    result = safe_update_large_json_from_text(str(edits), str(project), str(template))
    assert result.startswith("成功")
    assert json.loads(project.read_bytes())[str(source)]["regions"][0]["translation"] == "new"
    assert all(path.read_bytes() == old for path in backups)


def test_late_output_with_a_different_owner_is_not_an_incremental_success(tmp_path):
    target = tmp_path / "page.png"
    prior = _saved_image(target)
    other = {str(target): str(tmp_path / "another" / "page.png")}
    mapping = tmp_path / "translation_map.json"
    mapping.write_text(json.dumps(other), encoding="utf-8")
    source = str(tmp_path / "src" / "page.png")
    assert _translator()._save_translated_image(Image.new("RGB", (9, 9)), str(target), source, overwrite=False) is False
    assert target.read_bytes() == prior and json.loads(mapping.read_bytes()) == other


def test_editor_keeps_existing_image_when_the_source_map_is_locked(tmp_path, monkeypatch):
    import builtins
    import os

    from services.export_service import ExportService

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    out = tmp_path / "out"
    out.mkdir()
    target = out / "page.png"
    original = _saved_image(target)
    mapping = out / "translation_map.json"
    contents = json.dumps({str(target): source}).encode()
    mapping.write_bytes(contents)
    config = {"app": {"last_output_path": str(out)}}
    service = ExportService()
    assert service.build_output_path(config, source) == str(target)
    op = builtins.open

    def deny_map(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == mapping:
            raise PermissionError("source map in use")
        return op(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", deny_map)
        with pytest.raises(PermissionError, match="source map in use"):
            service._save_rendered_image(Image.new("RGB", (4, 4)), str(target), config, source_path=source)
    assert target.read_bytes() == original and mapping.read_bytes() == contents
    service._save_rendered_image(Image.new("RGB", (4, 4)), str(target), config, source_path=source)
    with Image.open(target) as result:
        assert result.size == (4, 4)


def test_a_damaged_map_is_preserved_before_recording_new_outputs(tmp_path):
    target = tmp_path / "page.png"
    source = str(tmp_path / "src" / "page.png")
    mapping = tmp_path / "translation_map.json"
    malformed = b'{"old":"source",'
    mapping.write_bytes(malformed)
    assert _translator()._save_translated_image(Image.new("RGB", (8, 8)), str(target), source, overwrite=False)
    assert json.loads(mapping.read_bytes()) == {str(target): source}
    assert [p.read_bytes() for p in tmp_path.glob(".translation_map-*.bak")] == [malformed]


@pytest.mark.parametrize("page_key", ["image", "chapter.v1"])
def test_legacy_page_can_be_manually_assigned_to_a_distinct_path(tmp_path, page_key):
    from manga_translator.output_paths import read_project_regions
    from manga_translator.utils.path_manager import find_json_path

    page = tmp_path / "page.jpg"
    _saved_image(page)
    legacy = Path(get_json_path(str(page)))
    history = json.dumps({page_key: [{"text": "a", "translation": "restored"}]})
    legacy.write_text(history, encoding="utf-8")
    _saved_image(tmp_path / "page.png")
    assert not find_json_path(str(page))
    distinct = Path(get_json_path(str(page)))
    assert distinct != legacy
    distinct.write_text(history, encoding="utf-8")
    if page_key == "chapter.v1":
        assert read_project_regions(str(distinct), str(page), sidecar=True) is None
        # Renaming the file alone cannot change an unrelated JSON page key.
        distinct.write_text(json.dumps({page.name: json.loads(history)[page_key]}), encoding="utf-8")
        assert legacy.read_text(encoding="utf-8") == history
    out = tmp_path / "out"
    out.mkdir()
    _saved_image(out / page.name)
    translator = _translator(save_text=True, context_size=1)
    plan = plan_batch_inputs(translator, [(str(page), _config())], _save_info(out))
    assert plan.skipped_contexts[0].skip_reason == "existing_output"
    assert plan.resume_pages[0][2][0]["translation"] == "restored"


@pytest.mark.parametrize("editor", [False, True])
@pytest.mark.parametrize("alias", ["direct", "link", "target"])
def test_commit_rejects_a_file_claimed_after_planning_before_project_write(tmp_path, editor, alias):
    from services.export_service import ExportService

    from manga_translator.output_paths import OutputFileIndex

    source = str(tmp_path / "input" / "page.jpg")
    prior_source = str(tmp_path / "other" / "page.jpg")
    target = tmp_path / "page.png"
    previous = _saved_image(target)
    output = recorded = target
    if alias != "direct":
        link = tmp_path / "alias.png"
        try:
            link.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"Symbolic links unavailable: {exc}")
        if alias == "link":
            output = link
        else:
            recorded = link
    mapping = tmp_path / "translation_map.json"
    previous_map = json.dumps({str(recorded): prior_source}).encode()
    mapping.write_bytes(previous_map)
    image = Image.new("RGB", (7, 11), "red")
    writes = []
    if editor:
        with pytest.raises(FileExistsError):
            ExportService()._save_rendered_image(image, str(output), {}, source_path=source)
    else:
        result = _translator()._save_translated_image(
            image, str(output), source, overwrite=True, save_project=lambda writer: writes.append(writer) or True,
        )
        assert result is False and not writes
    assert mapping.read_bytes() == previous_map and target.read_bytes() == previous
    assert not OutputFileIndex().belongs_to(str(output), source)


@pytest.mark.parametrize("editor", [False, True])
def test_output_symlink_cannot_redirect_a_save_outside_the_selected_directory(tmp_path, editor):
    from services.export_service import ExportService

    source = str(tmp_path / "page.png")
    target = tmp_path / "elsewhere.png"
    prior = _saved_image(target)
    alias = tmp_path / "out" / "final.png"
    alias.parent.mkdir()
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")
    image = Image.new("RGB", (9, 10), "red")
    if editor:
        with pytest.raises(OSError):
            ExportService()._save_rendered_image(image, str(alias), {}, source_path=source)
    else:
        assert _translator()._save_translated_image(image, str(alias), source) is False
    assert alias.is_symlink() and target.read_bytes() == prior
    assert not (alias.parent / "translation_map.json").exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_failed_checkpoint_retirement_reports_incomplete_project_but_keeps_saved_image(
    tmp_path, monkeypatch, interrupted,
):
    import os

    from manga_translator.output_paths import pending_project_path
    from manga_translator.utils.path_manager import find_json_path

    source = tmp_path / "page.png"
    _saved_image(source)
    _write_history(source, "previous", "text")
    output = tmp_path / "out"
    project = Path(get_json_path(str(source)))
    previous = project.read_bytes()
    marker = Path(pending_project_path(str(project)))
    if interrupted:
        marker.write_bytes(previous)
    unlink = os.unlink

    def deny_retirement(path, *args, **kw):
        if Path(path) == marker:
            raise PermissionError("checkpoint locked")
        return unlink(path, *args, **kw)

    monkeypatch.setattr(os, "unlink", deny_retirement)
    image = Image.new("RGB", (7, 11), "green")
    ctx = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])
    backend = _translator(save_text=True)
    assert not backend._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert not ctx.success and not ctx.json_path and not ctx.result
    assert "checkpoint locked" in ctx.translation_error
    assert ctx.output_path == str(output / source.name)
    checkpoint = marker.read_bytes()
    assert (checkpoint if interrupted else checkpoint.partition(b"\n")[2]) == previous
    assert not find_json_path(str(source))
    backups = [p.read_bytes() for p in project.parent.glob(".mt-recovered-*.bak")]
    assert backups == ([previous] if interrupted else [])
    with Image.open(ctx.output_path) as saved:
        assert saved.size == (7, 11)


@pytest.mark.parametrize("interruption", ["before", "during", "changed"])
def test_batch_edit_cannot_overwrite_a_pending_or_replaced_project(tmp_path, monkeypatch, interruption):
    from services import batch_edit_engine as engine

    from manga_translator.output_paths import pending_project_path

    source = str(tmp_path / "page.png")
    project = get_json_path(source)
    region = {"texts": ["a"], "lines": [[[0, 0], [2, 0], [2, 4], [0, 4]]], "font_size": 20}
    saved = json.dumps({source: {"regions": [region]}}).encode()
    Path(project).write_bytes(saved)
    marker = Path(pending_project_path(project))
    scheme = {"actions": [{"type": "set_fields", "fields": {"font_size": 25}}]}
    selected = [item.key for item in engine.scan_matches([project], scheme).matches]
    assert selected == [(project, source, 0)]
    if interruption == "before":
        marker.write_bytes(saved)
    else:
        update = engine.apply_scheme_to_region

        def interrupt(*args):
            if interruption == "changed":
                Path(project).write_bytes(saved + b"\n")
            else:
                marker.write_bytes(saved)
            return update(*args)

        monkeypatch.setattr(engine, "apply_scheme_to_region", interrupt)
    report = engine.apply_matches(selected, scheme)
    assert report.errors and not report.written_files and not report.changed_regions
    expected = saved + (b"\n" if interruption == "changed" else b"")
    assert Path(project).read_bytes() == expected and not engine.has_backup(project)
    if marker.exists():
        Path(project + ".bak").write_bytes(b"earlier")
        assert engine.restore_files([project]).errors
        assert Path(project).read_bytes() == expected and Path(project + ".bak").read_bytes() == b"earlier"


@pytest.mark.parametrize("raised", [False, True])
def test_failed_replacement_inpaint_cannot_reuse_an_old_base(tmp_path, monkeypatch, raised):
    import numpy as np

    from manga_translator.utils.path_manager import (
        find_inpainted_path,
        find_json_path,
        get_inpainted_path,
    )

    source = tmp_path / "page.png"
    _saved_image(source)
    previous = Path(get_inpainted_path(str(source)))
    prior = _saved_image(previous)
    translator = _translator(save_text=True, save_mask=True, replace_translation=True)
    config = _config()
    config.render.enable_template_alignment = False
    image = Image.new("RGB", (5, 6), "green")
    base = np.full((6, 5, 3), 50, dtype=np.uint8)
    ctx = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[],
                  mask=np.ones((6, 5), dtype=np.uint8), img_inpainted=base)

    def denied(*args, **kwargs):
        if raised:
            raise OSError("inpaint cache locked")
        return None

    with monkeypatch.context() as patch:
        patch.setattr(translator, "_save_inpainted_image", denied)
        assert translator._save_and_cleanup_context(ctx, _save_info(tmp_path / "out"), config, "REPLACE")
    assert ctx.success and ctx.inpainted_regeneration_required
    assert Path(ctx.output_path).is_file() and find_json_path(str(source))
    assert previous.read_bytes() == prior and not find_inpainted_path(str(source))
    # The very next successful refresh may reuse the new clean base.
    assert translator._save_inpainted_image(str(source), base)
    assert find_inpainted_path(str(source)) == str(previous)
    with Image.open(previous) as saved:
        assert saved.getpixel((0, 0)) == (50, 50, 50)


@pytest.mark.parametrize("failure", ["locked", "truncated"])
def test_editor_only_retires_stale_inpaint_marker_after_a_complete_save(tmp_path, monkeypatch, failure):
    from services import export_service

    from manga_translator.utils.path_manager import (
        find_inpainted_path,
        get_inpainted_path,
        set_inpaint_cache_valid,
    )

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    cache = Path(get_inpainted_path(source))
    previous = _saved_image(cache)
    set_inpaint_cache_valid(source, False)
    service = export_service.ExportService()
    base = Image.new("RGB", (5, 6), "red")

    def fail_install(*args, **kwargs):
        raise PermissionError("in use")

    with monkeypatch.context() as patch:
        if failure == "locked":
            patch.setattr(export_service, "_atomic_replace_file", fail_install)
        else:
            patch.setattr(export_service, "save_pil_image", lambda img, path, **kw: Path(path).write_bytes(previous[:20]))
        with pytest.raises(OSError):
            service.save_inpainted_image(source, base)
    assert cache.read_bytes() == previous and find_inpainted_path(source) is None
    assert not list(cache.parent.glob("*.tmp"))
    assert service.save_inpainted_image(source, base) == str(cache)
    assert find_inpainted_path(source) == str(cache)
    with Image.open(cache) as reopened:
        assert reopened.getpixel((0, 0)) == (255, 0, 0)


def test_editor_does_not_clear_an_unrecognized_inpaint_marker(tmp_path):
    from services.export_service import ExportService

    from manga_translator.utils.path_manager import (
        find_inpainted_path,
        inpaint_cache_marker,
    )

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    marker = Path(inpaint_cache_marker(source, create_dir=True))
    marker.write_bytes(b"unrelated contents")
    with pytest.raises(OSError, match="Unrecognized inpaint marker"):
        ExportService().save_inpainted_image(source, Image.new("RGB", (5, 6), "red"))
    assert marker.read_bytes() == b"unrelated contents"
    assert find_inpainted_path(source) is None


def test_photoshop_script_excludes_a_stale_inpaint_layer(tmp_path, monkeypatch):
    import tempfile

    from manga_translator.utils.path_manager import (
        get_inpainted_path,
        get_work_dir,
        set_inpaint_cache_valid,
    )
    from manga_translator.utils.photoshop_export import photoshop_export

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    cache = Path(get_inpainted_path(source))
    _saved_image(cache)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    script = Path(get_work_dir(source)) / "psd" / "page_photoshop_script.jsx"
    for valid in (True, False, True):
        set_inpaint_cache_valid(source, valid)
        photoshop_export(str(tmp_path / "page.psd"), Context(), image_path=source, script_only=True)
        assert (cache.name in script.read_text(encoding="utf-8")) is valid


def test_exact_owner_survives_a_directory_scan_error(tmp_path, monkeypatch):
    import os

    from manga_translator.output_paths import OutputFileIndex

    target = tmp_path / "page.png"
    prior = _saved_image(target)
    source = str(tmp_path / "other.jpg")
    (tmp_path / "translation_map.json").write_text(json.dumps({str(target): source}), encoding="utf-8")
    scandir = os.scandir

    def deny_listing(path):
        if Path(path) == tmp_path:
            raise PermissionError("directory is not listable")
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_listing)
        index = OutputFileIndex()
        assert index.belongs_to(str(target), source, require_map=True)
        assert not index.belongs_to(str(target), str(tmp_path / "page.jpg"))
    assert target.read_bytes() == prior


@pytest.mark.parametrize("first", ["real", "alias"])
def test_publishing_through_a_directory_link_keeps_both_mapping_keys(tmp_path, first):
    from manga_translator.output_publication import mapped_output

    folder = tmp_path / "real"
    folder.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(folder, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory links unavailable: {exc}")
    target = folder / "Page.png"
    link = alias / target.name
    source = str(tmp_path / "Page.jpg")
    _saved_image(target)
    mapping = folder / "translation_map.json"
    mapping.write_text(json.dumps({str(target if first == "real" else link): source}), encoding="utf-8")
    with mapped_output(str(link), source):
        _saved_image(link)
    saved = json.loads(mapping.read_bytes())
    assert saved[str(target)] == saved[str(link)] == source
    with pytest.raises(FileExistsError), mapped_output(str(target), str(tmp_path / "Other.jpg")):
        pytest.fail("foreign owner accepted")


def test_image_and_project_save_needs_no_directory_listing(tmp_path, monkeypatch):
    import errno
    import os

    from manga_translator.output_paths import pending_project_path

    source = tmp_path / "page.png"
    _saved_image(source)
    project = Path(get_json_path(str(source)))
    output = tmp_path / "out"
    output.mkdir()
    image = Image.new("RGB", (7, 9), "red")
    ctx = Context(image_name=str(source), input=image, result=image.copy(), text_regions=[])
    translator = _translator(save_text=True)
    if os.name == "posix":
        directory = os.path.realpath(project.parent)
        real_open = os.open
        denied = []

        def deny_directory_read(path, flags, *args, **kwargs):
            if path == directory and flags == (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)):
                denied.append(path)
                raise PermissionError(errno.EACCES, "directory read denied", path)
            return real_open(path, flags, *args, **kwargs)

        # chmod alone is ineffective for privileged CI runners.
        monkeypatch.setattr(os, "open", deny_directory_read)
        project.parent.chmod(0o300)
    try:
        assert translator._save_and_cleanup_context(ctx, _save_info(output), _config())
        if os.name == "posix":
            assert denied == [directory]
        metadata = json.loads(project.read_bytes())[str(source)]
        with Image.open(output / source.name) as saved:
            assert saved.size == (metadata["original_width"], metadata["original_height"]) == (7, 9)
        assert not os.path.lexists(pending_project_path(str(project)))
    finally:
        if os.name == "posix":
            project.parent.chmod(0o700)


def test_text_export_needs_no_directory_listing_and_retains_an_existing_lock_file(tmp_path):
    import os

    from manga_translator.output_paths import valid_output, write_text_export

    directory = tmp_path / "out"
    directory.mkdir()
    target = str(directory / "page.txt")
    lock = directory / ".mt-publish.lock"
    if os.name == "posix":
        directory.chmod(0o300)
    try:
        write_text_export(target, "")
        assert valid_output(target, text_output=True)
        assert not lock.exists()
        lock.write_bytes(b"unrelated")
        write_text_export(target, "complete")
        assert Path(target).read_bytes() == b"complete"
        assert lock.read_bytes() == b"unrelated"
    finally:
        if os.name == "posix":
            directory.chmod(0o700)


def test_editor_merges_the_current_page_with_the_latest_locked_project(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from services import export_service

    source = str(tmp_path / "page.png")
    other = str(tmp_path / "other.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    data = {source: {"regions": [], "upscale_ratio": 2}, other: {"regions": []}}
    project.write_text(json.dumps(data), encoding="utf-8")
    lock = export_service.publication_lock

    @contextmanager
    def update_before_lock(*paths):
        data[source]["upscale_ratio"] = 4
        data[other]["paint_overlay"] = "latest"
        project.write_text(json.dumps(data), encoding="utf-8-sig")
        with lock(*paths):
            yield

    monkeypatch.setattr(export_service, "publication_lock", update_before_lock)
    export_service.ExportService().save_editor_project(source, [], None, {})
    saved = json.loads(project.read_bytes())
    assert saved[source]["upscale_ratio"] == 4 and saved[other] == data[other]
    assert saved[source]["skip_text_replacements"]


@pytest.mark.parametrize("editor", [True, False])
def test_implicit_project_link_cannot_redirect_an_edit_to_another_directory(tmp_path, editor):
    from services.export_service import ExportService

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    external = tmp_path / "elsewhere.json"
    previous = json.dumps({source: {"regions": [], "last_export_dir": "other"}}).encode()
    external.write_bytes(previous)
    try:
        project.symlink_to(external)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")
    if editor:
        with pytest.raises(OSError, match="directory"):
            ExportService().save_editor_project(source, [], None, {})
    else:
        ctx = Context(image_name=source, text_regions=[], success=True)
        _translator(save_text=True)._write_project_metadata(ctx, _config())
        assert not ctx.success
    assert project.is_symlink() and external.read_bytes() == previous


@pytest.mark.parametrize("kind", ["project", "inpaint"])
def test_editor_sidecar_link_cannot_overwrite_another_page_in_the_same_folder(tmp_path, kind):
    from services.export_service import ExportService

    from manga_translator.utils.path_manager import get_inpainted_path

    first, second = str(tmp_path / "one.png"), str(tmp_path / "two.png")
    _saved_image(Path(first))
    _saved_image(Path(second))
    # With a same-stem sibling, the path manager reuses an existing by_filename
    # sidecar. A plain unambiguous filename already falls back to a separate path.
    if kind == "project":
        _saved_image(tmp_path / "one.jpg")
        _saved_image(tmp_path / "two.jpg")
    path_for = get_json_path if kind == "project" else get_inpainted_path
    alias, target = Path(path_for(first)), Path(path_for(second))
    if kind == "project":
        target.write_text(json.dumps({second: {"regions": []}}), encoding="utf-8")
    else:
        _saved_image(target)
    original = target.read_bytes()
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")
    assert Path(path_for(first)) == alias
    service = ExportService()
    with pytest.raises(OSError, match="link"):
        if kind == "project":
            service.save_editor_project(first, [], None, {})
        else:
            service.save_inpainted_image(first, Image.new("RGB", (5, 6), "red"))
    assert alias.is_symlink() and target.read_bytes() == original


@pytest.mark.parametrize("sidecar", [False, True])
def test_repeated_save_of_identical_project_still_requires_the_interrupted_page(tmp_path, sidecar):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    first, second = str(tmp_path / "one.png"), str(tmp_path / "two.png")
    project = tmp_path / "book.json"
    contents = json.dumps({first: {"regions": []}, second: {"regions": []}}).encode()
    project.write_bytes(contents)
    marker = Path(pending_project_path(str(project)))
    ProjectCommit(str(tmp_path / "out.png")).write(str(project), contents, source=first, sidecar=sidecar)
    before = marker.read_bytes()
    with pytest.raises(OSError, match="Another page"), ProjectCommit(str(tmp_path / "out.png")) as other:
        other.write(str(project), contents, source=second, sidecar=sidecar)
    assert marker.read_bytes() == before and project.read_bytes() == contents
    with ProjectCommit(str(tmp_path / "out.png")) as original:
        original.write(str(project), contents, source=first, sidecar=sidecar)
    assert not marker.exists() and project.read_bytes() == contents
    assert [p.read_bytes() for p in tmp_path.glob(".mt-recovered-*.bak")] == [contents]


@pytest.mark.parametrize("different_format", [True, False])
def test_checkpoint_cannot_be_retired_by_publishing_elsewhere(tmp_path, different_format):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    output = tmp_path / "out"
    output.mkdir()
    target = output / "page.png"
    previous = _saved_image(target)
    project = tmp_path / "book.json"
    data = json.dumps({source: {"regions": []}}).encode()
    ProjectCommit(str(target)).write(str(project), data, source=source)
    marker = Path(pending_project_path(str(project)))
    checkpoint = marker.read_bytes()
    backend = _translator(save_text=True, save_text_file=str(project))

    def save(folder, fmt):
        image = Image.new("RGB", (7, 9), "red")
        ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
        options = dict(_save_info(folder), overwrite=True, format=fmt)
        return backend._save_and_cleanup_context(ctx, options, _config())

    other = output / "page.jpg" if different_format else tmp_path / "other" / "page.png"
    assert not save(other.parent, other.suffix[1:])
    assert marker.read_bytes() == checkpoint and project.read_bytes() == data
    assert target.read_bytes() == previous and not other.exists()
    assert save(output, "png")
    assert not marker.exists() and target.read_bytes() != previous


def test_page_only_checkpoint_still_checks_the_source_and_preserves_the_old_project(tmp_path):
    from manga_translator.output_paths import path_key, pending_project_path
    from manga_translator.output_publication import ProjectCommit

    first, second = str(tmp_path / "one.png"), str(tmp_path / "two.png")
    target = str(tmp_path / "out.png")
    project = tmp_path / "book.json"
    data = json.dumps({first: {"regions": []}, second: {"regions": []}}).encode()
    project.write_bytes(data)
    marker = Path(pending_project_path(str(project)))
    marker.write_bytes(b"mt-pending-v1 " + json.dumps(path_key(first)).encode("ascii") + b"\n" + data)
    with pytest.raises(OSError, match="Another page"), ProjectCommit(target) as other:
        other.write(str(project), data, source=second)
    with ProjectCommit(target) as original:
        original.write(str(project), data, source=first)
    assert not marker.exists() and project.read_bytes() == data
    assert [p.read_bytes() for p in tmp_path.glob(".mt-recovered-*.bak")] == [data]


def test_unattributed_legacy_checkpoint_does_not_clear_an_unchanged_shared_project(tmp_path):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    first, second = str(tmp_path / "a.png"), str(tmp_path / "b.png")
    project = tmp_path / "shared.json"
    data = json.dumps({first: {"regions": []}, second: {"regions": []}}).encode()
    project.write_bytes(data)
    marker = Path(pending_project_path(str(project)))
    marker.write_bytes(data)
    with pytest.raises(OSError, match="interrupted page"), ProjectCommit(str(tmp_path / "out.png")) as attempt:
        attempt.write(str(project), data, source=second)
    assert marker.read_bytes() == data and project.read_bytes() == data


def test_backup_directory_sync_failure_stops_recovery_before_project_replacement(tmp_path, monkeypatch):
    from manga_translator import output_publication
    from manga_translator.output_paths import pending_project_path

    source = str(tmp_path / "a.png")
    project = tmp_path / "book.json"
    marker = Path(pending_project_path(str(project)))
    before = json.dumps({source: {"regions": ["prior correction"]}}).encode()
    edited = json.dumps({source: {"regions": ["manual edit"]}}).encode()
    marker.write_bytes(before)
    project.write_bytes(edited)

    def deny_sync(path):
        assert Path(path).parent == tmp_path
        assert Path(path).read_bytes() == edited
        raise OSError("directory sync failed")

    monkeypatch.setattr(output_publication, "_sync_parent_directory", deny_sync)
    with pytest.raises(OSError, match="directory sync failed"), output_publication.ProjectCommit(str(tmp_path / "out.png")) as writer:
        writer.write(str(project), json.dumps({source: {"regions": []}}).encode(), source=source)
    assert marker.read_bytes() == before and project.read_bytes() == edited


@pytest.mark.parametrize("backup_allowed", [True, False])
def test_recovery_preserves_edits_from_a_version_that_ignored_the_checkpoint(tmp_path, monkeypatch, backup_allowed):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    source = str(tmp_path / "page.png")
    project = tmp_path / "book.json"
    marker = Path(pending_project_path(str(project)))

    def page(text):
        return json.dumps({source: {"regions": [{"text": text}]}}).encode()

    marker.write_bytes(page("previous"))
    project.write_bytes(page("manual correction"))

    def recover():
        with ProjectCommit(str(tmp_path / "out.png")) as writer:
            writer.write(str(project), page("regenerated"), source=source)

    if not backup_allowed:
        import tempfile

        create = tempfile.NamedTemporaryFile

        def deny_copy(*args, **kwargs):
            if kwargs.get("prefix") == ".mt-unconfirmed-":
                raise PermissionError("backup unavailable")
            return create(*args, **kwargs)

        monkeypatch.setattr(tempfile, "NamedTemporaryFile", deny_copy)
        with pytest.raises(PermissionError, match="backup unavailable"):
            recover()
        assert marker.read_bytes() == page("previous")
        assert project.read_bytes() == page("manual correction")
        return

    recover()
    assert project.read_bytes() == page("regenerated") and not marker.exists()
    assert [p.read_bytes() for p in tmp_path.glob(".mt-recovered-*.bak")] == [page("previous")]
    assert [p.read_bytes() for p in tmp_path.glob(".mt-unconfirmed-*.bak")] == [page("manual correction")]


@pytest.mark.parametrize("had_project", [False, True])
def test_only_the_interrupted_page_may_retire_a_shared_project_checkpoint(tmp_path, had_project):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.output_publication import ProjectCommit

    first, second = str(tmp_path / "a.png"), str(tmp_path / "b.png")
    for path in (first, second):
        _saved_image(Path(path))
    project = tmp_path / "book.json"
    data = {first: {"regions": []}, second: {"regions": [], "paint_overlay": "other"}} if had_project else {}
    previous = json.dumps(data).encode() if had_project else b""
    if had_project:
        project.write_bytes(previous)
    data[first] = {"regions": [{"text": "unfinished"}]}
    unfinished = json.dumps(data).encode()
    ProjectCommit(str(tmp_path / "out" / "a.png")).write(str(project), unfinished, source=first)
    marker = Path(pending_project_path(str(project)))
    backend = _translator(save_text=True, save_text_file=str(project))
    output = tmp_path / "out"

    def save(source):
        image = Image.new("RGB", (7, 11), "green")
        ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
        return backend._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())

    assert not save(second)
    assert marker.read_bytes().partition(b"\n")[2] == previous and project.read_bytes() == unfinished
    assert not (output / "b.png").exists()
    assert save(first)
    assert (output / "a.png").is_file() and not marker.exists()
    assert [p.read_bytes() for p in project.parent.glob(".mt-recovered-*.bak")] == [previous]
    if had_project:
        assert json.loads(project.read_bytes())[second] == data[second]
    assert save(second)


@pytest.mark.parametrize("marker_failure", [False, True])
def test_export_result_reports_the_written_base_even_when_marker_cleanup_fails(tmp_path, monkeypatch, marker_failure):
    from types import SimpleNamespace

    from services.export_service import BackendRenderResult, ExportService

    from manga_translator.utils.path_manager import (
        get_inpainted_path,
        inpaint_cache_marker,
    )

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    marker = Path(inpaint_cache_marker(source, create_dir=True))
    if marker_failure:
        marker.write_bytes(b"unrelated")
    service = ExportService()
    image = Image.new("RGB", (5, 6), "red")
    job = SimpleNamespace(
        export_base=SimpleNamespace(kind="backend_inpaint", source_image=image), config={}, source_path=source,
        output_path=str(tmp_path / "out" / "page.png"), regions=[], paint_overlay=None, stamp_overlay=None, paste_overlays=[],
    )
    monkeypatch.setattr(service, "_build_load_text_payload", lambda *a, **kw: {})
    monkeypatch.setattr(service, "_prepare_translator_params", lambda config: {})
    monkeypatch.setattr(service, "_execute_backend_render", lambda *a, **kw: BackendRenderResult(image.copy(), image))
    result = service.execute_export_job(job)
    assert result.inpainted_persisted and Path(get_inpainted_path(source)).is_file()
    assert bool(result.error) == marker_failure
    assert Path(job.output_path).is_file() != marker_failure
    if marker_failure:
        assert "Unrecognized inpaint marker" in result.error and marker.read_bytes() == b"unrelated"


@pytest.mark.parametrize("original", [b'{"truncated":', b"\xffbad encoding", b"[]"])
@pytest.mark.parametrize("installed", [False, True])
def test_recover_regenerated_single_page_keeps_the_original_unreadable_checkpoint(tmp_path, original, installed):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.utils.path_manager import find_json_path

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    marker = Path(pending_project_path(str(project)))
    # Simulate termination on either side of replacing the damaged project.
    marker.write_bytes(original)
    project.write_bytes(json.dumps({source: {"regions": []}}).encode() if installed else original)
    backend = _translator(save_text=True)
    output = tmp_path / "out"
    image = Image.new("RGB", (7, 5), "red")
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
    assert backend._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert find_json_path(source) == str(project) and not marker.exists()
    assert [p.read_bytes() for p in project.parent.glob(".mt-recovered-*.bak")] == [original]
    assert json.loads(project.read_bytes())[source]["regions"] == []
    with Image.open(output / "page.png") as result:
        assert result.size == (7, 5)


@pytest.mark.parametrize("custom", [False, True])
def test_unreadable_checkpoint_cannot_authorize_shared_or_custom_project_recovery(tmp_path, custom):
    from manga_translator.output_paths import pending_project_path

    source, other = str(tmp_path / "a.png"), str(tmp_path / "b.png")
    _saved_image(Path(source))
    project = tmp_path / "custom.json" if custom else Path(get_json_path(source))
    pages = {source: {"regions": []}}
    if not custom:
        pages[other] = {"regions": [], "paint_overlay": "keep"}
    before = json.dumps(pages).encode()
    project.write_bytes(before)
    marker = Path(pending_project_path(str(project)))
    marker.write_bytes(b"damaged")
    backend = _translator(save_text=True, save_text_file=str(project) if custom else None)
    output = tmp_path / "out"
    image = Image.new("RGB", (7, 5), "red")
    ctx = Context(image_name=source, input=image, result=image.copy(), text_regions=[])
    assert not backend._save_and_cleanup_context(ctx, dict(_save_info(output), overwrite=True), _config())
    assert project.read_bytes() == before and marker.read_bytes() == b"damaged"
    assert not (output / "a.png").exists()


def test_atomic_write_and_paired_project_save_respect_read_only_targets(tmp_path, monkeypatch):
    import os

    from manga_translator.output_paths import (
        atomic_write_bytes,
        pending_project_path,
        write_text_export,
    )
    from manga_translator.output_publication import ProjectCommit

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    original = json.dumps({source: {"regions": []}}).encode("utf-8")
    project.write_bytes(original)

    text_export = tmp_path / "page_translated.txt"
    text_export.write_text("keep", encoding="utf-8")

    project.chmod(0o444)
    text_export.chmod(0o444)
    try:
        if os.name == "posix" and os.access(project, os.W_OK):
            # Privileged POSIX runners bypass mode bits on os.access; simulate non-root user.
            real_access = os.access
            protected = {os.path.realpath(project), os.path.realpath(text_export)}
            monkeypatch.setattr(
                os,
                "access",
                lambda p, mode: False if os.path.realpath(p) in protected else real_access(p, mode),
            )
        with pytest.raises(PermissionError):
            atomic_write_bytes(str(project), b'{"overwrite": true}')
        assert project.read_bytes() == original
        assert not list(project.parent.glob("*.tmp"))

        with pytest.raises(PermissionError):
            write_text_export(str(text_export), "")
        assert text_export.read_text(encoding="utf-8") == "keep"
        assert not (tmp_path / f".{text_export.name}.mt-empty").exists()

        output = tmp_path / "out" / "page.png"
        with pytest.raises(PermissionError):
            with ProjectCommit(str(output)) as commit:
                commit.write(str(project), b'{"overwrite": true}', source=source, sidecar=True)
        assert project.read_bytes() == original
        assert not Path(pending_project_path(str(project))).exists()
    finally:
        project.chmod(0o644)
        text_export.chmod(0o644)


@pytest.mark.parametrize("snapshot_cache", [False, True])
def test_output_owners_checks_symlinks_created_after_directory_indexed(tmp_path, snapshot_cache):
    from manga_translator.output_paths import OutputFileIndex, OutputLayout
    from manga_translator.utils.batch_skip import _skip_decision

    input_dir = tmp_path / "input"
    input_dir.mkdir()
    src_a = input_dir / "target.png"
    src_b = input_dir / "alias.png"
    _saved_image(src_a)
    _saved_image(src_b)

    out = tmp_path / "out"
    out.mkdir()
    target = out / "target.png"
    _saved_image(target)
    mapping = out / "translation_map.json"
    mapping.write_text(json.dumps({str(target): str(src_a)}), encoding="utf-8")

    # Populate OutputOwners before any symlink exists in out/.
    index = OutputFileIndex(snapshot_cache=snapshot_cache)
    layout = OutputLayout([], [str(src_a), str(src_b)])
    save_info = dict(_save_info(out), overwrite=False, output_layout=layout)
    backend = _translator()
    skip_a = _skip_decision(backend, str(src_a), _config(), save_info, index)
    assert skip_a is not None and skip_a.reason == "existing_output"
    assert index.belongs_to(str(target), str(src_a))
    assert not index.belongs_to(str(target), str(src_b))

    # Create a new symlink alias.png -> target.png without modifying translation_map.json.
    alias = out / "alias.png"
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")

    # Cached OutputOwners must still resolve alias.png -> target.png ownership:
    # reject another source (src_b) while continuing to allow the same source (src_a).
    assert not index.belongs_to(str(alias), str(src_b))
    assert not index.belongs_to(str(alias), str(src_b), verify_fresh=True)
    assert _skip_decision(backend, str(src_b), _config(), save_info, index) is None
    assert index.belongs_to(str(alias), str(src_a))
    assert index.belongs_to(str(alias), str(src_a), verify_fresh=True)
    if not snapshot_cache:
        assert index.find(str(alias), source=str(src_a)) == str(alias)


def test_output_owners_detects_retargeted_mapped_symlink_without_map_change(tmp_path, monkeypatch):
    import os
    import time

    from manga_translator import output_paths
    from manga_translator.output_paths import OutputFileIndex

    input_dir = tmp_path / "input"
    input_dir.mkdir()
    src_a = input_dir / "a.png"
    src_b = input_dir / "b.png"
    _saved_image(src_a)
    _saved_image(src_b)

    out = tmp_path / "out"
    out.mkdir()
    old_target = out / "old.png"
    new_target = out / "new.png"
    _saved_image(old_target)
    _saved_image(new_target)
    alias = out / "alias.png"
    try:
        alias.symlink_to(old_target)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")

    mapping = out / "translation_map.json"
    mapping.write_text(json.dumps({str(alias): str(src_a)}), encoding="utf-8")
    # Anchor the directory mtime in the past so retargeting advances dir_version deterministically
    # even on coarse-tick filesystems (e.g. Windows 15.6ms clock tick).
    past = time.time() - 2.0
    os.utime(out, (past, past))

    index = OutputFileIndex()
    assert not index.belongs_to(str(old_target), str(src_b))
    assert index.belongs_to(str(old_target), str(src_a))
    assert index.belongs_to(str(new_target), str(src_b))  # Unowned before retargeting.

    # Retarget the mapped symlink to new.png without modifying translation_map.json.
    alias.unlink()
    alias.symlink_to(new_target)

    # Cached OutputOwners must invalidate on dir_version change and rebuild the reverse index:
    # resolve the retargeted alias to src_a (rejecting src_b) while releasing old.png.
    assert not index.belongs_to(str(new_target), str(src_b))
    assert index.belongs_to(str(new_target), str(src_a))
    assert index.belongs_to(str(old_target), str(src_b))

    # Verify O(N) lookup complexity (not O(N^2)) when a directory contains many mapped symlinks.
    many_out = tmp_path / "many_out"
    many_out.mkdir()
    many_map = {}
    targets = []
    sources = []
    for i in range(32):
        src_i = input_dir / f"s_{i:02d}.png"
        _saved_image(src_i)
        tgt_i = many_out / f"t_{i:02d}.png"
        _saved_image(tgt_i)
        lnk_i = many_out / f"l_{i:02d}.png"
        lnk_i.symlink_to(tgt_i)
        many_map[str(lnk_i)] = str(src_i)
        targets.append(tgt_i)
        sources.append(src_i)
    (many_out / "translation_map.json").write_text(json.dumps(many_map), encoding="utf-8")

    many_index = OutputFileIndex()
    same_path_calls = 0
    real_same_path = output_paths.same_path

    def count_same_path(first: str, second: str) -> bool:
        nonlocal same_path_calls
        same_path_calls += 1
        return real_same_path(first, second)

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "same_path", count_same_path)
        for tgt_i, src_i in zip(targets, sources):
            assert many_index.belongs_to(str(tgt_i), str(src_i))
    # O(N) reverse-index lookup (~2 calls per item: keys_for + belongs_to), far below O(N^2)=1024.
    assert same_path_calls < 160

    # Output directory itself is a symlink: retargeting a mapped link inside the real directory
    # must invalidate the cached OutputOwners even though the directory symlink itself did not change.
    real_out = tmp_path / "real_out"
    real_out.mkdir()
    out_link = tmp_path / "out_link"
    try:
        out_link.symlink_to(real_out, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    dir_old = real_out / "old.png"
    dir_new = real_out / "new.png"
    _saved_image(dir_old)
    _saved_image(dir_new)
    dir_alias = real_out / "alias.png"
    dir_alias.symlink_to(dir_old)
    (real_out / "translation_map.json").write_text(
        json.dumps({str(out_link / "alias.png"): str(src_a)}), encoding="utf-8",
    )
    os.utime(real_out, (past, past))

    dir_index = OutputFileIndex()
    assert not dir_index.belongs_to(str(out_link / "old.png"), str(src_b))
    dir_alias.unlink()
    dir_alias.symlink_to(dir_new)
    assert not dir_index.belongs_to(str(out_link / "new.png"), str(src_b))
    assert dir_index.belongs_to(str(out_link / "new.png"), str(src_a))


def test_valid_output_rejects_image_replaced_during_decode_with_older_mtime(tmp_path, monkeypatch):
    import os

    from manga_translator import output_paths

    target = tmp_path / "page.png"
    _saved_image(target)
    fresh_ns = os.stat(target).st_mtime_ns
    older_ns = fresh_ns - 10_000_000_000  # 10 seconds older than min_mtime_ns

    output_paths._readable_image.cache_clear()
    real_check = output_paths.check_image

    def replace_during_decode(path: str) -> bool:
        Image.new("RGB", (9, 9), "green").save(path)
        os.utime(path, ns=(older_ns, older_ns))
        return real_check(path)

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", replace_during_decode)
        assert not output_paths.valid_output(str(target), min_mtime_ns=fresh_ns)

    # The stale version key must not have been poisoned in _readable_image.
    assert output_paths._readable_image.cache_info().currsize == 0


def test_readable_image_cache_returns_false_when_file_unlinked_during_decode(tmp_path, monkeypatch):
    import os

    from manga_translator import output_paths

    target = tmp_path / "vanish.png"
    _saved_image(target)
    version = output_paths.file_version(os.stat(target))
    output_paths._readable_image.cache_clear()

    def unlink_during_decode(path: str) -> bool:
        os.unlink(path)
        return True

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", unlink_during_decode)
        assert output_paths._readable_image(str(target), version) is False

    assert output_paths._readable_image.cache_info().currsize == 0


def test_valid_output_rejects_image_replaced_during_cache_hit_lookup(tmp_path, monkeypatch):
    import os

    from manga_translator import output_paths

    target = tmp_path / "cached.png"
    _saved_image(target)
    fresh_ns = os.stat(target).st_mtime_ns
    version = output_paths.file_version(os.stat(target))
    output_paths._readable_image.cache_clear()

    # Warm the _readable_image LRU cache with the valid version.
    assert output_paths._readable_image(str(target), version) is True
    assert output_paths._readable_image.cache_info().currsize == 1

    real_cache = output_paths._readable_image

    def replace_on_cache_hit(path: str, ver: tuple[int, ...]) -> bool:
        hit = real_cache(path, ver)
        assert hit is True
        target.write_bytes(b"")  # Truncate file between initial stat and cache-hit return.
        return hit

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "_readable_image", replace_on_cache_hit)
        assert not output_paths.valid_output(str(target), min_mtime_ns=fresh_ns)
