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


@pytest.mark.parametrize("translated", [False, True])
def test_shared_project_export_uses_the_current_page_and_its_own_target(tmp_path, monkeypatch, translated):
    from types import SimpleNamespace

    from desktop_qt_ui.services import workflow_service

    project = tmp_path / "book.json"
    sources = [str(tmp_path / name) for name in ("漫画.png", "漫画.jpg")]
    for source in sources:
        _saved_image(Path(source))
    template = tmp_path / "template.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    monkeypatch.setattr(workflow_service, "get_template_path_from_config", lambda: str(template))
    backend = _translator(
        template=not translated, generate_and_export=translated, save_text=True, save_text_file=str(project),
    )
    export = backend._handle_generate_and_export if translated else backend._handle_template_and_save_text
    resolve = get_translated_txt_path if translated else get_original_txt_path
    targets = [resolve(source, output_format="tr.txt", create_dir=False) for source in sources]
    assert targets[0] != targets[1]
    for index, label in [(0, "A"), (1, "B"), (0, "A2")]:
        region = SimpleNamespace(to_dict=lambda label=label: {"text": label, "translation": "译" + label})
        ctx = Context(image_name=sources[index], text_regions=[region], original_size=(5, 6))
        asyncio.run(export(ctx, _config()))
        assert ctx.output_path == targets[index]
        assert Path(ctx.output_path).read_text(encoding="utf-8") == f"{label}|译{label}"
    assert Path(targets[1]).read_text(encoding="utf-8") == "B|译B"
    assert list(json.loads(project.read_bytes())) == sources


@pytest.mark.parametrize("translated", [False, True])
@pytest.mark.parametrize("custom", [False, True])
def test_local_export_selects_the_matching_page_instead_of_the_first(tmp_path, monkeypatch, translated, custom):
    from desktop_qt_ui.services import workflow_service

    source = str(tmp_path / "page.png")
    _saved_image(Path(source))
    project = tmp_path / "custom.json" if custom else Path(get_json_path(source))
    pages = {
        str(tmp_path / "another" / "page.png"): {"regions": [{"text": "wrong"}]},
        source: {"regions": [{"text": "raw", "translation": "edited"}]},
    }
    project.write_text(json.dumps(pages), encoding="utf-8-sig")
    before = project.read_bytes()
    template = tmp_path / "template.txt"
    template.write_text("<original>|<translated>", encoding="utf-8")
    monkeypatch.setattr(workflow_service, "get_template_path_from_config", lambda: str(template))
    backend = _translator(
        template=not translated, generate_and_export=translated, save_text=True, export_from_local_json=True,
        save_text_file=str(project) if custom else None,
    )
    page, = asyncio.run(backend.translate_batch([(source, _config())]))
    assert page.success and Path(page.output_path).read_text(encoding="utf-8") == "raw|edited"
    assert project.read_bytes() == before


def test_ambiguous_project_export_preserves_the_previous_text(tmp_path):
    from services.workflow_service import generate_translated_text

    project = tmp_path / "shared.json"
    target = tmp_path / "existing.txt"
    target.write_text("keep", encoding="utf-8")
    project.write_text(json.dumps({"a.png": {"regions": []}, "b.png": {"regions": []}}), encoding="utf-8")
    assert generate_translated_text(str(project), output_path=str(target)).startswith("Error")
    assert generate_translated_text(
        str(project), output_path=str(target), source_path=str(tmp_path / "other.png"),
    ).startswith("Error")
    assert target.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("style", ["default", "wrapped", "zero"])
@pytest.mark.parametrize("translated", [False, True])
def test_import_accepts_an_empty_export_only_for_a_page_without_text(tmp_path, monkeypatch, style, translated):
    from services.workflow_service import (
        generate_original_text,
        generate_translated_text,
    )

    from manga_translator.utils.translation_template import _write_default_template

    source = str(tmp_path / "blank.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    project.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
    template = tmp_path / "template.json"
    if style == "default":
        _write_default_template(str(template))
    elif style == "wrapped":
        template.write_text("Header\n<original> => <translated>\nFooter", encoding="utf-8")
    else:
        template.write_text("<original> => <translated>", encoding="utf-8")
    export = generate_translated_text if translated else generate_original_text
    path = get_translated_txt_path(source) if translated else get_original_txt_path(source)
    assert export(str(project), str(template), path) == path
    assert (Path(path).stat().st_size == 0) is (style == "zero")

    translator = _translator(load_text=True)
    monkeypatch.setattr(translator, "_get_default_template_path", lambda: str(template))
    info = dict(_save_info(tmp_path / "out"), overwrite=True)
    page, = asyncio.run(translator.translate_batch([(source, _config())], save_info=info))
    assert page.success and not page.translation_error and page.output_path
    with Image.open(page.output_path) as result:
        assert result.size == (5, 6)

    # A previously valid empty export must not hide newly recognized text.
    _write_history(Path(source), "Recognized text", "Translated text")
    original = project.read_bytes()
    assert translator._preprocess_load_text_mode([(source, _config())])
    assert project.read_bytes() == original


def test_template_override_is_shared_by_export_skip_and_import(tmp_path, monkeypatch):
    from services import workflow_service
    from services.task_audit_service import OutputDirectoryIndex

    from manga_translator.utils.path_manager import find_txt_files

    source = str(tmp_path / "漫画.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    project.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
    template = tmp_path / "模板.txt"
    template.write_text('output_format: tr.txt\nHeader\n<original> => <translated>\nFooter', encoding="utf-8")
    monkeypatch.setenv("MANGA_TEMPLATE_PATH", str(template))
    exported = workflow_service.generate_original_text(
        str(project), workflow_service.get_template_path_from_config(),
    )
    assert exported.endswith("_original.tr.txt")
    assert find_txt_files(source) == (exported, None)
    assert OutputDirectoryIndex().find_existing_output(source, workflow_mode="export_original") == exported
    plan = plan_batch_inputs(
        _translator(template=True, save_text=True), [(source, _config())], _save_info(tmp_path / "out"),
    )
    assert plan.skipped_count == 1

    importer = _translator(load_text=True)
    assert not importer._preprocess_load_text_mode([(source, _config())])
    Path(exported).write_text("Header", encoding="utf-8")
    assert importer._preprocess_load_text_mode([(source, _config())])


@pytest.mark.parametrize("translated", [True, False])
def test_template_override_supplies_both_format_and_body_for_text_artifacts(tmp_path, monkeypatch, translated):
    from services import workflow_service
    from services.task_audit_service import OutputDirectoryIndex

    from manga_translator.output_paths import valid_output

    source = tmp_path / "page.png"
    _saved_image(source)
    _write_history(source, "hello", "world")
    template = tmp_path / "style.txt"
    template.write_text("output_format: png\nHeader\n<original>|<translated>\nFooter", encoding="utf-8")
    monkeypatch.setenv("MANGA_TEMPLATE_PATH", str(template))
    generate = workflow_service.generate_translated_text if translated else workflow_service.generate_original_text
    target = generate(get_json_path(str(source)))
    assert target.endswith(".png")
    assert Path(target).read_text(encoding="utf-8") == "Header\nhello|world\nFooter"
    assert not valid_output(target)  # A text payload cannot validate an image task.
    mode = "export_translation" if translated else "export_original"
    assert OutputDirectoryIndex().find_existing_output(str(source), workflow_mode=mode) == target
    backend = _translator(template=not translated, generate_and_export=translated, save_text=True)
    assert plan_batch_inputs(backend, [(str(source), _config())], _save_info(tmp_path / "out")).skipped_count == 1


def test_bulk_import_selects_the_requested_page_and_counts_returned_errors(tmp_path, monkeypatch):
    from services import workflow_service

    source = str(tmp_path / "B.png")
    other = str(tmp_path / "A.png")
    _saved_image(Path(source))
    project = Path(get_json_path(source))
    pages = {name: {"regions": [{"text": "hello", "translation": "old"}]} for name in [other, source]}
    project.write_text(json.dumps(pages), encoding="utf-8")
    template = tmp_path / "template.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    monkeypatch.setenv("MANGA_TEMPLATE_PATH", str(template))
    edits = Path(get_original_txt_path(source))
    edits.write_text(json.dumps({"hello": "new"}), encoding="utf-8")
    result = workflow_service.smart_update_translations_from_images([source], str(template))
    assert "✓ B.png" in result and "1/1" in result
    saved = json.loads(project.read_bytes())
    assert saved[source]["regions"][0]["translation"] == "new"
    assert saved[other] == pages[other]
    edits.write_text("invalid", encoding="utf-8")
    result = workflow_service.smart_update_translations_from_images([source], str(template))
    assert "✗ B.png" in result and "0/1" in result
    result = workflow_service.batch_update_directory_translations(str(tmp_path), str(template))
    assert "✗ B_translations.json" in result and "0/1" in result
    assert json.loads(project.read_bytes()) == saved


def test_large_import_uses_the_same_resolved_project_as_its_version_check(tmp_path, monkeypatch):
    import os

    from services import workflow_service

    source = tmp_path / "page.png"
    _write_history(source, "one", "old")
    project = Path(get_json_path(str(source)))
    template = tmp_path / "template.txt"
    template.write_text("<original>|<translated>", encoding="utf-8")
    edits = tmp_path / "edits.txt"
    edits.write_text(json.dumps({"one": "new"}), encoding="utf-8")
    reads = []
    monkeypatch.setattr(os.path, "getsize", lambda _: 51 * 1024 * 1024)
    monkeypatch.setattr(workflow_service, "_load_large_json_optimized",
                        lambda path: reads.append(path) or json.loads(Path(path).read_bytes()))
    # Keep a distinct spelling even on Windows installations without symlink privileges.
    alias = os.path.join(str(project.parent), ".", project.name)
    result = workflow_service.safe_update_large_json_from_text(str(edits), alias, str(template))
    assert result.startswith("成功")
    assert reads == [os.path.realpath(project)]


def test_two_empty_text_publications_keep_the_matching_marker(tmp_path, monkeypatch):
    import os
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    from manga_translator.output_paths import valid_output, write_text_export

    output = str(tmp_path / "empty.txt")
    write_text_export(output, "")
    entered, started, release = Event(), Event(), Event()
    replace = os.replace

    def pause_first(staged, destination):
        if destination == output and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return replace(staged, destination)

    def second():
        started.set()
        write_text_export(output, "")

    monkeypatch.setattr(os, "replace", pause_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write_text_export, output, "")
        try:
            assert entered.wait(5)
            later = pool.submit(second)
            assert started.wait(5)
            assert not wait([later], timeout=0.15).done
        finally:
            release.set()
        first.result()
        later.result()
    assert valid_output(output, text_output=True)


@pytest.mark.parametrize("project_state", ["absent", "interrupted", "valid"])
def test_import_text_skip_requires_a_matching_complete_project(tmp_path, project_state):
    from manga_translator.output_paths import pending_project_path

    source = tmp_path / "page.png"
    _saved_image(source)
    output = tmp_path / "out"
    output.mkdir()
    previous = _saved_image(output / source.name)
    if project_state != "absent":
        _write_history(source, "hello", "world")
    if project_state == "interrupted":
        Path(pending_project_path(get_json_path(str(source)))).touch()
    plan = plan_batch_inputs(_translator(load_text=True), [(str(source), _config())], _save_info(output))
    assert plan.skipped_contexts[0].skip_reason == (
        "existing_output" if project_state == "valid" else "existing_output_without_project"
    )
    assert (output / source.name).read_bytes() == previous


def test_coarse_directory_times_do_not_merge_new_siblings(tmp_path, monkeypatch):
    import os

    from manga_translator.utils import path_manager

    # Reproduce a filesystem that does not update directory metadata between writes.
    previous = tmp_path / "old.png"
    _saved_image(previous)
    before = tmp_path.stat()
    stat = os.stat

    def coarse(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == tmp_path:
            return before
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", coarse)
    assert not path_manager._shared_stem(str(previous))
    sources = [tmp_path / name for name in ("漫画-Γ.png", "漫画-Γ.jpg")]
    for source in sources:
        _saved_image(source)
    for get_path in [get_json_path, get_original_txt_path, get_translated_txt_path]:
        outputs = [get_path(str(source), create_dir=False) for source in sources]
        assert outputs[0] != outputs[1]
        assert all(Path(output).parent.name == path_manager.BY_FILENAME_SUBDIR for output in outputs)


def test_legacy_text_restore_respects_an_interrupted_project(tmp_path):
    from services.workflow_service import restore_translation_to_text

    from manga_translator.output_paths import pending_project_path

    source = tmp_path / "page.png"
    _write_history(source, "original", "new")
    project = Path(get_json_path(str(source)))
    previous = project.read_bytes()
    marker = Path(pending_project_path(str(project)))
    marker.write_bytes(previous)
    assert not restore_translation_to_text(str(project))
    assert project.read_bytes() == previous
    marker.rename(marker.with_suffix(".saved"))
    assert restore_translation_to_text(str(project))
    assert json.loads(project.read_bytes())[str(source)]["regions"][0]["text"] == "new"


def test_case_alias_keeps_directory_cache_and_new_input_refreshes_only_its_parent(tmp_path, monkeypatch):
    import os

    from manga_translator.utils import path_manager

    other = tmp_path / "other"
    other.mkdir()
    page = tmp_path / "Page.png"
    _saved_image(page)
    _saved_image(other / "A.png")
    scandir, isfile = os.scandir, os.path.isfile
    scans = []

    def record(path):
        scans.append(Path(path))
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", record)
        patch.setattr(os.path, "normcase", lambda path: str(path))
        patch.setattr(os.path, "samefile", lambda a, b: str(a).casefold() == str(b).casefold())
        patch.setattr(os.path, "isfile", lambda path: str(path) == str(tmp_path / "page.png") or isfile(path))
        patch.setattr(path_manager, "file_version", lambda _: (1,))
        assert not path_manager._shared_stem(str(other / "A.png"))
        for _ in range(5):
            assert not path_manager._shared_stem(str(tmp_path / "page.png"))
        assert scans == [other, tmp_path]
        _saved_image(tmp_path / "page.jpg")
        assert path_manager._shared_stem(str(tmp_path / "page.jpg"))
        assert not path_manager._shared_stem(str(other / "A.png"))
        assert scans == [other, tmp_path, tmp_path]


@pytest.mark.parametrize("state", ["both", "lost-owner", "ambiguous"])
def test_directory_import_uses_project_owners_and_compound_text_extensions(tmp_path, state):
    from services.workflow_service import batch_update_directory_translations

    jpg, png = (str(tmp_path / ("page." + ext)) for ext in ("jpg", "png"))
    template = tmp_path / "template.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    _saved_image(Path(jpg))
    _write_history(Path(jpg), "same", "old jpg")
    primary = Path(get_json_path(jpg))
    jpg_txt = Path(get_original_txt_path(jpg, output_format="tr.txt"))
    jpg_txt.write_text('{"same": "edited jpg"}', encoding="utf-8")
    _saved_image(Path(png))
    if state == "ambiguous":
        data = json.loads(primary.read_bytes())
        data[png] = {"regions": [{"text": "same", "translation": "old png"}]}
        primary.write_text(json.dumps(data), encoding="utf-8")
    else:
        _write_history(Path(png), "same", "old png")
        second = Path(get_json_path(png))
        assert second.parent.name == "by_filename"
        Path(get_original_txt_path(png, output_format="tr.txt")).write_text('{"same": "edited png"}', encoding="utf-8")
    if state == "lost-owner":
        Path(jpg).rename(tmp_path / "moved.jpg")
    previous = primary.read_bytes()
    result = batch_update_directory_translations(str(tmp_path), str(template))
    if state == "both":
        assert "2/2" in result
        assert json.loads(primary.read_bytes())[jpg]["regions"][0]["translation"] == "edited jpg"
    else:
        assert ("0/1" if state == "ambiguous" else "1/2") in result
        assert primary.read_bytes() == previous
    if state != "ambiguous":
        assert json.loads(second.read_bytes())[png]["regions"][0]["translation"] == "edited png"


@pytest.mark.parametrize("original", [False, True])
@pytest.mark.parametrize("blank", [False, True])
def test_web_archive_renders_in_memory_without_desktop_sidecars(tmp_path, original, blank):
    import zipfile

    from manga_translator.utils.translation_template import build_text_export_archive

    template = tmp_path / "template.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    page = {"regions": [] if blank else [{"text": "日本語", "translation": ""}]}
    kind = "original" if original else "translated"
    data = build_text_export_archive(page, str(template), original=original)
    with zipfile.ZipFile(data) as archive:
        assert set(archive.namelist()) == {"translation.json", f"{kind}.tr.txt"}
        assert json.loads(archive.read("translation.json")) == {"temp_image": page}
        expected = "" if blank else "日本語|" + ("日本語" if original else "")
        assert archive.read(f"{kind}.tr.txt").decode() == expected
    assert list(tmp_path.iterdir()) == [template]


def test_directory_import_rejects_a_sidecar_redirected_outside_its_directory(tmp_path):
    from services.workflow_service import batch_update_directory_translations

    source = tmp_path / "page.png"
    _saved_image(source)
    _write_history(source, "same", "old")
    project = Path(get_json_path(str(source)))
    external = tmp_path / "other.json"
    previous = project.read_bytes()
    project.rename(external)
    try:
        project.symlink_to(external)
    except OSError as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")
    template = tmp_path / "template.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    Path(get_original_txt_path(str(source), output_format="tr.txt")).write_text('{"same": "edited"}', encoding="utf-8")
    result = batch_update_directory_translations(str(tmp_path), str(template))
    assert "0/1" in result and project.is_symlink()
    assert external.read_bytes() == previous


@pytest.mark.parametrize("body, expected", [
    ("<original>", "first"),
    ("<original>|<translated>", "first|last"),
    ('{\n    "<original>": "<translated>"\n}', '{\n    "first": "last"\n}'),
])
def test_shared_renderer_preserves_literal_wrapper_without_duplicating_placeholders(tmp_path, body, expected):
    from manga_translator.utils.translation_template import render_page_text

    template = tmp_path / "template.txt"
    template.write_text("output_format: txt\n" + body, encoding="utf-8")
    page = [{"text": "first", "translation": "last"}]
    assert render_page_text(page, str(template), original=False) == ("txt", expected)


@pytest.mark.parametrize("stored", ["current", "legacy", "both"])
def test_legacy_project_prefers_current_template_export_then_falls_back(tmp_path, stored):
    from services.workflow_service import batch_update_directory_translations

    source = tmp_path / "page.png"
    _saved_image(source)
    project = tmp_path / "page_translations.json"
    project.write_text(json.dumps({str(source): {"regions": [{"text": "hello", "translation": "old"}]}}), encoding="utf-8")
    template = tmp_path / "format.txt"
    template.write_text("output_format: tr.txt\n<original>|<translated>", encoding="utf-8")
    if stored != "legacy":
        Path(get_original_txt_path(str(source), output_format="tr.txt")).write_text('{"hello":"new"}', encoding="utf-8")
    if stored != "current":
        project.with_suffix(".txt").write_text('{"hello":"legacy"}', encoding="utf-8")
    assert "1/1" in batch_update_directory_translations(str(tmp_path), str(template))
    expected = "legacy" if stored == "legacy" else "new"
    assert json.loads(project.read_bytes())[str(source)]["regions"][0]["translation"] == expected


def test_rendering_does_not_expand_placeholders_inside_user_text(tmp_path):
    from manga_translator.utils.translation_template import render_page_text

    template = tmp_path / "template.txt"
    template.write_text("output_format: txt\n<original>|<translated>", encoding="utf-8")
    page = [{"text": r"literal <translated> \1", "translation": r"world <original> \2"}]
    for original in (True, False):
        assert render_page_text(page, str(template), original=original) == (
            "txt", r"literal <translated> \1|world <original> \2",
        )
