"""Responsiveness of the desktop folder list during scans and long tasks."""
import _bootstrap  # noqa: F401, I001
from _qt_widgets import managed_widget

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication
from services.file_list_data_service import build_file_catalog_snapshot

from ui.widgets.file_list_view import FileCatalogModel
from ui.widgets.file_workspace import FileWorkspace

_QT_APP = QApplication.instance() or QApplication([])


def _save_dummy_image(path: Path, color: str = "white") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (12, 12), color).save(path)
    return str(path)


def test_dropped_folders_appear_before_scan_and_ignore_superseded_results(request, tmp_path):
    from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PyQt6.QtGui import QDropEvent
    from ui.main_window import MainWindow

    workspace = managed_widget(request, FileWorkspace())
    first, second = [str(tmp_path / name) for name in ("卷 1", "卷 2")]
    pages = [_save_dummy_image(Path(folder) / "01.png") for folder in (first, second)]
    requests = []
    logic = SimpleNamespace(source_files=[], source_folders=[], excluded_files=set(), excluded_subfolders=set())
    window = SimpleNamespace(
        app_logic=logic, main_view=SimpleNamespace(file_list=workspace),
        file_list_data_service=SimpleNamespace(request_snapshot=lambda _, paths, *_a: requests.append(paths) or len(requests)),
        _current_catalog_output_options=dict, _file_catalog_snapshot=workspace.catalog_model.snapshot,
        _pending_task_failure_markers={}, _archive_results={}, _pending_editor_open=None, editor_view=None,
    )

    def add_folders(paths):
        logic.source_files.extend(paths)
        logic.source_folders.extend(paths)
        MainWindow._request_main_file_snapshot(window)

    workspace.files_dropped.connect(add_folders)
    for folder in (first, second):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(folder)])
        drop = QDropEvent(QPointF(), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        workspace.stack.currentWidget().dropEvent(drop)
        assert drop.isAccepted()

    model = workspace.view.model()
    assert workspace.stack.currentWidget() is workspace.view
    assert model.rowCount() == 2
    assert "卷 1" in model.index(0, 0).data() and "卷 2" in model.index(1, 0).data()
    assert not workspace.catalog_model.snapshot.files
    MainWindow._on_main_catalog_loading(window, "main", 1)
    MainWindow._on_main_catalog_ready(window, "main", 1, build_file_catalog_snapshot(requests[0]))
    assert model.rowCount() == 2 and window._main_catalog_loading
    MainWindow._on_main_catalog_ready(window, "main", 2, build_file_catalog_snapshot(requests[1]))
    assert not window._main_catalog_loading
    assert workspace.catalog_model.image_paths() == tuple(pages)
    assert workspace.catalog_model.item_for_path(first).file_count == 1
    assert model.rowCount() == 2


def test_parent_folder_shows_subfolders_before_page_checks_and_keeps_expansion(request, tmp_path):
    from ui.main_window import MainWindow

    workspace = managed_widget(request, FileWorkspace())
    root = tmp_path / "book"
    chapters = [str(root / f"ch{i}") for i in range(1, 15)]
    for chapter in chapters:
        _save_dummy_image(Path(chapter) / "page.jpg")
    workspace.set_loading(keep_items=True, folders=(str(root),))
    window = SimpleNamespace(
        main_view=SimpleNamespace(file_list=workspace),
        _main_catalog_generation=2, _main_catalog_loading=True,
    )
    model = workspace.view.model()
    model.toggle_folder(str(root))
    previews = []

    def preview(folders):
        MainWindow._on_main_folders_ready(window, "main", 1, folders)
        assert model.rowCount() == 1
        MainWindow._on_main_folders_ready(window, "main", 2, folders)
        previews.append(tuple(workspace.catalog_model.visible_paths(model.expanded)))
        assert not workspace.catalog_model.image_paths()

    scan = build_file_catalog_snapshot([str(root)], on_folders=preview)
    assert previews == [(str(root), *chapters)]
    workspace.set_snapshot(scan)
    assert model.rowCount() == 15
    assert workspace.catalog_model.item_for_path(str(root)).file_count == 14
    assert len(workspace.catalog_model.image_paths()) == 14


def test_another_drop_keeps_expanded_chapters_during_a_scan(tmp_path, request):
    workspace = managed_widget(request, FileWorkspace())
    root, extra = tmp_path / "book", tmp_path / "more"
    chapter = root / "chapter"
    page = _save_dummy_image(chapter / "page.jpg")
    _save_dummy_image(extra / "extra.jpg")
    workspace.set_loading(keep_items=True, folders=(str(root),))
    view = workspace.view.model()
    view.toggle_folder(str(root))
    build_file_catalog_snapshot([str(root)], on_folders=workspace.catalog_model.show_scanning_folders)
    view.toggle_folder(str(chapter))
    roots = (str(root), str(extra))
    workspace.set_loading(keep_items=True, folders=roots)
    assert view.index_for_path(str(chapter)).isValid()
    assert view.index_for_path(str(extra)).isValid()
    workspace.set_snapshot(build_file_catalog_snapshot(roots))
    assert view.index_for_path(page).isValid()


def test_removing_one_scanning_subfolder_keeps_its_siblings(tmp_path, request):
    workspace = managed_widget(request, FileWorkspace())
    root = tmp_path / "book"
    for chapter in ("a", "b"):
        _save_dummy_image(root / chapter / "page.jpg")
    build_file_catalog_snapshot([str(root)], on_folders=workspace.catalog_model.show_scanning_folders)
    workspace.remove_file(str(root / "a"))
    assert workspace.catalog_model.item_for_path(str(root / "a")) is None
    assert workspace.catalog_model.item_for_path(str(root / "b")) is not None


def test_dropping_a_parent_does_not_duplicate_an_already_loaded_subfolder(tmp_path, request):
    workspace = managed_widget(request, FileWorkspace())
    root = tmp_path / "book"
    child = root / "chapter"
    page = _save_dummy_image(child / "page.jpg")
    other = root / "another"
    _save_dummy_image(other / "page.jpg")
    workspace.set_snapshot(build_file_catalog_snapshot([str(child)]))
    model = workspace.catalog_model
    view = workspace.view.model()
    view.toggle_folder(str(child))
    workspace.set_loading(keep_items=True, folders=(str(root),))
    view.toggle_folder(str(root))
    scan = build_file_catalog_snapshot([str(root)], on_folders=model.show_scanning_folders)
    paths = list(model.visible_paths(view.expanded))
    assert paths.count(str(child)) == 1
    assert page in paths and str(other) in paths
    assert model.item_for_path(str(child)).file_count == 1
    workspace.set_snapshot(scan)
    assert list(model.visible_paths(view.expanded)).count(page) == 1


@pytest.mark.parametrize("source_changed", [False, True])
def test_start_during_scan_replays_only_current_success_and_hides_old_outputs(tmp_path, source_changed):
    from manga_translator.output_paths import OutputLayout, valid_output

    folder, out = tmp_path / "book", tmp_path / "out"
    pages = [_save_dummy_image(folder / name) for name in ("1.png", "2.png")]
    _save_dummy_image(out / "book" / "2.png")
    layout = OutputLayout.from_sources(dict.fromkeys(pages, str(folder)))
    for page in pages:
        layout.capture_source(page)
    model = FileCatalogModel()
    model.prepare_for_task_run(pages, overwrite=True, output_layout=layout)
    if source_changed:
        Image.new("RGB", (24, 12)).save(pages[0])
    scan = build_file_catalog_snapshot([str(folder)], output_folder=str(out))
    saved = _save_dummy_image(out / "book" / "1.png")
    assert valid_output(saved, layout=layout)
    model.mark_file_translated(pages[0], output_path=saved)
    assert not model.image_paths()
    model.set_snapshot(scan)
    assert not model.item_for_path(pages[1]).is_translated
    assert model.item_for_path(pages[0]).is_translated is not source_changed
    assert model.item_for_path(str(folder)).translated_count == int(not source_changed)
    model.finish_task_run()
    assert model.item_for_path(pages[1]).is_translated


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("mode", ["normal", "export_original", "export_translation"])
def test_early_save_is_visible_after_the_pending_scan_even_if_stopped(tmp_path, request, mode, cancel):
    from manga_translator.output_paths import (
        OutputLayout,
        valid_output,
        write_text_export,
    )

    workspace = managed_widget(request, FileWorkspace())
    source = _save_dummy_image(tmp_path / "book" / "a.png")
    out = tmp_path / "output"
    layout = OutputLayout.from_sources({source: None})
    layout.capture_source(source)
    scan = build_file_catalog_snapshot([source], generation=3, output_folder=str(out), workflow_mode=mode)
    workspace.prepare_for_task_run([source], overwrite=True, output_layout=layout, workflow_mode=mode)
    if mode == "normal":
        output = _save_dummy_image(out / "a.png")
        assert valid_output(output, layout=layout)
    else:
        out.mkdir()
        output = str(out / "empty.txt")
        Path(output).touch()
        assert not workspace.mark_file_translated(source, output_path=output)
        write_text_export(output, "")
    assert workspace.mark_file_translated(source, output_path=output)
    if cancel:
        workspace.catalog_model.finish_task_run(scan_generation=3)
    workspace.set_snapshot(scan)
    assert workspace.catalog_model.item_for_path(source).is_translated
    assert workspace.catalog_model.snapshot.roots[0].output_path == output


def test_early_save_is_not_replayed_after_a_change_of_output_context(tmp_path):
    from manga_translator.output_paths import OutputLayout, valid_output

    model = FileCatalogModel()
    source = _save_dummy_image(tmp_path / "a.png")
    layout = OutputLayout.from_sources({source: None})
    layout.capture_source(source)
    other = build_file_catalog_snapshot([source], generation=4, output_folder=str(tmp_path / "other"))
    model.prepare_for_task_run([source], output_layout=layout)
    output = _save_dummy_image(tmp_path / "old" / "a.png")
    assert valid_output(output, layout=layout)
    assert model.mark_file_translated(source, output_path=output)
    model.finish_task_run(scan_generation=3)
    model.set_snapshot(other)
    assert not model.item_for_path(source).is_translated


@pytest.mark.parametrize("replace", [True, False])
def test_output_changed_while_queued_does_not_clear_pending_overwrite(tmp_path, replace):
    from services.task_audit_service import TaskOutputPoller

    source = _save_dummy_image(tmp_path / "a.png")
    out = tmp_path / "out"
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source]))
    model.prepare_for_task_run([source], overwrite=True)
    old = Path(_save_dummy_image(out / "a.png"))
    checked = TaskOutputPoller({"files": [source], "output_folder": str(out)}).scan_next()
    assert list(checked) == [source]
    mtime = old.stat().st_mtime_ns
    old.rename(out / "other.png")
    if replace:
        _save_dummy_image(old, "red")
        os.utime(old, ns=(mtime, mtime))
    assert not model.sync_output_paths(checked)
    assert model.item_for_path(source).task_status == "pending"


@pytest.mark.parametrize("mode", ["export_original", "export_translation", "translate_json_only"])
def test_export_replaced_during_validation_is_not_counted(tmp_path, mode, monkeypatch):
    import json

    from services.task_audit_service import (
        OutputDirectoryIndex,
        TaskOutputPoller,
        resolve_expected_output_path,
    )

    source = _save_dummy_image(tmp_path / "a.png")
    dest = Path(resolve_expected_output_path(source, workflow_mode=mode))
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({source: {"regions": []}}) if mode == "translate_json_only" else "text"
    dest.write_text(text, encoding="utf-8")
    validate = OutputDirectoryIndex.valid_reported_output

    def truncate_after_validation(*args, **kwargs):
        assert validate(*args, **kwargs)
        dest.write_bytes(b"")
        return True

    monkeypatch.setattr(OutputDirectoryIndex, "valid_reported_output", truncate_after_validation)
    poller = TaskOutputPoller({"files": [source], "workflow_mode": mode, "overwrite": False})
    assert not poller.scan_next()


@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("stop", [True, False])
@pytest.mark.parametrize("replace", [True, False])
def test_snapshot_never_replays_a_vanished_or_replaced_save(tmp_path, loaded, stop, replace):
    from manga_translator.output_paths import OutputLayout, valid_output

    folder = tmp_path / "chapter"
    source = _save_dummy_image(folder / "page.png")
    layout = OutputLayout.from_sources({source: str(folder)})
    layout.capture_source(source)
    model = FileCatalogModel()
    if loaded:
        model.set_snapshot(build_file_catalog_snapshot([str(folder)]))
    scan = build_file_catalog_snapshot([str(folder)], generation=4, output_folder=str(tmp_path / "out"))
    model.prepare_for_task_run([source], output_layout=layout, overwrite=True)
    target = Path(_save_dummy_image(tmp_path / "out" / folder.name / "page.png"))
    assert valid_output(str(target), layout=layout)
    assert model.mark_file_translated(source, output_path=str(target))
    stamp = target.stat().st_mtime_ns
    target.rename(target.with_name("old.png"))
    if replace:
        _save_dummy_image(target)
        os.utime(target, ns=(stamp, stamp))
    if stop:
        model.finish_task_run(scan_generation=4)
    model.set_snapshot(scan)
    assert not model.item_for_path(source).is_translated
    assert model.snapshot.roots[0].translated_count == 0


def test_stale_completion_cannot_restore_an_old_snapshot_of_the_same_target(tmp_path):
    folder, out = tmp_path / "chapter", tmp_path / "out"
    source = _save_dummy_image(folder / "page.png")
    target = Path(_save_dummy_image(out / folder.name / "page.png"))
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([str(folder)]))
    model.prepare_for_task_run([source], overwrite=True)
    scan = build_file_catalog_snapshot([str(folder)], generation=3, output_folder=str(out))
    assert scan.roots[0].translated_count == 1
    _save_dummy_image(target, "blue")
    assert model.mark_file_translated(source, output_path=str(target))
    target.rename(out / "elsewhere.png")
    model.finish_task_run(scan_generation=3)
    model.set_snapshot(scan)
    assert not model.item_for_path(source).is_translated
    assert model.snapshot.roots[0].translated_count == 0
    assert model.snapshot.roots[0].children[0].output_path is None


@pytest.mark.parametrize("mode", ["export_original", "translate_json_only"])
def test_invalidated_export_marker_cannot_promote_queued_results(tmp_path, mode):
    import json

    from services.task_audit_service import (
        TaskOutputPoller,
        resolve_expected_output_path,
    )

    from manga_translator.output_paths import pending_project_path, write_text_export

    source = _save_dummy_image(tmp_path / "a.png")
    dest = Path(resolve_expected_output_path(source, workflow_mode=mode))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if mode == "export_original":
        write_text_export(str(dest), "")
    else:
        dest.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source], workflow_mode=mode))
    model.prepare_for_task_run([source], overwrite=True, workflow_mode=mode)
    poller = TaskOutputPoller({"files": [source], "workflow_mode": mode, "overwrite": False})
    hits = poller.scan_next()
    assert list(hits) == [source]
    if mode == "export_original":
        marker = dest.with_name("." + dest.name + ".mt-empty")
        marker.rename(marker.with_suffix(".moved"))
    else:
        Path(pending_project_path(str(dest))).write_bytes(b"")
    assert not model.sync_output_paths(hits)
    assert not model.item_for_path(source).is_translated


@pytest.mark.parametrize("polled", [True, False])
def test_thumbnail_uses_original_if_verified_file_is_replaced_before_reading(tmp_path, monkeypatch, polled):
    from concurrent.futures import Future

    from services.task_audit_service import TaskOutputPoller
    from ui.widgets import file_list_view

    source = _save_dummy_image(tmp_path / "a.png", "white")
    out = tmp_path / "out"
    dest = Path(_save_dummy_image(out / "a.png", "red"))
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source], output_folder=None if polled else str(out)))
    poller = TaskOutputPoller({"files": [source], "output_folder": str(out), "overwrite": False})
    if polled:
        assert model.sync_output_paths(poller.scan_next()) == (source,)
    item = model.item_for_path(source)
    previous = item.thumbnail_key
    jobs = []

    def queue(worker, *args):
        jobs.append((worker, args))
        return Future()

    monkeypatch.setattr(file_list_view, "_thumbnail_executor", SimpleNamespace(submit=queue))
    view = SimpleNamespace(
        _thumbnail_size=40, _thumbnail_cache={}, _thumbnail_pending=set(), _view_generation=1,
        _thumbnail_bridge=model, catalog_model=model,
    )
    file_list_view.FileListView._request_thumbnail(view, model.index(0, 0))
    worker, args = jobs.pop()
    stamp = dest.stat().st_mtime_ns
    dest.rename(out / "first.png")
    _save_dummy_image(dest, "blue")
    os.utime(dest, ns=(stamp, stamp))
    _, preview = worker(*args)
    assert preview.pixelColor(0, 0).name() == "#ffffff"
    assert model.sync_output_paths(poller.scan_next()) == (source,)
    assert item.thumbnail_key != previous


def test_replaced_image_between_validation_and_stat_is_not_counted(tmp_path, monkeypatch):
    from services.task_audit_service import OutputDirectoryIndex, TaskOutputPoller

    source = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    target = Path(_save_dummy_image(out / "page.png"))
    find = OutputDirectoryIndex.find

    def replace_after_check(index, path, **kwargs):
        found = find(index, path, **kwargs)
        assert found == str(target)
        target.write_bytes(b"broken")
        return found

    monkeypatch.setattr(OutputDirectoryIndex, "find", replace_after_check)
    poller = TaskOutputPoller({"files": [source], "output_folder": str(out), "overwrite": False})
    assert not poller.scan_next()
    _save_dummy_image(target)
    assert not build_file_catalog_snapshot([source], output_folder=str(out)).roots[0].translated_count


def test_catalog_skips_missing_sidecars_but_never_bypasses_a_pending_project(tmp_path, monkeypatch):
    from manga_translator.utils.path_manager import get_json_path, get_legacy_json_path

    book = tmp_path / "book"
    pages = [_save_dummy_image(book / str(i) / "01.png") for i in range(14)]
    resolved = []
    realpath = os.path.realpath

    def record(path, *args, **kwargs):
        if str(path).endswith("_translations.json"):
            resolved.append(path)
        return realpath(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", record)
        scan = build_file_catalog_snapshot([str(book)])
    assert len(scan.image_files) == 14 and not scan.json_by_file
    assert not resolved

    project = get_json_path(pages[0])
    legacy = get_legacy_json_path(pages[0])
    Path(legacy).write_text("{}", encoding="utf-8")
    assert build_file_catalog_snapshot([pages[0]]).json_by_file == {pages[0]: legacy}
    Path(project + ".mt-pending").write_bytes(b"pending")
    assert not build_file_catalog_snapshot([pages[0]]).json_by_file


def test_background_output_checks_rotate_and_restat_only_new_results(tmp_path, monkeypatch):
    from services.task_audit_service import TaskOutputPoller

    folder, out = tmp_path / "volume", tmp_path / "out"
    pages = [_save_dummy_image(folder / f"{i}.png") for i in range(3)]
    outputs = [_save_dummy_image(out / "volume" / f"{i}.png") for i in range(3)]
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([str(folder)]))
    poller = TaskOutputPoller({
        "task_id": 42, "files": pages, "file_to_folder_map": dict.fromkeys(pages, str(folder)),
        "output_folder": str(out), "overwrite": False,
    }, chunk_size=2)
    first = poller.scan_next()
    assert list(first) == pages[:2]
    second = poller.scan_next()
    assert list(second) == pages[2:]
    assert list(poller.scan_next()) == pages[:2]
    newer = _save_dummy_image(tmp_path / "new" / "0.png")
    assert model.mark_file_translated(pages[0], output_path=newer)
    model.mark_file_failed(pages[1], error_message="save failed")
    observed = []
    stat = os.stat

    def record(path, *args, **kwargs):
        if path in outputs:
            observed.append(path)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", record)
        assert not model.sync_output_paths(first)
        assert model.sync_output_paths(second) == (pages[2],)
        assert not model.sync_output_paths(second)
    assert observed == [outputs[2]]
    assert model.item_for_path(pages[0]).output_path == newer
    assert model.item_for_path(pages[1]).failed
    assert model.item_for_path(pages[2]).output_path == outputs[2]
    assert model.snapshot.roots[0].translated_count == 2
    poller.cancel()
    assert not poller.scan_next()


def test_late_background_result_cannot_restore_an_output_removed_before_rescan(tmp_path):
    from services.task_audit_service import TaskOutputPoller

    page = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    output = _save_dummy_image(out / "page.png")
    poller = TaskOutputPoller({"files": [page], "output_folder": str(out), "overwrite": False})
    before = poller.scan_next()
    assert page in before
    Path(output).rename(out / "removed.png")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([page], output_folder=str(out)))
    assert not model.sync_output_paths(before)
    assert not model.item_for_path(page).is_translated


def test_scrolling_past_thumbnail_capacity_releases_old_pixmaps(tmp_path):
    from PyQt6.QtGui import QPixmap
    from ui.widgets.file_list_view import THUMBNAIL_ROLE, FileListView

    pages = [_save_dummy_image(tmp_path / f"{i}.png") for i in range(FileListView._THUMBNAIL_CACHE_SIZE + 1)]
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([str(tmp_path)]))
    for path in pages:
        assert model.set_thumbnail(path, QPixmap(10, 10))
    assert model.index_for_path(pages[0]).data(THUMBNAIL_ROLE) is None
    assert model.index_for_path(pages[-1]).data(THUMBNAIL_ROLE) is not None
    assert model.set_thumbnail(pages[0], QPixmap(12, 12))
    assert model.index_for_path(pages[0]).data(THUMBNAIL_ROLE).width() == 12


def test_collapsed_folder_counts_updates_without_loading_hidden_thumbnails(tmp_path, request, monkeypatch):
    from ui.widgets import file_list_view

    folder = tmp_path / "vol"
    files = [_save_dummy_image(folder / f"{i}.png") for i in range(3)]
    outputs = [_save_dummy_image(tmp_path / "out" / f"{i}.png") for i in range(3)]
    workspace = managed_widget(request, FileWorkspace())
    workspace.set_snapshot(build_file_catalog_snapshot([str(folder)]))
    workspace.resize(720, 400)
    workspace.show()
    submitted = []
    executor = SimpleNamespace(submit=lambda _, path, *_a: submitted.append(path) or SimpleNamespace(
        add_done_callback=lambda _cb: None
    ))
    monkeypatch.setattr(file_list_view, "_thumbnail_executor", executor)
    workspace.mark_file_translated(files[0], output_path=outputs[0])
    workspace.sync_output_paths(dict(zip(files[1:], outputs[1:])))
    assert workspace.catalog_model.item_for_path(str(folder)).translated_count == 3
    assert not submitted
    workspace.view.workspace_model.toggle_folder(str(folder))
    workspace.view._load_thumbnails()
    assert set(submitted) == set(files)


def test_parallel_image_prefetch_and_expanded_lru_cache_avoid_redecoding(tmp_path, monkeypatch):
    import threading

    from manga_translator import output_paths

    assert output_paths._readable_image.cache_info().maxsize == 65536
    assert output_paths._readable_header.cache_info().maxsize == 131072
    folder, out = tmp_path / "book", tmp_path / "out"
    for i in range(6):
        _save_dummy_image(folder / f"{i:02d}.png")
    outputs = [_save_dummy_image(out / "book" / f"{i:02d}.png", "green") for i in range(5)]
    corrupt = out / "book" / "05.png"
    corrupt.write_bytes(b"not a valid png")

    # 1. Execution/prefetch path still decodes in parallel via check_image and caches results.
    output_paths._readable_image.cache_clear()
    real_check = output_paths.check_image
    active = 0
    peak = 0
    calls: dict[str, int] = {}
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=2.0)

    def tracked_check(path: str) -> bool:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            calls[path] = calls.get(path, 0) + 1
        try:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return real_check(path)
        finally:
            with lock:
                active -= 1

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", tracked_check)
        output_paths.prefetch_readable_images([*outputs, str(corrupt)])
        assert all(output_paths.valid_output(p) for p in outputs)
        assert not output_paths.valid_output(str(corrupt))

    assert peak >= 2
    assert set(calls) == {*outputs, str(corrupt)}
    assert all(count == 1 for count in calls.values())

    # 2. UI catalog preview uses fast header validation (no full pixel decode), rejects corrupt
    #    files, caches across rescans, and respects prior strict check_image failures.
    output_paths._readable_image.cache_clear()
    output_paths._readable_header.cache_clear()
    header_calls: dict[str, int] = {}
    real_header = output_paths.check_image_header

    def tracked_header(path: str) -> bool:
        header_calls[path] = header_calls.get(path, 0) + 1
        return real_header(path)

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", lambda _: pytest.fail("catalog preview should not full-decode"))
        patch.setattr(output_paths, "check_image_header", tracked_header)
        first = build_file_catalog_snapshot([str(folder)], output_folder=str(out))
        second = build_file_catalog_snapshot([str(folder)], output_folder=str(out))

    assert first.roots[0].translated_count == 5
    assert second.roots[0].translated_count == 5
    assert set(header_calls) == {*outputs, str(corrupt)}
    assert all(count == 1 for count in header_calls.values())

    # If a strict check_image previously marked a file corrupt (e.g. valid header + corrupt IDAT),
    # UI catalog preview must immediately respect that cached strict False result.
    bad_stream = out / "book" / "00.png"
    version = output_paths.file_version(os.stat(bad_stream))
    output_paths._readable_header.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", lambda _: False)
        assert output_paths._readable_image(str(bad_stream), version) is False
    snap_after_strict_fail = build_file_catalog_snapshot([str(folder)], output_folder=str(out))
    assert snap_after_strict_fail.roots[0].translated_count == 4
    output_paths._readable_image.cache_clear()


def test_prefetch_does_not_cache_transient_io_errors_and_respects_cancel(tmp_path, monkeypatch):
    import threading

    from manga_translator import output_paths

    paths = [_save_dummy_image(tmp_path / f"{i}.png") for i in range(4)]
    output_paths._readable_image.cache_clear()

    # Pre-cancelled event must not decode anything.
    cancelled = threading.Event()
    cancelled.set()
    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", lambda _: pytest.fail("should not decode when cancelled"))
        output_paths.prefetch_readable_images(paths, cancel_event=cancelled)

    # Transient PermissionError during prefetch must not be cached as False.
    attempts = 0
    real_check = output_paths.check_image

    def deny_first(path: str) -> bool:
        nonlocal attempts
        if path == paths[0] and attempts == 0:
            attempts += 1
            raise PermissionError("file temporarily locked")
        return real_check(path)

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", deny_first)
        output_paths.prefetch_readable_images(paths[:2])
        assert output_paths.valid_output(paths[0])
        assert output_paths.valid_output(paths[1])


def test_snapshot_index_skips_missing_output_dir_stats_but_preserves_search_only_dirs(tmp_path, monkeypatch):
    from manga_translator.output_paths import OutputFileIndex

    folder = tmp_path / "vol"
    pages = [_save_dummy_image(folder / f"{i:02d}.png") for i in range(10)]
    missing_out = tmp_path / "missing_out"

    # Missing output directory must not stat per-file expected outputs or translation_map.json.
    stat_calls: list[str] = []
    real_stat = os.stat

    def record_stat(path, *args, **kwargs):
        if str(missing_out) in str(path):
            stat_calls.append(str(path))
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", record_stat)
        snap = build_file_catalog_snapshot([str(folder)], output_folder=str(missing_out))
    assert snap.roots[0].file_count == 10 and snap.roots[0].translated_count == 0
    # Only the single cached directory samefile check may touch the missing output directory;
    # zero per-file expected output or translation_map.json stats should occur.
    assert len(stat_calls) <= 1
    assert not any(p.endswith((".png", "translation_map.json")) for p in stat_calls)

    # Search-only (PermissionError on scandir) directory must still fall back to exact lookup.
    out = tmp_path / "secret_out"
    target = _save_dummy_image(out / "vol" / "00.png", "blue")
    real_scandir = os.scandir

    def deny_output_scandir(path):
        if Path(path) == out / "vol":
            raise PermissionError("directory is search-only")
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_output_scandir)
        snap_secret = build_file_catalog_snapshot([str(folder)], output_folder=str(out))
    assert snap_secret.roots[0].translated_count == 1
    assert snap_secret.roots[0].children[0].output_path == target

    # Cached candidate lookup skips translation_map.json stats when directory scan saw none,
    # while final output acceptance re-checks translation_map.json so concurrent ownership
    # changes cannot attribute another source's image to this page.
    present_out = tmp_path / "present_out"
    present_targets = [_save_dummy_image(present_out / f"{i}.png") for i in range(5)]
    map_stats: list[str] = []

    def record_map_stat(path, *args, **kwargs):
        if str(path).endswith("translation_map.json"):
            map_stats.append(str(path))
        return real_stat(path, *args, **kwargs)

    index = OutputFileIndex(snapshot_cache=True)
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", record_map_stat)
        for src, dst in zip(pages, present_targets):
            assert index.candidate_image_for_find(dst, source=src) == dst
    assert not map_stats

    # Mid-scan creation of translation_map.json assigning an output to another page
    # must be detected on final find() acceptance even after negative caching.
    foreign_source = _save_dummy_image(tmp_path / "other" / "0.png")
    (present_out / "translation_map.json").write_text(
        __import__("json").dumps({present_targets[0]: foreign_source}),
        encoding="utf-8",
    )
    assert index.find(present_targets[0], source=pages[0]) is None
    assert index.find(present_targets[0], source=foreign_source) == present_targets[0]
    assert index.find(present_targets[1], source=pages[1]) == present_targets[1]

    # Conversely, if a cached foreign map entry is later updated to our page, find()
    # must not reject it early from stale cache before checking the fresh map version.
    (present_out / "translation_map.json").write_text(
        __import__("json").dumps({present_targets[0]: pages[0]}),
        encoding="utf-8",
    )
    assert index.find(present_targets[0], source=pages[0]) == present_targets[0]


def test_prefetch_serializes_oversized_images_and_respects_memory_budget(tmp_path, monkeypatch):
    import threading
    import time

    from manga_translator import output_paths

    # Four 100x100 RGB images => ~40,000 bytes each when decoded.
    images = []
    for i in range(4):
        path = tmp_path / f"big_{i}.png"
        Image.new("RGB", (100, 100), "white").save(path)
        images.append(str(path))

    # Oversized images (> max_parallel_image_bytes) are skipped from parallel prefetch.
    output_paths._readable_image.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", lambda _: pytest.fail("oversized image should not prefetch in parallel"))
        output_paths.prefetch_readable_images(images, max_parallel_image_bytes=1024)

    # Under a tight memory budget (allowing at most 2 images concurrently), peak concurrency <= 2.
    output_paths._readable_image.cache_clear()
    active = 0
    peak = 0
    lock = threading.Lock()
    real_check = output_paths.check_image

    def slow_check(path: str) -> bool:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.03)
            return real_check(path)
        finally:
            with lock:
                active -= 1

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", slow_check)
        output_paths.prefetch_readable_images(
            images,
            max_workers=4,
            memory_budget_bytes=85_000,
            max_parallel_image_bytes=100_000,
        )
    assert 1 <= peak <= 2


def test_folder_json_precheck_skips_clean_folders_and_handles_by_filename_and_permission_denied(tmp_path, monkeypatch):
    import json

    from services import file_list_data_service

    clean = tmp_path / "clean"
    for i in range(6):
        _save_dummy_image(clean / f"{i}.png")

    with monkeypatch.context() as patch:
        patch.setattr(
            file_list_data_service,
            "json_path_candidates",
            lambda _: pytest.fail("clean folder should skip json_path_candidates"),
        )
        snap_clean = build_file_catalog_snapshot([str(clean)])
    assert snap_clean.roots[0].file_count == 6 and not snap_clean.json_by_file

    # Folder with by_filename sidecar JSON must still be discovered.
    nested = tmp_path / "nested"
    p_jpg = _save_dummy_image(nested / "page.jpg")
    p_png = _save_dummy_image(nested / "page.png")
    by_fn_dir = nested / "manga_translator_work" / "json" / "by_filename"
    by_fn_dir.mkdir(parents=True)
    sidecar = by_fn_dir / "page.jpg_translations.json"
    sidecar.write_text(json.dumps({p_jpg: {"regions": []}}), encoding="utf-8")
    snap_nested = build_file_catalog_snapshot([str(nested)])
    assert snap_nested.json_by_file.get(p_jpg) == str(sidecar)
    assert p_png not in snap_nested.json_by_file

    # Unlistable manga_translator_work/json (PermissionError) must fall back safely.
    real_scandir = os.scandir

    def deny_json_dir(path):
        if Path(path) == nested / "manga_translator_work" / "json":
            raise PermissionError("json dir unreadable")
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_json_dir)
        snap_denied = build_file_catalog_snapshot([str(nested)])
    assert snap_denied.json_by_file.get(p_jpg) == str(sidecar)


def test_two_phase_preliminary_snapshot_and_thumbnail_retention(tmp_path, request, monkeypatch):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QImage, QPainter, QPixmap
    from PyQt6.QtWidgets import QStyleOptionViewItem
    from ui.main_window import MainWindow
    from ui.widgets.file_list_view import THUMBNAIL_ROLE

    from manga_translator import output_paths

    folder, out = tmp_path / "vol", tmp_path / "out"
    p_translated = _save_dummy_image(folder / "01.png", "white")
    p_untranslated = _save_dummy_image(folder / "02.png", "white")
    out_translated = _save_dummy_image(out / "vol" / "01.png", "green")
    output_paths._readable_image.cache_clear()
    output_paths._readable_header.cache_clear()

    workspace = managed_widget(request, FileWorkspace())
    window = SimpleNamespace(
        main_view=SimpleNamespace(file_list=workspace),
        _main_catalog_generation=7,
        _main_catalog_loading=True,
        _file_catalog_snapshot=workspace.catalog_model.snapshot,
        _archive_results={},
        _pending_task_failure_markers={},
        _pending_editor_open=None,
        editor_view=None,
        logger=SimpleNamespace(warning=lambda *_: None),
    )

    events: list[str] = []
    prelim_snapshots = []
    real_header = output_paths.check_image_header

    def record_header_check(path: str) -> bool:
        events.append("header_check")
        return real_header(path)

    def on_prelim(snap):
        events.append("prelim")
        prelim_snapshots.append(snap)
        # Stale generation must be ignored.
        MainWindow._on_main_preliminary_ready(window, "main", 6, snap)
        assert not workspace.catalog_model.image_paths()
        MainWindow._on_main_preliminary_ready(window, "main", 7, snap)

    with monkeypatch.context() as patch:
        patch.setattr(output_paths, "check_image", lambda _: pytest.fail("catalog preview should not full-decode"))
        patch.setattr(output_paths, "check_image_header", record_header_check)
        final_snap = build_file_catalog_snapshot(
            [str(folder)], generation=7, output_folder=str(out), on_preliminary=on_prelim,
        )

    # Preliminary snapshot arrived BEFORE any output header verification.
    assert events[0] == "prelim" and "header_check" in events
    assert len(prelim_snapshots) == 1
    prelim = prelim_snapshots[0]
    assert prelim.output_verified is False
    assert prelim.roots[0].file_count == 2
    assert prelim.roots[0].translated_count == 0
    assert workspace.catalog_model.item_for_path(p_translated).is_translated is False
    assert workspace.catalog_model.item_for_path(str(folder)).outputs_checking is True
    assert window._main_catalog_loading is True

    # Paint preliminary folder row cleanly while outputs_checking is active.
    canvas = QImage(600, 44, QImage.Format.Format_ARGB32)
    painter = QPainter(canvas)
    try:
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 600, 44)
        opt.font = workspace.view.font()
        workspace.view._delegate.paint(painter, opt, workspace.view.workspace_model.index(0, 0))
    finally:
        painter.end()

    # Populate Phase 1 thumbnails for both files.
    pix_keep = QPixmap(16, 16)
    pix_replace = QPixmap(18, 18)
    assert workspace.catalog_model.set_thumbnail(p_untranslated, pix_keep)
    assert workspace.catalog_model.set_thumbnail(p_translated, pix_replace)

    # Apply Phase 2 verified snapshot: untranslated thumbnail is retained, translated one is dropped.
    MainWindow._on_main_catalog_ready(window, "main", 7, final_snap)
    assert window._main_catalog_loading is False
    assert final_snap.output_verified is True
    assert workspace.catalog_model.item_for_path(p_translated).is_translated is True
    assert workspace.catalog_model.item_for_path(p_translated).output_path == out_translated
    assert workspace.catalog_model.item_for_path(str(folder)).outputs_checking is False
    retained = workspace.catalog_model.index_for_path(p_untranslated).data(THUMBNAIL_ROLE)
    assert retained is not None and retained.cacheKey() == pix_keep.cacheKey()
    assert workspace.catalog_model.index_for_path(p_translated).data(THUMBNAIL_ROLE) is None

    # A late preliminary snapshot for the same generation must not overwrite the verified snapshot.
    MainWindow._on_main_preliminary_ready(window, "main", 7, prelim)
    assert workspace.catalog_model.item_for_path(p_translated).is_translated is True


def test_preliminary_snapshot_preserves_early_and_invalidated_completions_until_final_snapshot(tmp_path):
    from manga_translator.output_paths import OutputLayout, valid_output

    folder, out = tmp_path / "chapter", tmp_path / "out"
    p_kept = _save_dummy_image(folder / "01.png")
    p_vanished = _save_dummy_image(folder / "02.png")
    old_out = Path(_save_dummy_image(out / "chapter" / "02.png", "white"))

    layout = OutputLayout.from_sources({p_kept: str(folder), p_vanished: str(folder)})
    layout.capture_source(p_kept)
    layout.capture_source(p_vanished)

    prelim_box = []
    final_snap = build_file_catalog_snapshot(
        [str(folder)], generation=9, output_folder=str(out), on_preliminary=prelim_box.append,
    )
    assert len(prelim_box) == 1
    assert final_snap.roots[0].translated_count == 1  # Scan saw old_out for p_vanished.

    model = FileCatalogModel()
    model.prepare_for_task_run([p_kept, p_vanished], overwrite=True, output_layout=layout)
    saved_kept = _save_dummy_image(out / "chapter" / "01.png", "green")
    assert valid_output(saved_kept, layout=layout)
    assert model.mark_file_translated(p_kept, output_path=saved_kept)

    _save_dummy_image(old_out, "blue")
    assert valid_output(str(old_out), layout=layout)
    assert model.mark_file_translated(p_vanished, output_path=str(old_out))
    old_out.rename(out / "chapter" / "removed.png")

    model.finish_task_run(scan_generation=9)
    # Apply Phase 1 preliminary snapshot first, then Phase 2 final snapshot.
    model.set_snapshot(prelim_box[0])
    assert model.item_for_path(p_kept).is_translated is True
    assert model.item_for_path(p_vanished).is_translated is False

    model.set_snapshot(final_snap)
    assert model.item_for_path(p_kept).is_translated is True
    assert model.item_for_path(p_vanished).is_translated is False
    assert model.snapshot.roots[0].translated_count == 1


def test_file_list_view_accepts_preliminary_after_loading_placeholder_and_rejects_late_one(tmp_path, request):
    from ui.widgets.file_list_view import FileListView

    folder, out = tmp_path / "vol", tmp_path / "out"
    page = _save_dummy_image(folder / "01.png")
    _save_dummy_image(out / "vol" / "01.png", "green")
    prelim_box = []
    final_snap = build_file_catalog_snapshot(
        [str(folder)], generation=1, output_folder=str(out), on_preliminary=prelim_box.append,
    )
    assert len(prelim_box) == 1
    prelim = prelim_box[0]

    view = managed_widget(request, FileListView())
    channel = view._channel
    # First request (0 -> 1): set_loading() creates an empty placeholder with generation=1,
    # output_verified=True; this placeholder must NOT block request 1's preliminary snapshot.
    view._on_catalog_loading(channel, 1)
    assert view.catalog_model.snapshot.generation == 1
    view._on_catalog_preliminary(channel, 1, prelim)
    assert view.catalog_model.image_paths() == (page,)
    assert view.catalog_model.item_for_path(page).is_translated is False

    # After the final snapshot for generation 1 is applied, a late preliminary is ignored.
    view._on_catalog_ready(channel, 1, final_snap)
    assert view.catalog_model.item_for_path(page).is_translated is True
    view._on_catalog_preliminary(channel, 1, prelim)
    assert view.catalog_model.item_for_path(page).is_translated is True

    # A stale queued loading signal must never roll _expected_catalog_generation backward.
    view._expected_catalog_generation = 5
    view._on_catalog_loading(channel, 2)
    assert view._expected_catalog_generation == 5
    assert view.catalog_model.image_paths() == (page,)


def test_main_window_keeps_verified_snapshot_isolated_during_preliminary_phase(tmp_path, request):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtWidgets import QStyleOptionViewItem
    from services.file_list_data_service import FileCatalogSnapshot
    from ui.main_window import MainWindow
    from ui.widgets.file_list_view import FileListView

    folder, out = tmp_path / "vol", tmp_path / "out"
    p1 = _save_dummy_image(folder / "01.png")
    p2 = _save_dummy_image(folder / "02.png")
    out1 = _save_dummy_image(out / "vol" / "01.png", "green")
    jdir = folder / "manga_translator_work" / "json"
    jdir.mkdir(parents=True)
    j1 = jdir / "01_translations.json"
    j1.write_text(__import__("json").dumps({p1: {"regions": []}}), encoding="utf-8")

    workspace = managed_widget(request, FileWorkspace())
    batch_snapshots = []
    window = SimpleNamespace(
        main_view=SimpleNamespace(
            file_list=workspace,
            batch_edit_panel=SimpleNamespace(set_catalog_snapshot=batch_snapshots.append),
        ),
        _main_catalog_generation=1,
        _main_catalog_loading=True,
        _file_catalog_snapshot=FileCatalogSnapshot.empty(),
        _archive_results={},
        _pending_task_failure_markers={},
        _pending_editor_open=None,
        editor_view=None,
        editor_logic=None,
        logger=SimpleNamespace(warning=lambda *_: None),
    )

    prelims = []
    final = build_file_catalog_snapshot(
        [str(folder)], generation=1, output_folder=str(out), on_preliminary=prelims.append,
    )
    assert len(prelims) == 1
    MainWindow._on_main_preliminary_ready(window, "main", 1, prelims[0])
    assert workspace.catalog_model.snapshot.output_verified is False

    # Paint narrow-width folder and expanded image tile cleanly while outputs_checking is True.
    workspace.view.workspace_model.toggle_folder(str(folder))
    for width, height, row in ((180, 44, 0), (140, 180, 1)):
        canvas = QImage(width, height, QImage.Format.Format_ARGB32)
        painter = QPainter(canvas)
        try:
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, width, height)
            opt.font = workspace.view.font()
            workspace.view._delegate.paint(painter, opt, workspace.view.workspace_model.index(row, 0))
        finally:
            painter.end()

    # Also exercise FileCatalogDelegate.paint on a Phase-1 image row.
    tree_view = managed_widget(request, FileListView())
    tree_view.set_snapshot(prelims[0])
    tree_canvas = QImage(300, 56, QImage.Format.Format_ARGB32)
    tree_painter = QPainter(tree_canvas)
    try:
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 300, 56)
        opt.font = tree_view.font()
        tree_view._delegate.paint(tree_painter, opt, tree_view.catalog_model.index_for_path(p1))
    finally:
        tree_painter.end()

    # Live translation completion during Phase 1 must NOT overwrite _file_catalog_snapshot
    # with an unverified preliminary snapshot or push json_by_file={} to batch_edit_panel.
    MainWindow._on_file_translated(window, {"source_path": p1, "output_path": out1})
    assert window._file_catalog_snapshot.output_verified is True
    assert not batch_snapshots

    # Live failure during Phase 1 must NOT wipe catalog_model.snapshot back to empty.
    MainWindow._on_file_failed(window, {"source_path": p2, "error": "boom"})
    assert len(workspace.catalog_model.snapshot.files) == 2
    assert workspace.catalog_model.item_for_path(p2).failed is True

    # Phase 2 verified snapshot publishes complete json_by_file to batch_edit_panel.
    MainWindow._on_main_catalog_ready(window, "main", 1, final)
    assert window._file_catalog_snapshot.output_verified is True
    assert len(batch_snapshots) == 1 and batch_snapshots[0].json_by_file.get(p1) == str(j1)


def test_early_completions_do_not_revive_obsolete_output_across_preliminary_mixed_case(tmp_path):
    from manga_translator.output_paths import OutputLayout, valid_output

    folder, out = tmp_path / "MixedCaseVol", tmp_path / "OutDir"
    page = _save_dummy_image(folder / "Page01.png")

    layout = OutputLayout.from_sources({page: str(folder)})
    layout.capture_source(page)
    prelims = []
    # Scan starts before any output exists on disk.
    final_snap = build_file_catalog_snapshot(
        [str(folder)], generation=3, output_folder=str(out), on_preliminary=prelims.append,
    )
    assert len(prelims) == 1
    assert final_snap.roots[0].translated_count == 0

    model = FileCatalogModel()
    model.prepare_for_task_run([page], overwrite=True, output_layout=layout)
    out_a = _save_dummy_image(out / "MixedCaseVol" / "Page01.png", "green")
    assert valid_output(out_a, layout=layout)
    # Recorded before Phase 1 => lands in _early_completions under canonical lowercase key.
    assert model.mark_file_translated(page, output_path=out_a)
    model.set_snapshot(prelims[0])

    # Newer save writes out_b, which then vanishes while out_a remains on disk.
    out_b = _save_dummy_image(out / "MixedCaseVol" / "Page01.jpg", "blue")
    assert valid_output(out_b, layout=layout)
    assert model.mark_file_translated(page, output_path=out_b)
    Path(out_b).unlink()

    model.finish_task_run(scan_generation=3)
    model.set_snapshot(final_snap)
    assert model.item_for_path(page).is_translated is False
    assert model.item_for_path(page).output_path is None


def test_corrupt_translation_map_is_not_permanently_cached_as_missing(tmp_path):
    import json

    from manga_translator.output_paths import OutputFileIndex

    out = tmp_path / "out"
    target = _save_dummy_image(out / "01.png")
    src_a = _save_dummy_image(tmp_path / "a" / "01.png")
    src_b = _save_dummy_image(tmp_path / "b" / "01.png")
    map_file = out / "translation_map.json"
    map_file.write_text("{truncated", encoding="utf-8")

    index = OutputFileIndex(snapshot_cache=True)
    # Truncated JSON fails to parse, so ownership is temporarily unknown.
    assert index.candidate_image_for_find(target, source=src_a) == target

    # Once a valid map is published assigning target to src_b, even cached candidate
    # lookup must detect the updated file version instead of keeping _MISSING_MAP.
    map_file.write_text(json.dumps({target: src_b}), encoding="utf-8")
    assert index.candidate_image_for_find(target, source=src_a) is None
    assert index.candidate_image_for_find(target, source=src_b) == target
    assert index.find(target, source=src_a) is None
    assert index.find(target, source=src_b) == target


def test_final_validation_rechecks_negative_json_cache_after_preliminary_snapshot(tmp_path, monkeypatch):
    import json

    from services import file_list_data_service

    # 1. Clean folder (no manga_translator_work initially) publishes both output image and
    #    project JSON after the preliminary snapshot — even if parent dir stat version does not change.
    vol, out = tmp_path / "vol", tmp_path / "out"
    p1 = _save_dummy_image(vol / "01.png")
    p2 = _save_dummy_image(vol / "02.png")
    published_json = vol / "manga_translator_work" / "json" / "01_translations.json"
    published_out = out / "vol" / "01.png"

    real_stat = os.stat
    initial_vol_stat = real_stat(vol, follow_symlinks=False)
    freeze_vol_stat = False

    def coarse_stat(path, *args, **kwargs):
        if freeze_vol_stat and os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(vol)):
            return initial_vol_stat
        return real_stat(path, *args, **kwargs)

    prelims = []

    def on_prelim_publish(snap):
        nonlocal freeze_vol_stat
        prelims.append(snap)
        published_json.parent.mkdir(parents=True, exist_ok=True)
        published_json.write_text(json.dumps({p1: {"regions": []}}), encoding="utf-8")
        _save_dummy_image(published_out, "green")
        freeze_vol_stat = True

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", coarse_stat)
        final_snap = build_file_catalog_snapshot(
            [str(vol)],
            generation=11,
            output_folder=str(out),
            on_preliminary=on_prelim_publish,
        )
    assert len(prelims) == 1
    assert final_snap.output_verified is True
    assert final_snap.json_by_file.get(p1) == str(published_json)
    assert final_snap.roots[0].children[0].output_path == str(published_out)
    assert final_snap.roots[0].children[0].json_path == str(published_json)
    assert p2 not in final_snap.json_by_file

    # 2. Existing empty manga_translator_work (negative JSON cache before preliminary) publishes
    #    a by_filename sidecar after the preliminary snapshot.
    vol_empty_work = tmp_path / "vol_empty_work"
    p_empty = _save_dummy_image(vol_empty_work / "page.jpg")
    (vol_empty_work / "manga_translator_work").mkdir(parents=True)
    published_by_fn = vol_empty_work / "manga_translator_work" / "json" / "by_filename" / "page.jpg_translations.json"

    def on_prelim_empty_work(_snap):
        published_by_fn.parent.mkdir(parents=True, exist_ok=True)
        published_by_fn.write_text(json.dumps({p_empty: {"regions": []}}), encoding="utf-8")

    snap_empty_work = build_file_catalog_snapshot(
        [str(vol_empty_work)],
        generation=12,
        output_folder=str(out),
        on_preliminary=on_prelim_empty_work,
    )
    assert snap_empty_work.json_by_file.get(p_empty) == str(published_by_fn)

    # 3. Clean folder with no work dir receives a legacy *_translations.json after preliminary.
    vol_legacy = tmp_path / "vol_legacy"
    p_legacy = _save_dummy_image(vol_legacy / "01.png")
    legacy_json = vol_legacy / "01_translations.json"

    def on_prelim_legacy(_snap):
        legacy_json.write_text(json.dumps({p_legacy: {"regions": []}}), encoding="utf-8")

    snap_legacy = build_file_catalog_snapshot(
        [str(vol_legacy)],
        generation=13,
        output_folder=str(out),
        on_preliminary=on_prelim_legacy,
    )
    assert snap_legacy.json_by_file.get(p_legacy) == str(legacy_json)

    # 4. Unchanged clean folder still skips per-page json_path_candidates during final validation.
    clean = tmp_path / "clean_final"
    for i in range(6):
        _save_dummy_image(clean / f"{i}.png")
    clean_prelims = []
    with monkeypatch.context() as patch:
        patch.setattr(
            file_list_data_service,
            "json_path_candidates",
            lambda _: pytest.fail("unchanged clean folder should still skip per-page json_path_candidates"),
        )
        snap_clean = build_file_catalog_snapshot(
            [str(clean)],
            generation=14,
            output_folder=str(out),
            on_preliminary=clean_prelims.append,
        )
    assert len(clean_prelims) == 1
    assert snap_clean.roots[0].file_count == 6 and not snap_clean.json_by_file

    # 5. Existing empty manga_translator_work + root-level legacy JSON added after preliminary
    #    (even under frozen directory mtime) must still be discovered.
    vol_work_legacy = tmp_path / "vol_work_legacy"
    p_wl = _save_dummy_image(vol_work_legacy / "01.png")
    (vol_work_legacy / "manga_translator_work").mkdir(parents=True)
    wl_legacy_json = vol_work_legacy / "01_translations.json"
    initial_wl_stat = real_stat(vol_work_legacy, follow_symlinks=False)
    freeze_wl = False

    def coarse_wl_stat(path, *args, **kwargs):
        if freeze_wl and os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(vol_work_legacy)):
            return initial_wl_stat
        return real_stat(path, *args, **kwargs)

    def on_prelim_wl(_snap):
        nonlocal freeze_wl
        wl_legacy_json.write_text(json.dumps({p_wl: {"regions": []}}), encoding="utf-8")
        freeze_wl = True

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", coarse_wl_stat)
        snap_wl = build_file_catalog_snapshot(
            [str(vol_work_legacy)],
            generation=15,
            output_folder=str(out),
            on_preliminary=on_prelim_wl,
        )
    assert snap_wl.json_by_file.get(p_wl) == str(wl_legacy_json)
    assert snap_wl.roots[0].translated_count == 1

    # 6. Project JSON published after _json_index already cached manga_translator_work/json
    #    must still be discovered for later pages in the same snapshot build.
    vol_mid = tmp_path / "vol_mid"
    p_m1 = _save_dummy_image(vol_mid / "01.png")
    p_m2 = _save_dummy_image(vol_mid / "02.png")
    jdir_mid = vol_mid / "manga_translator_work" / "json"
    jdir_mid.mkdir(parents=True)
    j_m1 = jdir_mid / "01_translations.json"
    j_m2 = jdir_mid / "02_translations.json"
    j_m1.write_text(json.dumps({p_m1: {"regions": []}}), encoding="utf-8")

    real_candidates = file_list_data_service.json_path_candidates

    def publish_second_on_page2(src):
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(p_m2) and not j_m2.exists():
            j_m2.write_text(json.dumps({p_m2: {"regions": []}}), encoding="utf-8")
        return real_candidates(src)

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service, "json_path_candidates", publish_second_on_page2)
        snap_mid = build_file_catalog_snapshot([str(vol_mid)], generation=16, output_folder=str(out))
    assert snap_mid.json_by_file.get(p_m1) == str(j_m1)
    assert snap_mid.json_by_file.get(p_m2) == str(j_m2)

    # 7. Multi-chunk clean folder does NOT re-enumerate with os.scandir on every chunk (O(N), not O(N^2)).
    clean_multi = tmp_path / "clean_multi"
    for i in range(8):
        _save_dummy_image(clean_multi / f"{i:02d}.png")
    real_scandir = os.scandir
    scandir_count = 0

    def count_scandir(path):
        nonlocal scandir_count
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(clean_multi)):
            scandir_count += 1
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service, "_VERIFY_CHUNK_SIZE", 2)
        patch.setattr(os, "scandir", count_scandir)
        snap_multi = build_file_catalog_snapshot([str(clean_multi)], generation=17, output_folder=str(out))
    assert snap_multi.roots[0].file_count == 8 and not snap_multi.json_by_file
    # 1 scandir in _scan_folder + 1 final supplementary sweep across all 4 chunks (not 1 + 4).
    assert scandir_count == 2

    # 8. Without output_folder, a project published after _scan_folder must not be missed by fast exit.
    vol_no_out = tmp_path / "vol_no_out"
    p_no_out = _save_dummy_image(vol_no_out / "01.png")
    j_no_out = vol_no_out / "manga_translator_work" / "json" / "01_translations.json"
    real_populate = file_list_data_service._CatalogBuilder._populate_folder_structure

    def publish_during_populate(self, folder):
        node = real_populate(self, folder)
        if os.path.normcase(os.path.abspath(folder.path)) == os.path.normcase(str(vol_no_out)) and not j_no_out.exists():
            j_no_out.parent.mkdir(parents=True, exist_ok=True)
            j_no_out.write_text(json.dumps({p_no_out: {"regions": []}}), encoding="utf-8")
        return node

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service._CatalogBuilder, "_populate_folder_structure", publish_during_populate)
        snap_no_out = build_file_catalog_snapshot([str(vol_no_out)], generation=18)
    assert snap_no_out.json_by_file.get(p_no_out) == str(j_no_out)
    assert snap_no_out.roots[0].translated_count == 1

    # 9. Multi-folder chunked scan still runs final supplementary sweep for folders from earlier chunks.
    multi_a, multi_b = tmp_path / "multi_a", tmp_path / "multi_b"
    p_ma = _save_dummy_image(multi_a / "01.png")
    _save_dummy_image(multi_a / "02.png")
    _save_dummy_image(multi_b / "01.png")
    _save_dummy_image(multi_b / "02.png")
    j_ma_legacy = multi_a / "01_translations.json"
    initial_ma_stat = real_stat(multi_a, follow_symlinks=False)
    freeze_ma = False

    def coarse_ma_stat(path, *args, **kwargs):
        if freeze_ma and os.path.normcase(os.path.abspath(path)) == os.path.normcase(str(multi_a)):
            return initial_ma_stat
        return real_stat(path, *args, **kwargs)

    def on_prelim_multi(_snap):
        nonlocal freeze_ma
        j_ma_legacy.write_text(json.dumps({p_ma: {"regions": []}}), encoding="utf-8")
        freeze_ma = True

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service, "_VERIFY_CHUNK_SIZE", 2)
        patch.setattr(os, "stat", coarse_ma_stat)
        snap_multi_ab = build_file_catalog_snapshot(
            [str(multi_a), str(multi_b)],
            generation=19,
            output_folder=str(out),
            on_preliminary=on_prelim_multi,
        )
    assert snap_multi_ab.json_by_file.get(p_ma) == str(j_ma_legacy)

    # 10. Empty 0-byte placeholder JSON files must NOT repeatedly invalidate _json_index.
    vol_empty_jsons = tmp_path / "vol_empty_jsons"
    jdir_empty = vol_empty_jsons / "manga_translator_work" / "json"
    jdir_empty.mkdir(parents=True)
    for i in range(6):
        _save_dummy_image(vol_empty_jsons / f"{i:02d}.png")
        (jdir_empty / f"{i:02d}_translations.json").write_bytes(b"")

    from manga_translator.output_paths import OutputFileIndex

    invalidations = 0
    real_invalidate = OutputFileIndex.invalidate_directory

    def track_invalidate(self, directory):
        nonlocal invalidations
        invalidations += 1
        return real_invalidate(self, directory)

    with monkeypatch.context() as patch:
        patch.setattr(OutputFileIndex, "invalidate_directory", track_invalidate)
        snap_empty_jsons = build_file_catalog_snapshot([str(vol_empty_jsons)], generation=20)
    assert snap_empty_jsons.roots[0].file_count == 6 and not snap_empty_jsons.json_by_file
    assert invalidations == 0


def test_batch_edit_panel_conflicting_editor_image_matches_symlink_aliases(tmp_path):
    from ui.secondary_pages.batch_edit_panel import BatchEditPanel

    real_dir = tmp_path / "real"
    link_dir = tmp_path / "link_dir"
    real_dir.mkdir()
    real_img = _save_dummy_image(real_dir / "p1.png")
    real_json = str(real_dir / "p1_translations.json")
    Path(real_json).write_text("{}", encoding="utf-8")
    try:
        link_dir.symlink_to(real_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")

    linked_img = str(link_dir / "p1.png")
    linked_json = str(link_dir / "p1_translations.json")
    panel = SimpleNamespace(
        _json_by_file={real_img: real_json, linked_img: linked_json},
        _editor_image_getter=lambda: linked_img,
    )
    deduped = BatchEditPanel._json_paths(panel)
    assert len(deduped) == 1
    assert BatchEditPanel._conflicting_editor_image(panel, deduped) == linked_img


def test_final_validation_backfills_cross_chunk_and_work_subdir_and_symlink_dir(tmp_path, monkeypatch):
    import json

    from services import file_list_data_service

    # 1. Cross-chunk negative -> positive transition must backfill pages skipped in earlier chunks.
    vol, out = tmp_path / "vol_cross_chunk", tmp_path / "out"
    imgs = [_save_dummy_image(vol / f"{i:02d}.png") for i in range(1, 5)]
    j_first = vol / "manga_translator_work" / "json" / "01_translations.json"
    orig_inv = file_list_data_service._CatalogBuilder._invalidate_negative_caches
    inv_calls = 0

    def publish_before_chunk2(self):
        nonlocal inv_calls
        inv_calls += 1
        if inv_calls == 2 and not j_first.exists():
            j_first.parent.mkdir(parents=True, exist_ok=True)
            j_first.write_text(json.dumps({imgs[0]: {"regions": []}}), encoding="utf-8")
        return orig_inv(self)

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service, "_VERIFY_CHUNK_SIZE", 2)
        patch.setattr(file_list_data_service._CatalogBuilder, "_invalidate_negative_caches", publish_before_chunk2)
        snap = build_file_catalog_snapshot([str(vol)], generation=21, output_folder=str(out))
    assert snap.json_by_file.get(imgs[0]) == str(j_first)
    assert snap.roots[0].children[0].json_path == str(j_first)
    assert snap.roots[0].translated_count == 1

    # 2. translate_json_only and export_original must discover work_subdir created after preliminary.
    vol_json_only = tmp_path / "vol_json_only"
    p_jo = _save_dummy_image(vol_json_only / "01.png")
    j_jo = vol_json_only / "manga_translator_work" / "json" / "01_translations.json"

    def publish_json_only(_snap):
        j_jo.parent.mkdir(parents=True, exist_ok=True)
        j_jo.write_text(json.dumps({p_jo: {"regions": []}}), encoding="utf-8")

    snap_jo = build_file_catalog_snapshot(
        [str(vol_json_only)],
        generation=22,
        workflow_mode="translate_json_only",
        on_preliminary=publish_json_only,
    )
    assert snap_jo.roots[0].children[0].json_path == str(j_jo)
    assert snap_jo.roots[0].children[0].output_path == str(j_jo)
    assert snap_jo.roots[0].translated_count == 1

    from services.task_audit_service import resolve_expected_output_path

    vol_exp = tmp_path / "vol_export_orig"
    exp_imgs = [_save_dummy_image(vol_exp / f"{i:02d}.png") for i in range(1, 5)]
    exp_txt = Path(resolve_expected_output_path(exp_imgs[0], workflow_mode="export_original"))
    exp_inv_calls = 0

    def publish_exp_before_chunk2(self):
        nonlocal exp_inv_calls
        exp_inv_calls += 1
        if exp_inv_calls == 2 and not exp_txt.exists():
            exp_txt.parent.mkdir(parents=True, exist_ok=True)
            exp_txt.write_text("hello", encoding="utf-8")
        return orig_inv(self)

    with monkeypatch.context() as patch:
        patch.setattr(file_list_data_service, "_VERIFY_CHUNK_SIZE", 2)
        patch.setattr(
            file_list_data_service._CatalogBuilder,
            "_invalidate_negative_caches",
            publish_exp_before_chunk2,
        )
        snap_exp = build_file_catalog_snapshot(
            [str(vol_exp)], generation=23, workflow_mode="export_original",
        )
    assert snap_exp.roots[0].children[0].output_path == str(exp_txt)
    assert snap_exp.roots[0].translated_count == 1

    # 3. Symlinked source folder must follow the real directory when tracking metadata changes.
    real_vol = tmp_path / "real_vol"
    link_vol = tmp_path / "link_vol"
    _save_dummy_image(real_vol / "01.png")
    try:
        link_vol.symlink_to(real_vol, target_is_directory=True)
    except OSError:
        return
    linked_img = str(link_vol / "01.png")
    real_legacy = real_vol / "01_translations.json"

    def publish_in_real_vol(_snap):
        real_legacy.write_text(json.dumps({linked_img: {"regions": []}}), encoding="utf-8")

    snap_link = build_file_catalog_snapshot(
        [str(link_vol)],
        generation=24,
        output_folder=str(out),
        on_preliminary=publish_in_real_vol,
    )
    assert snap_link.roots[0].translated_count == 1
    assert snap_link.json_by_file.get(linked_img) == str(link_vol / "01_translations.json")


def test_batch_edit_panel_cancel_reloads_editor_only_when_file_was_written(tmp_path):
    import json
    import threading
    import time

    from PyQt6.QtCore import Qt
    from services import batch_edit_engine as engine
    from services.batch_edit_service import CHANNEL_APPLY, CHANNEL_RESTORE, BatchEditService
    from ui.secondary_pages.batch_edit_panel import BatchEditPanel

    img_a = _save_dummy_image(tmp_path / "a.png")
    img_b = _save_dummy_image(tmp_path / "b.png")
    json_a = str(tmp_path / "a_translations.json")
    json_b = str(tmp_path / "b_translations.json")
    def _make_region() -> dict:
        return {
            "texts": ["src"],
            "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]],
            "translation": "old",
            "font_size": 24,
        }

    for img, jpath in ((img_a, json_a), (img_b, json_b)):
        Path(jpath).write_text(
            json.dumps({img: {"regions": [_make_region()]}}),
            encoding="utf-8",
        )

    scheme = {
        "name": "t",
        "match": {"logic": "all", "conditions": []},
        "actions": [{"type": "set_fields", "fields": {"font_size": 30}}],
    }

    reloads: list[str] = []
    cleared = [0]
    editor_current = [img_a]
    service = BatchEditService(max_workers=1)
    cancelled_events: list[tuple[str, int, object]] = []
    panel = SimpleNamespace(
        _json_by_file={img_a: json_a, img_b: json_b},
        _editor_image_getter=lambda: editor_current[0],
        _editor_reload=reloads.append,
        _matches=[SimpleNamespace(json_path=json_a), SimpleNamespace(json_path=json_b)],
        _clear_matches=lambda: cleared.__setitem__(0, cleared[0] + 1),
    )
    panel._conflicting_editor_image = lambda targets: BatchEditPanel._conflicting_editor_image(panel, targets)
    panel._editor_has_unsaved_changes = lambda: BatchEditPanel._editor_has_unsaved_changes(panel)
    panel._invalidate_editor_prefetches = lambda: BatchEditPanel._invalidate_editor_prefetches(panel)
    panel._reload_conflicting_editor_if_touched = (
        lambda touched, **kw: BatchEditPanel._reload_conflicting_editor_if_touched(panel, touched, **kw)
    )

    def on_cancelled(channel, generation, report):
        cancelled_events.append((channel, generation, report))
        BatchEditPanel._on_operation_cancelled(panel, channel, generation, report)

    service.cancelled.connect(on_cancelled, Qt.ConnectionType.QueuedConnection)

    def wait_for_cancelled(expected_count: int) -> None:
        deadline = time.monotonic() + 5.0
        while len(cancelled_events) < expected_count and time.monotonic() < deadline:
            _QT_APP.processEvents()
            time.sleep(0.01)
        assert len(cancelled_events) >= expected_count

    real_write = engine.write_json_document
    try:
        # Case 1: Cancel after file A (open in editor) was written, before file B is written.
        wrote_first = threading.Event()
        allow_continue = threading.Event()

        def pause_after_first(path, *args, **kwargs):
            res = real_write(path, *args, **kwargs)
            if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(json_a)):
                wrote_first.set()
                allow_continue.wait(timeout=5.0)
            return res

        engine.write_json_document = pause_after_first
        service.request_apply([(json_a, img_a, 0), (json_b, img_b, 0)], scheme, backup=True)
        assert wrote_first.wait(timeout=5.0)
        service.cancel(CHANNEL_APPLY)
        allow_continue.set()
        wait_for_cancelled(1)
        assert reloads == [img_a]
        assert cleared[0] == 1
        assert json.loads(Path(json_b).read_text(encoding="utf-8"))[img_b]["regions"][0]["font_size"] == 24

        # Case 2: Cancel when editor has file B open (NOT written yet) -> must NOT reload editor.
        reloads.clear()
        editor_current[0] = img_b
        Path(json_a).write_text(
            json.dumps({img_a: {"regions": [_make_region()]}}),
            encoding="utf-8",
        )
        wrote_first.clear()
        allow_continue.clear()
        service.request_apply([(json_a, img_a, 0), (json_b, img_b, 0)], scheme, backup=True)
        assert wrote_first.wait(timeout=5.0)
        service.cancel(CHANNEL_APPLY)
        allow_continue.set()
        wait_for_cancelled(2)
        assert reloads == []

        # Case 3: Cancel right as worker finishes the single file (returns ApplyReport after cancel()).
        reloads.clear()
        editor_current[0] = img_a
        Path(json_a).write_text(
            json.dumps({img_a: {"regions": [_make_region()]}}),
            encoding="utf-8",
        )
        wrote_first.clear()
        allow_continue.clear()
        service.request_apply([(json_a, img_a, 0)], scheme, backup=True)
        assert wrote_first.wait(timeout=5.0)
        service.cancel(CHANNEL_APPLY)
        allow_continue.set()
        wait_for_cancelled(3)
        assert reloads == [img_a]

        # Case 4: Restore cancelled after restoring file A (open in editor) -> reloads editor.
        reloads.clear()
        editor_current[0] = img_a
        engine.write_json_document = real_write
        Path(json_b + ".bak").write_text(Path(json_b).read_text(encoding="utf-8"), encoding="utf-8")
        restored_first = threading.Event()
        allow_restore = threading.Event()
        real_replace = engine.os.replace

        def pause_restore(src, dst):
            real_replace(src, dst)
            if os.path.normcase(os.path.realpath(dst)) == os.path.normcase(os.path.realpath(json_a)):
                restored_first.set()
                allow_restore.wait(timeout=5.0)

        engine.os.replace = pause_restore
        try:
            service.request_restore([json_a, json_b])
            assert restored_first.wait(timeout=5.0)
            service.cancel(CHANNEL_RESTORE)
            allow_restore.set()
            wait_for_cancelled(4)
        finally:
            engine.os.replace = real_replace
        assert reloads == [img_a]
    finally:
        engine.write_json_document = real_write
        service.shutdown()


def test_editor_reload_from_disk_never_autosaves_and_panel_prompts_unsaved_changes(tmp_path, monkeypatch):
    from editor.controller_document_service import EditorControllerDocumentService
    from PyQt6.QtWidgets import QMessageBox
    from services.batch_edit_service import CHANNEL_APPLY
    from ui.secondary_pages import batch_edit_panel as panel_mod
    from ui.secondary_pages.batch_edit_panel import BatchEditPanel

    # 1. EditorControllerDocumentService.reload_image_from_disk must never call
    #    save_editor_state/export_image, must invalidate prefetched snapshots, and must call
    #    do_load_image directly.
    img = _save_dummy_image(tmp_path / "p1.png")
    json_p = str(tmp_path / "p1_translations.json")
    Path(json_p).write_text("{}", encoding="utf-8")

    invalidated: list[str] = []
    loaded: list[str] = []
    saved: list[str] = []
    doc_service = SimpleNamespace(
        _is_shutdown=False,
        _loading_source_path=None,
        _pending_prefetch_paths=[img],
        model=SimpleNamespace(get_source_image_path=lambda: img),
        controller=SimpleNamespace(
            save_editor_state=lambda: saved.append("save") or True,
            export_image=lambda **_: saved.append("export"),
            commit_pending_edits=lambda: saved.append("commit"),
            export_service=SimpleNamespace(has_unsaved_changes=lambda: True),
        ),
        invalidate_prefetched_document=invalidated.append,
        do_load_image=loaded.append,
    )
    assert EditorControllerDocumentService.current_or_loading_image_path(doc_service) == img
    # While a load is in flight (model cleared, _loading_source_path set), conflict detection
    # must still see the loading image path so stale in-flight loads get superseded.
    doc_service._loading_source_path = img
    doc_service.model = SimpleNamespace(get_source_image_path=lambda: None)
    assert EditorControllerDocumentService.current_or_loading_image_path(doc_service) == img
    doc_service._loading_source_path = None
    doc_service.model = SimpleNamespace(get_source_image_path=lambda: img)
    EditorControllerDocumentService.reload_image_from_disk(doc_service, img)
    assert saved == []
    assert img in invalidated
    assert loaded == [img]
    assert doc_service._pending_prefetch_paths == []
    assert EditorControllerDocumentService.has_unsaved_editor_changes(doc_service) is True
    assert saved == ["commit"]

    # 2. BatchEditPanel._reload_conflicting_editor_if_touched binds pre-confirmation to
    #    (project_key, edit_token), revokes it on cancel, and marks external conflicts when the
    #    user declines reload so switching images cannot silently auto-save over batch edits.
    reloads: list[str] = []
    prompts: list[str] = []
    marked_conflicts: list[str] = []
    prefetch_invalidations = [0]
    unsaved = [True]
    edit_token = [(1, 5)]
    answer = [QMessageBox.StandardButton.No]

    def fake_question(_parent, _title, text, *_args, **_kwargs):
        prompts.append(text)
        return answer[0]

    panel = SimpleNamespace(
        _json_by_file={img: json_p},
        _editor_image_getter=lambda: img,
        _editor_reload=reloads.append,
        _editor_has_unsaved=lambda: unsaved[0],
        _editor_edit_token=lambda: edit_token[0],
        _editor_mark_conflict=marked_conflicts.append,
        _editor_invalidate_prefetch=lambda: prefetch_invalidations.__setitem__(0, prefetch_invalidations[0] + 1),
        _confirmed_discard_by_run={},
        _t=lambda key, **_kw: key,
    )
    panel._conflicting_editor_image = lambda targets: BatchEditPanel._conflicting_editor_image(panel, targets)
    panel._editor_has_unsaved_changes = lambda: BatchEditPanel._editor_has_unsaved_changes(panel)
    panel._current_editor_edit_token = lambda: BatchEditPanel._current_editor_edit_token(panel)
    panel._mark_editor_external_conflict = lambda c: BatchEditPanel._mark_editor_external_conflict(panel, c)
    panel._invalidate_editor_prefetches = lambda: BatchEditPanel._invalidate_editor_prefetches(panel)
    panel._translate_fallback = lambda key, **kw: BatchEditPanel._translate_fallback(panel, key, **kw)
    panel._confirm_discard_unsaved_reload = lambda c: BatchEditPanel._confirm_discard_unsaved_reload(panel, c)

    with monkeypatch.context() as patch:
        patch.setattr(panel_mod, "themed_question", fake_question)
        # Unconfirmed dirty editor + user declines -> must NOT reload, and MUST mark external conflict.
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=1
        )
        assert len(prompts) == 1 and "p1.png" in prompts[0]
        assert reloads == []
        assert marked_conflicts == [img]

        # Unconfirmed dirty editor + user accepts -> reloads.
        answer[0] = QMessageBox.StandardButton.Yes
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=2
        )
        assert len(prompts) == 2
        assert reloads == [img]

        # Pre-confirmed dirty editor with SAME edit_token on normal completion -> reloads without second prompt.
        reloads.clear()
        proj_key = os.path.normcase(os.path.realpath(json_p))
        panel._confirmed_discard_by_run[(CHANNEL_APPLY, 3)] = (proj_key, (1, 5))
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=3
        )
        assert len(prompts) == 2
        assert reloads == [img]
        assert (CHANNEL_APPLY, 3) not in panel._confirmed_discard_by_run

        # Pre-confirmed dirty editor but edit_token CHANGED (new edit made) -> MUST prompt again!
        reloads.clear()
        answer[0] = QMessageBox.StandardButton.No
        edit_token[0] = (1, 6)
        panel._confirmed_discard_by_run[(CHANNEL_APPLY, 4)] = (proj_key, (1, 5))
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=4
        )
        assert len(prompts) == 3
        assert reloads == []

        # Cancelled run (after_cancel=True) MUST ignore pre-confirmation even with same edit_token.
        reloads.clear()
        panel._confirmed_discard_by_run[(CHANNEL_APPLY, 5)] = (proj_key, (1, 6))
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=5, after_cancel=True
        )
        assert len(prompts) == 4
        assert reloads == []

        # Dirty editor but untouched current project -> neither prompts nor reloads,
        # yet STILL invalidates neighbor prefetches (even when _editor_reload is None).
        reloads.clear()
        other_json = str(tmp_path / "other_translations.json")
        Path(other_json).write_text("{}", encoding="utf-8")
        inv_before = prefetch_invalidations[0]
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [other_json], channel=CHANNEL_APPLY, generation=6
        )
        assert len(prompts) == 4
        assert reloads == []
        assert prefetch_invalidations[0] == inv_before + 1

        saved_reload = panel._editor_reload
        panel._editor_reload = None
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [other_json], channel=CHANNEL_APPLY, generation=66, after_cancel=True
        )
        assert prefetch_invalidations[0] == inv_before + 2
        panel._editor_reload = saved_reload

        # Clean editor -> reloads directly without prompt.
        unsaved[0] = False
        BatchEditPanel._reload_conflicting_editor_if_touched(
            panel, [json_p], channel=CHANNEL_APPLY, generation=7
        )
        assert len(prompts) == 4
        assert reloads == [img]

        # If _editor_reload raises, re-mark external conflict so stale editor memory cannot
        # silently overwrite disk on a later switch.
        marked_conflicts.clear()
        orig_reload = panel._editor_reload
        panel._editor_reload = lambda _p: (_ for _ in ()).throw(RuntimeError("reload boom"))
        try:
            BatchEditPanel._reload_conflicting_editor_if_touched(
                panel, [json_p], channel=CHANNEL_APPLY, generation=8
            )
        finally:
            panel._editor_reload = orig_reload
        assert marked_conflicts == [img]

    # 3b. EditorControllerDocumentService.invalidate_all_prefetched_documents evicts all
    #     cached & desired neighbor prefetches and bumps generation + key versions.
    import threading

    neighbor_key = EditorControllerDocumentService._prefetch_key(img)
    prefetch_doc = SimpleNamespace(
        _is_shutdown=False,
        _prefetch_generation=3,
        _active_prefetch_future=None,
        _prefetch_lock=threading.RLock(),
        _prefetched_documents={neighbor_key: object()},
        _prefetch_key_versions={neighbor_key: 1},
        _prefetched_document_versions={neighbor_key: 1},
        _desired_prefetch_keys={neighbor_key},
    )
    prefetch_doc._cancel_pending_prefetch = (
        lambda: EditorControllerDocumentService._cancel_pending_prefetch(prefetch_doc)
    )
    prefetch_doc._ensure_prefetch_version_maps = (
        lambda: EditorControllerDocumentService._ensure_prefetch_version_maps(prefetch_doc)
    )
    EditorControllerDocumentService.invalidate_all_prefetched_documents(prefetch_doc)
    assert prefetch_doc._prefetch_generation == 4
    assert prefetch_doc._prefetched_documents == {}
    assert prefetch_doc._desired_prefetch_keys == set()
    assert prefetch_doc._prefetch_key_versions[neighbor_key] == 2

    # 3. Once marked with external project conflict, switching images in EditorControllerDocumentService
    #    must NOT auto-save/auto-export over disk; it must ask and respect cancel / discard / save.
    img2 = _save_dummy_image(tmp_path / "p2.png")
    switch_events: list[str] = []
    ask_choice = ["cancel"]
    switch_doc = SimpleNamespace(
        _is_shutdown=False,
        _load_generation=2,
        _pending_prefetch_paths=[],
        _pending_auto_export=False,
        _external_conflict_paths=set(),
        model=SimpleNamespace(get_source_image_path=lambda: img),
        history_service=SimpleNamespace(current_revision=lambda: 9),
        controller=SimpleNamespace(
            commit_pending_edits=lambda: None,
            save_editor_state=lambda: switch_events.append("save") or True,
            export_image=lambda **_: switch_events.append("export") or True,
            export_service=SimpleNamespace(has_unsaved_changes=lambda: True),
        ),
        _auto_export_on_switch_enabled=lambda: True,
        _auto_save_on_switch_enabled=lambda: True,
        _suppress_unsaved_warning_enabled=lambda: True,
        _ask_unsaved_action=lambda: switch_events.append(f"ask:{ask_choice[0]}") or ask_choice[0],
        do_load_image=lambda p: switch_events.append(f"load:{os.path.basename(p)}"),
        logger=SimpleNamespace(warning=lambda *a, **k: None),
    )
    assert EditorControllerDocumentService.editor_edit_token(switch_doc) == (2, 9)
    EditorControllerDocumentService.mark_external_project_conflict(switch_doc, img)
    # Cancel -> aborts switch without auto-save/auto-export.
    EditorControllerDocumentService.load_image_and_regions(switch_doc, img2)
    assert switch_events == ["ask:cancel"]
    # Discard -> switches without auto-save/auto-export, preserving disk batch edits.
    switch_events.clear()
    ask_choice[0] = "discard"
    EditorControllerDocumentService.load_image_and_regions(switch_doc, img2)
    assert switch_events == ["ask:discard", "load:p2.png"]
    assert not switch_doc._external_conflict_paths
    # Explicit save -> saves only after user confirms and clears conflict.
    switch_events.clear()
    EditorControllerDocumentService.mark_external_project_conflict(switch_doc, img)
    ask_choice[0] = "save"
    EditorControllerDocumentService.load_image_and_regions(switch_doc, img2)
    assert switch_events == ["ask:save", "save", "load:p2.png"]
    assert not switch_doc._external_conflict_paths

    # 4. All discovered locales include the 4 new unsaved-editor discard/reload prompts.
    import json

    locales_dir = Path(_bootstrap.ROOT) / "desktop_qt_ui" / "locales"
    required_keys = (
        "Reload from disk",
        "'{name}' was updated on disk by the batch operation, but the editor has unsaved changes. "
        "Discard the unsaved editor changes and reload from disk?",
        "The editor currently has unsaved changes for '{name}'. Continuing will discard those "
        "unsaved editor changes and reload the updated project from disk. Choose No if you want "
        "to save in the editor first.",
        "The editor currently has unsaved changes for '{name}'. Continuing will discard those "
        "unsaved editor changes and reload the restored project from disk. Choose No if you want "
        "to keep your editor changes.",
    )
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) >= 7
    for locale_path in locale_files:
        data = json.loads(locale_path.read_text(encoding="utf-8"))
        for key in required_keys:
            assert key in data and data[key], f"{locale_path.name} missing {key!r}"


def test_progressive_per_folder_and_nested_subfolder_scan_updates_in_place(tmp_path, request, monkeypatch):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtWidgets import QStyleOptionViewItem
    from services import file_list_data_service
    from services.file_list_data_service import FileCatalogSnapshot
    from ui.main_window import MainWindow

    from manga_translator import output_paths

    # Build a nested parent folder (series/ch1, series/ch2) plus two sibling root folders.
    series = tmp_path / "01_series"
    ch1 = series / "ch1"
    ch2 = series / "ch2"
    vol_b = tmp_path / "02_vol_b"
    vol_c = tmp_path / "03_vol_c"
    out = tmp_path / "out"

    for i in range(3):
        _save_dummy_image(ch1 / f"{i:02d}.png")
    for i in range(2):
        _save_dummy_image(out / "01_series" / "ch1" / f"{i:02d}.png", "green")
    for i in range(2):
        _save_dummy_image(ch2 / f"{i:02d}.png")
    _save_dummy_image(out / "01_series" / "ch2" / "00.png", "green")
    for i in range(4):
        _save_dummy_image(vol_b / f"{i:02d}.png")
        _save_dummy_image(out / "02_vol_b" / f"{i:02d}.png", "green")
    for i in range(2):
        _save_dummy_image(vol_c / f"{i:02d}.png")

    output_paths._readable_header.cache_clear()
    workspace = managed_widget(request, FileWorkspace())
    batch_snapshots = []
    window = SimpleNamespace(
        main_view=SimpleNamespace(
            file_list=workspace,
            batch_edit_panel=SimpleNamespace(set_catalog_snapshot=batch_snapshots.append),
        ),
        _main_catalog_generation=12,
        _main_catalog_loading=True,
        _file_catalog_snapshot=FileCatalogSnapshot.empty(),
        _archive_results={},
        _pending_task_failure_markers={},
        _pending_editor_open=None,
        editor_view=None,
        editor_logic=None,
        logger=SimpleNamespace(warning=lambda *_: None),
    )

    reset_count = [0]
    workspace.catalog_model.modelReset.connect(lambda: reset_count.__setitem__(0, reset_count[0] + 1))

    observed_states = []

    def on_prelim(snap):
        MainWindow._on_main_preliminary_ready(window, "main", 12, snap)
        workspace.view.workspace_model.toggle_folder(str(series))

    def on_progress(update):
        resets_before = reset_count[0]
        MainWindow._on_main_progress_ready(window, "main", 12, update)
        assert reset_count[0] == resets_before  # Pure in-place update, zero model resets!
        s_item = workspace.catalog_model.item_for_path(str(series))
        c1_item = workspace.catalog_model.item_for_path(str(ch1))
        c2_item = workspace.catalog_model.item_for_path(str(ch2))
        b_item = workspace.catalog_model.item_for_path(str(vol_b))
        c_item = workspace.catalog_model.item_for_path(str(vol_c))
        observed_states.append(
            (
                (s_item.scanned_count, s_item.translated_count, s_item.outputs_checking),
                (c1_item.scanned_count, c1_item.translated_count, c1_item.outputs_checking),
                (c2_item.scanned_count, c2_item.translated_count, c2_item.outputs_checking),
                (b_item.scanned_count, b_item.translated_count, b_item.outputs_checking),
                (c_item.scanned_count, c_item.translated_count, c_item.outputs_checking),
            )
        )
        # Paint every visible row across wide and narrow widths during active scanning.
        for width in (600, 180):
            for row in range(workspace.view.workspace_model.rowCount()):
                canvas = QImage(width, 44, QImage.Format.Format_ARGB32)
                painter = QPainter(canvas)
                try:
                    opt = QStyleOptionViewItem()
                    opt.rect = QRect(0, 0, width, 44)
                    opt.font = workspace.view.font()
                    workspace.view._delegate.paint(painter, opt, workspace.view.workspace_model.index(row, 0))
                finally:
                    painter.end()

    with monkeypatch.context() as patch:
        # Force every subfolder boundary to flush deterministically.
        patch.setattr(file_list_data_service, "_PROGRESS_EMIT_INTERVAL_SEC", 0.0)
        final_snap = build_file_catalog_snapshot(
            [str(series), str(vol_b), str(vol_c)],
            generation=12,
            output_folder=str(out),
            on_preliminary=on_prelim,
            on_progress=on_progress,
        )

    # 1. ch1 finished FIRST while ch2, vol_b and vol_c were still scanning, and series rolled up 3/5!
    assert len(observed_states) >= 4
    first_state = observed_states[0]
    assert first_state[1] == (3, 2, False)  # ch1 completed immediately!
    assert first_state[0] == (3, 2, True)   # parent series live rolled-up 3/5 still checking!
    assert first_state[2] == (0, 0, True)   # ch2 not scanned yet
    assert first_state[3] == (0, 0, True)   # vol_b not scanned yet

    # 2. series finished SECOND while vol_b and vol_c were still queued!
    second_state = observed_states[1]
    assert second_state[0] == (5, 3, False)  # series completed immediately!
    assert second_state[2] == (2, 1, False)  # ch2 completed
    assert second_state[3] == (0, 0, True)   # vol_b still waiting
    assert second_state[4] == (0, 0, True)   # vol_c still waiting

    # 3. vol_b finished THIRD while vol_c was still waiting!
    third_state = observed_states[2]
    assert third_state[3] == (4, 4, False)
    assert third_state[4] == (0, 0, True)

    # 4. Verified snapshot stayed isolated from batch_edit_panel until final snapshot_ready.
    assert window._file_catalog_snapshot.output_verified is True
    assert not batch_snapshots

    MainWindow._on_main_catalog_ready(window, "main", 12, final_snap)
    assert len(batch_snapshots) == 1
    assert workspace.catalog_model.item_for_path(str(series)).translated_count == 3
    assert workspace.catalog_model.item_for_path(str(vol_b)).translated_count == 4
    assert workspace.catalog_model.item_for_path(str(vol_c)).translated_count == 0
    assert workspace.catalog_model.item_for_path(str(series)).outputs_checking is False


def test_progressive_scan_respects_live_task_state_mid_scan_removal_and_stale_generation(tmp_path):
    from services.file_list_data_service import CatalogPageUpdate, CatalogProgressUpdate

    vol_a = tmp_path / "a"
    vol_b = tmp_path / "b"
    out = tmp_path / "out"
    p_a1 = _save_dummy_image(vol_a / "01.png")
    p_a2 = _save_dummy_image(vol_a / "02.png")
    p_b1 = _save_dummy_image(vol_b / "01.png")
    out_a1 = _save_dummy_image(out / "a" / "01.png", "green")

    prelims = []
    final_snap = build_file_catalog_snapshot(
        [str(vol_a), str(vol_b)],
        generation=5,
        output_folder=str(out),
        on_preliminary=prelims.append,
    )
    assert len(prelims) == 1
    model = FileCatalogModel()
    model.set_snapshot(prelims[0])

    # Stale generation update must be ignored.
    stale_update = CatalogProgressUpdate(
        generation=4,
        pages=(CatalogPageUpdate(p_a1, None, out_a1, 1, None, 10, 1),),
    )
    assert model.apply_scan_progress(stale_update) is False
    assert model.item_for_path(str(vol_a)).scanned_count == 0

    # Mark p_a2 failed and remove vol_b mid-scan before progress arrives.
    model.mark_file_failed(p_a2, "boom")
    model.remove_path(str(vol_b))
    assert model.item_for_path(p_b1) is None

    # Apply progress covering p_a1, p_a2 (already failed), and removed p_b1.
    live_update = CatalogProgressUpdate(
        generation=5,
        pages=(
            CatalogPageUpdate(p_a1, None, out_a1, 1, None, 10, 1),
            CatalogPageUpdate(p_a2, None, None, 0, None, 10, 1),
            CatalogPageUpdate(p_b1, None, None, 0, None, 10, 1),
        ),
    )
    assert model.apply_scan_progress(live_update) is True
    assert model.item_for_path(p_a1).is_translated is True
    assert model.item_for_path(p_a2).failed is True
    assert model.item_for_path(p_a2).is_translated is False
    assert model.item_for_path(str(vol_a)).outputs_checking is False
    assert model.item_for_path(str(vol_a)).scanned_count == 2
    assert model.item_for_path(str(vol_a)).translated_count == 1
    assert model.item_for_path(str(vol_a)).failed_count == 1

    # Post-final progress update must be ignored.
    model.set_snapshot(final_snap)
    assert model.apply_scan_progress(live_update) is False


def test_fast_header_and_first_json_key_validation_edge_cases(tmp_path, monkeypatch):
    import json

    from manga_translator import output_paths
    from manga_translator.utils import path_manager

    # 1. check_image_header validates common image formats and rejects garbage / truncated headers.
    for ext, fmt in (("a.png", "PNG"), ("b.jpg", "JPEG"), ("c.webp", "WEBP"), ("d.gif", "GIF"), ("e.bmp", "BMP")):
        p = tmp_path / ext
        Image.new("RGB", (16, 16), "blue").save(p, format=fmt)
        assert output_paths.check_image_header(str(p)) is True

    for name, data in (
        ("empty.png", b""),
        ("text.png", b"not a valid png"),
        ("trunc_png.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
        ("zero_png.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x00\x00\x00\x00\x10"),
        ("trunc_jpg.jpg", b"\xff\xd8\xff"),
        ("bad_jpg.jpg", b"\xff\xd8\xff\x00garbage"),
    ):
        p = tmp_path / name
        p.write_bytes(data)
        assert output_paths.check_image_header(str(p)) is False

    # 2. _project_first_key fast-paths exact owners without full json.load() and falls back for
    #    second-key / moved-folder / foreign-owner projects.
    vol = tmp_path / "vol"
    p1 = _save_dummy_image(vol / "01.png")
    p2 = _save_dummy_image(vol / "02.png")
    jdir = vol / "manga_translator_work" / "json"
    jdir.mkdir(parents=True)
    j1 = jdir / "01_translations.json"
    j2 = jdir / "02_translations.json"
    j1.write_text(json.dumps({p1: {"regions": [{"text": "a"}] * 20}}), encoding="utf-8")
    j2.write_text(json.dumps({str(tmp_path / "other" / "99.png"): {"regions": []}, p2: {"regions": []}}), encoding="utf-8")

    path_manager._project_first_key.cache_clear()
    path_manager._project_keys.cache_clear()
    assert path_manager._project_first_key.cache_info().maxsize == 131072
    assert path_manager._project_keys.cache_info().maxsize == 131072

    with monkeypatch.context() as patch:
        patch.setattr(path_manager, "_project_keys", lambda *a, **k: pytest.fail("should hit fast first-key path"))
        assert path_manager._project_owner(p1, str(j1)) is True

    # Multi-key JSON where p2 is the 2nd key falls back seamlessly to _project_keys.
    assert path_manager._project_owner(p2, str(j2)) is True
    snap = build_file_catalog_snapshot([str(vol)])
    assert snap.json_by_file.get(p1) == str(j1)
    assert snap.json_by_file.get(p2) == str(j2)


def _build_synthetic_20k_catalog(
    root: Path,
    *,
    folder_count: int = 17,
    total_images: int = 20_653,
    translated_images: int = 8_249,
    json_entries: int = 10_700,
    shared_output_path: str | None = None,
    shared_output_check=None,
):
    from services.file_list_data_service import (
        KIND_FOLDER,
        KIND_IMAGE,
        FileCatalogNode,
        FileCatalogSnapshot,
    )

    base_per_folder, remainder = divmod(total_images, folder_count)
    roots = []
    all_files = []
    file_to_folder = {}
    source_by_file = {}
    json_by_file = {}
    translated_sources = []
    idx = 0
    for f_idx in range(folder_count):
        folder_path = str(root / f"vol_{f_idx:02d}")
        count = base_per_folder + (1 if f_idx < remainder else 0)
        children = []
        folder_translated = 0
        for p_idx in range(count):
            img_path = str(root / f"vol_{f_idx:02d}" / f"{p_idx:04d}.png")
            has_json = idx < json_entries
            json_path = (
                str(root / f"vol_{f_idx:02d}" / "manga_translator_work" / "json" / f"{p_idx:04d}_translations.json")
                if has_json
                else None
            )
            is_translated = idx < translated_images
            out_path = (
                shared_output_path
                if (is_translated and shared_output_path is not None)
                else (str(root / "out" / f"vol_{f_idx:02d}" / f"{p_idx:04d}.png") if is_translated else None)
            )
            check = shared_output_check if is_translated else None
            mtime_ns = check.output_mtime_ns if check is not None else 0
            node = FileCatalogNode(
                path=img_path,
                kind=KIND_IMAGE,
                file_count=1,
                source_path=img_path,
                json_path=json_path,
                source_root=folder_path,
                output_path=out_path,
                translated_count=1 if is_translated else 0,
                output_mtime_ns=mtime_ns,
                output_check=check,
            )
            children.append(node)
            all_files.append(img_path)
            file_to_folder[img_path] = folder_path
            source_by_file[img_path] = img_path
            if json_path:
                json_by_file[img_path] = json_path
            if is_translated:
                folder_translated += 1
                translated_sources.append((img_path, out_path, json_path))
            idx += 1
        roots.append(
            FileCatalogNode(
                path=folder_path,
                kind=KIND_FOLDER,
                children=tuple(children),
                file_count=count,
                source_root=folder_path,
                translated_count=folder_translated,
            )
        )
    files_tuple = tuple(all_files)
    snapshot = FileCatalogSnapshot(
        generation=1,
        sources=tuple(node.path for node in roots),
        roots=tuple(roots),
        files=files_tuple,
        image_files=files_tuple,
        editor_files=files_tuple,
        file_to_folder=file_to_folder,
        source_by_file=source_by_file,
        json_by_file=json_by_file,
        output_verified=True,
    )
    return snapshot, translated_sources


def test_batch_edit_panel_20k_snapshot_avoids_realpath_and_preserves_symlink_dedup(
    tmp_path, request, monkeypatch
):
    import time

    from ui.secondary_pages.batch_edit_panel import BatchEditPanel

    snapshot, _ = _build_synthetic_20k_catalog(
        tmp_path,
        folder_count=17,
        total_images=20_653,
        translated_images=8_249,
        json_entries=10_700,
    )
    panel = managed_widget(request, BatchEditPanel(t_func=lambda s, **kw: s.format(**kw) if kw else s))

    realpath_calls = 0
    orig_realpath = os.path.realpath

    def counting_realpath(path, *args, **kwargs):
        nonlocal realpath_calls
        realpath_calls += 1
        return orig_realpath(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", counting_realpath)
        t0 = time.perf_counter()
        panel.set_catalog_snapshot(snapshot)
        assert "10700" in panel.scope_label.text()
        # Repeated pushes with unchanged json_by_file (e.g. incremental skips) are O(1).
        for _ in range(500):
            panel.set_catalog_snapshot(snapshot)
        # Incremental JSON additions also never call os.path.realpath on the UI thread,
        # and incremental unique_json_count tracking keeps 200 sequential additions fast.
        cur = snapshot
        for i in range(10_700, 10_900):
            src = snapshot.files[i]
            new_json = str(tmp_path / f"added_{i}_translations.json")
            cur = cur.with_file_translated(src, json_path=new_json)
            panel.set_catalog_snapshot(cur)
        # Reassigning an existing entry to a shared JSON decrements the replaced count accurately.
        shared_json = str(tmp_path / "added_10700_translations.json")
        cur_shared = cur.with_file_translated(snapshot.files[10_701], json_path=shared_json)
        assert cur_shared.unique_json_count == 10_899
        # Original snapshot retains its immutable count.
        assert cur.unique_json_count == 10_900
        elapsed = time.perf_counter() - t0

    assert realpath_calls == 0
    assert "10900" in panel.scope_label.text()
    assert elapsed < 2.0

    # Relative and absolute spellings of the same JSON file must deduplicate to 1.
    from services.file_list_data_service import FileCatalogSnapshot

    rel_sample = os.path.join("subdir", "rel_sample_translations.json")
    abs_sample = os.path.abspath(rel_sample)
    rel_snapshot = FileCatalogSnapshot(
        1, (), (), (), (), (), {}, {}, {"a": abs_sample, "b": rel_sample}
    )
    assert rel_snapshot.unique_json_count == 1
    panel.set_catalog_snapshot(SimpleNamespace(json_by_file={"a": abs_sample, "b": rel_sample}))
    assert "1" in panel.scope_label.text()

    # When batch edit actually runs (_json_paths / _conflicting_editor_image),
    # directory aliases (symlink or NTFS junction) and file symlinks deduplicate accurately.
    real_dir = tmp_path / "real_dir"
    link_dir = tmp_path / "link_dir"
    real_dir.mkdir()
    j1 = real_dir / "01_translations.json"
    j2 = real_dir / "02_translations.json"
    j1.write_text("{}", encoding="utf-8")
    j2.write_text("{}", encoding="utf-8")
    alias_created = False
    try:
        link_dir.symlink_to(real_dir, target_is_directory=True)
        alias_created = True
    except OSError:
        if os.name == "nt":
            import subprocess

            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                capture_output=True,
                check=False,
            )
            alias_created = res.returncode == 0 and link_dir.exists()

    if alias_created:
        entries = {
            str(real_dir / "01.png"): str(j1),
            str(link_dir / "01.png"): str(link_dir / "01_translations.json"),
            str(real_dir / "02.png"): str(j2),
            str(link_dir / "02.png"): str(link_dir / "02_translations.json"),
        }
        file_link = real_dir / "alias_01_translations.json"
        try:
            file_link.symlink_to(j1)
            entries[str(real_dir / "alias_01.png")] = str(file_link)
        except OSError:
            pass

        symlink_panel = SimpleNamespace(
            _json_by_file=entries,
            _editor_image_getter=lambda: str(real_dir / "01.png"),
        )
        realpath_calls = 0
        with monkeypatch.context() as patch:
            patch.setattr(os.path, "realpath", counting_realpath)
            deduped = BatchEditPanel._json_paths(symlink_panel)
        assert len(deduped) == 2
        # Directory realpath caching keeps realpath calls proportional to directories + actual file symlinks.
        assert realpath_calls <= 3

        # Conflict check over 1,000 targets must also use directory realpath caching and catch aliases.
        many_targets = [str(real_dir / f"bulk_{i:04d}_translations.json") for i in range(1000)]
        many_targets.append(str(link_dir / "01_translations.json"))
        realpath_calls = 0
        with monkeypatch.context() as patch:
            patch.setattr(os.path, "realpath", counting_realpath)
            conflict = BatchEditPanel._conflicting_editor_image(symlink_panel, many_targets)
        assert conflict == str(real_dir / "01.png")
        assert realpath_calls <= 3


def test_20k_large_skip_main_thread_responsiveness_and_batching(tmp_path, request, monkeypatch):
    import threading
    import time

    from editor.controller_document_service import EditorControllerDocumentService
    from editor.editor_logic import EditorLogic
    from editor.file_list_model import FileListModel
    from services.task_audit_service import CheckedOutput
    from ui.main_window import MainWindow
    from ui.secondary_pages.batch_edit_panel import BatchEditPanel

    from manga_translator.output_paths import OutputLayout, valid_output

    # Create a real shared output PNG so CheckedOutput / valid_output exercise real stat & version checks.
    shared_out = _save_dummy_image(tmp_path / "shared_out.png", "green")
    layout = OutputLayout()
    assert valid_output(shared_out, layout=layout)
    shared_check = CheckedOutput.capture(shared_out, time.perf_counter_ns())
    assert shared_check is not None

    snapshot, translated_sources = _build_synthetic_20k_catalog(
        tmp_path,
        folder_count=17,
        total_images=20_653,
        translated_images=8_249,
        json_entries=10_700,
        shared_output_path=shared_out,
        shared_output_check=shared_check,
    )
    assert len(translated_sources) == 8_249

    workspace = managed_widget(request, FileWorkspace())
    workspace.set_snapshot(snapshot)
    workspace.prepare_for_task_run(
        list(snapshot.files), overwrite=False, output_layout=layout, workflow_mode="normal"
    )
    panel = managed_widget(request, BatchEditPanel(t_func=lambda s, **kw: s.format(**kw) if kw else s))
    panel.set_catalog_snapshot(snapshot)

    # Wire a realistic EditorLogic loaded with the full 20k snapshot and idle document service.
    doc_service = EditorControllerDocumentService.__new__(EditorControllerDocumentService)
    doc_service._is_shutdown = False
    doc_service._prefetch_lock = threading.RLock()
    doc_service._prefetch_generation = 1
    doc_service._prefetched_documents = {}
    doc_service._prefetch_key_versions = {}
    doc_service._prefetched_document_versions = {}
    doc_service._desired_prefetch_keys = set()
    doc_service.controller = SimpleNamespace(
        model=SimpleNamespace(get_source_image_path=lambda: None, get_regions=lambda: []),
        export_service=SimpleNamespace(has_unsaved_changes=lambda: False),
    )
    editor_emits = []
    editor_logic = EditorLogic.__new__(EditorLogic)
    editor_logic.controller = SimpleNamespace(document_service=doc_service)
    editor_logic._snapshot = snapshot
    editor_logic._source_by_key = dict(snapshot.source_by_file)
    editor_logic.file_model = FileListModel()
    editor_logic.files_items_translated = SimpleNamespace(emit=editor_emits.append)

    panel_calls = []
    orig_set_snap = panel.set_catalog_snapshot

    def tracked_set_snap(snap):
        panel_calls.append(snap)
        orig_set_snap(snap)

    panel.set_catalog_snapshot = tracked_set_snap
    window = SimpleNamespace(
        main_view=SimpleNamespace(file_list=workspace, batch_edit_panel=panel),
        _file_catalog_snapshot=snapshot,
        _pending_task_failure_markers={},
        editor_logic=editor_logic,
    )

    # Case A: 8,249 incremental skip notifications for already-verified catalog items (33 batches of 256).
    skip_events = [
        {
            "source_path": src,
            "output_path": out,
            "json_path": jsn,
            "output_check": shared_check,
            "skipped": True,
        }
        for src, out, jsn in translated_sources
    ]
    data_changed_count = 0
    workspace.catalog_model.dataChanged.connect(lambda *_: None)

    def count_data_changed(*_args):
        nonlocal data_changed_count
        data_changed_count += 1

    workspace.catalog_model.dataChanged.connect(count_data_changed)

    realpath_calls = 0
    stat_calls = 0
    orig_realpath = os.path.realpath
    orig_stat = os.stat

    def counting_realpath(path, *args, **kwargs):
        nonlocal realpath_calls
        realpath_calls += 1
        return orig_realpath(path, *args, **kwargs)

    def counting_stat(path, *args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return orig_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", counting_realpath)
        patch.setattr(os, "stat", counting_stat)
        t0 = time.perf_counter()
        for start in range(0, len(skip_events), 256):
            MainWindow._on_files_translated(window, skip_events[start : start + 256])
        elapsed_noop = time.perf_counter() - t0

    assert realpath_calls == 0
    assert stat_calls == 0
    assert data_changed_count == 0
    assert len(panel_calls) == 0
    assert editor_emits == []
    assert editor_logic._snapshot is snapshot
    assert elapsed_noop < 1.0

    # Case B: Worst-case 8,249 newly-discovered translated pages arriving in 33 batches against an
    # unverified/untranslated 20k catalog. Must coalesce dataChanged, never call realpath, and stay fast.
    untranslated_snapshot, _ = _build_synthetic_20k_catalog(
        tmp_path,
        folder_count=17,
        total_images=20_653,
        translated_images=0,
        json_entries=0,
    )
    workspace.set_snapshot(untranslated_snapshot)
    workspace.prepare_for_task_run(
        list(untranslated_snapshot.files), overwrite=False, output_layout=layout, workflow_mode="normal"
    )
    panel.set_catalog_snapshot(untranslated_snapshot)
    panel_calls.clear()
    window._file_catalog_snapshot = untranslated_snapshot
    editor_logic._snapshot = untranslated_snapshot
    editor_emits.clear()
    data_changed_count = 0
    realpath_calls = 0

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", counting_realpath)
        t1 = time.perf_counter()
        for start in range(0, len(skip_events), 256):
            MainWindow._on_files_translated(window, skip_events[start : start + 256])
        elapsed_apply = time.perf_counter() - t1

    assert realpath_calls == 0
    assert len(panel_calls) == 33
    # Contiguous row coalescing keeps dataChanged signals tiny instead of 8,249+ individual emits.
    assert 0 < data_changed_count < 200
    assert sum(root.translated_count for root in workspace.catalog_model.snapshot.roots) == 8_249
    assert "8249" in panel.scope_label.text()
    assert elapsed_apply < 3.0


def test_skip_edge_cases_case_insensitive_noop_editor_no_gui_decode_pending_json_and_preliminary(
    tmp_path, request, monkeypatch
):
    import json
    import threading
    import time

    from editor.controller_document_service import EditorControllerDocumentService
    from editor.editor_logic import EditorLogic
    from editor.file_list_model import FileListModel
    from services.task_audit_service import CheckedOutput
    from ui.main_window import MainWindow
    from ui.widgets.file_list_view import FileCatalogModel

    from manga_translator import output_paths
    from manga_translator.output_paths import OutputLayout, valid_output

    src_dir = tmp_path / "vol"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()
    p0 = _save_dummy_image(src_dir / "000.png", "white")
    p1 = _save_dummy_image(src_dir / "001.png", "white")
    p2 = _save_dummy_image(src_dir / "002.png", "white")
    out0 = _save_dummy_image(out_dir / "vol" / "000.png", "green")
    out1 = _save_dummy_image(out_dir / "vol" / "001.png", "green")
    bad_out = out_dir / "vol" / "002.png"
    bad_out.write_bytes(b"corrupt")

    layout = OutputLayout([str(src_dir)], ())
    assert valid_output(out0, layout=layout)
    assert valid_output(out1, layout=layout)
    chk0 = CheckedOutput.capture(out0, time.perf_counter_ns())
    chk1 = CheckedOutput.capture(out1, time.perf_counter_ns())
    assert chk0 is not None and chk1 is not None

    # 1. Case-insensitive path spelling (e.g. Windows drive letter case) still hits zero-stat no-op.
    snap_verified = build_file_catalog_snapshot([str(src_dir)], output_folder=str(out_dir))
    model = FileCatalogModel()
    model.set_snapshot(snap_verified)
    model.prepare_for_task_run([p0, p1, p2], overwrite=False, output_layout=layout)
    if os.name == "nt":
        flipped_out0 = out0[0].swapcase() + out0[1:]
        flipped_chk0 = CheckedOutput(
            flipped_out0, chk0.output_mtime_ns, chk0.completed_ns, chk0.version, None, False
        )
        stat_calls = []
        orig_stat = os.stat
        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", lambda p, *a, **k: (stat_calls.append(p), orig_stat(p, *a, **k))[1])
            updated = model.mark_files_translated(
                [{"source_path": p0, "output_path": flipped_out0, "output_check": flipped_chk0, "skipped": True}]
            )
        assert updated == ()
        assert stat_calls == []

    # 2. Newly applied worker-verified output performs only 1 os.stat on the GUI thread (no duplicate stat).
    snap_clean = build_file_catalog_snapshot([str(src_dir)], output_folder=None)
    m_stat = FileCatalogModel()
    m_stat.set_snapshot(snap_clean)
    m_stat.prepare_for_task_run([p0, p1, p2], overwrite=False, output_layout=layout)
    stat_calls = []
    orig_stat = os.stat
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", lambda p, *a, **k: (stat_calls.append(p), orig_stat(p, *a, **k))[1])
        updated = m_stat.mark_files_translated(
            [{"source_path": p0, "output_path": out0, "output_check": chk0, "skipped": True}]
        )
    assert updated == (p0,)
    assert len(stat_calls) == 1

    # 3. EditorView (layout=None, workflow=normal) never full-decodes PIL pixels on GUI thread
    #    and still honors CheckedOutput(project=True) to reject .mt-pending JSON outputs.
    editor_model = FileCatalogModel()
    editor_model.set_snapshot(snap_clean)
    output_paths._readable_image.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(
            output_paths,
            "check_image",
            lambda _p: pytest.fail("EditorView GUI thread must not full-decode images"),
        )
        assert editor_model.mark_files_translated(
            [{"source_path": p0, "output_path": out0, "output_check": chk0, "skipped": True}]
        ) == (p0,)

    pending_json = src_dir / "001_translations.json"
    pending_json.write_text(json.dumps({p1: {"regions": []}}), encoding="utf-8")
    (src_dir / "001_translations.json.mt-pending").write_text("pending", encoding="utf-8")
    chk_pending_proj = CheckedOutput.capture(
        str(pending_json), time.perf_counter_ns(), json_path=str(pending_json), project=True
    )
    assert chk_pending_proj is not None
    assert editor_model.mark_files_translated(
        [
            {
                "source_path": p1,
                "output_path": str(pending_json),
                "json_path": str(pending_json),
                "output_check": chk_pending_proj,
            }
        ]
    ) == ()

    # 4. MainWindow._on_files_translated does not leak rejected corrupt outputs to editor_logic,
    #    while still forwarding extracted pages absent from the main catalog; and skipped=True
    #    without new JSON never triggers spurious prefetch eviction or page reloads.
    main_model = FileCatalogModel()
    main_model.set_snapshot(snap_clean)
    ds = EditorControllerDocumentService.__new__(EditorControllerDocumentService)
    ds._is_shutdown = False
    ds._prefetch_lock = threading.RLock()
    ds._prefetch_generation = 1
    k1 = ds._prefetch_key(p1)
    ds._prefetched_documents = {k1: object()}
    ds._prefetch_key_versions = {k1: 1}
    ds._prefetched_document_versions = {k1: 1}
    ds._desired_prefetch_keys = {k1}
    reprefetched: list = []
    reloaded: list = []
    ds._prefetch_executor = SimpleNamespace(submit=lambda fn, docs, gen, **kw: reprefetched.append(docs))
    ds.do_load_image = reloaded.append
    ds.controller = SimpleNamespace(
        model=SimpleNamespace(get_source_image_path=lambda: p0, get_regions=lambda: []),
        export_service=SimpleNamespace(has_unsaved_changes=lambda: False),
    )
    editor_emits: list = []
    editor_logic = EditorLogic.__new__(EditorLogic)
    editor_logic.controller = SimpleNamespace(document_service=ds)
    editor_logic._snapshot = snap_clean
    editor_logic._source_by_key = {
        os.path.normcase(os.path.abspath(k)): v for k, v in snap_clean.source_by_file.items()
    }
    editor_logic.file_model = FileListModel()
    editor_logic.files_items_translated = SimpleNamespace(emit=editor_emits.append)

    extracted_page = str(tmp_path / "unpacked" / "ext.png")
    window = SimpleNamespace(
        main_view=SimpleNamespace(
            file_list=SimpleNamespace(
                catalog_model=main_model,
                mark_files_translated=main_model.mark_files_translated,
            )
        ),
        _file_catalog_snapshot=snap_clean,
        _pending_task_failure_markers={},
        editor_logic=editor_logic,
    )
    MainWindow._on_files_translated(
        window,
        [
            {"source_path": p0, "output_path": out0, "output_check": chk0, "skipped": True},
            {"source_path": p1, "output_path": out1, "output_check": chk1, "skipped": True},
            {"source_path": p2, "output_path": str(bad_out), "json_path": None, "skipped": False},
            {"source_path": extracted_page, "output_path": out0, "output_check": chk0, "skipped": False},
        ],
    )
    assert main_model.item_for_path(p2).is_translated is False
    assert editor_logic._snapshot._direct_node(p2).translated_count == 0
    # Only the non-skipped extracted page may notify document_service; skipped p0/p1 must not.
    assert reprefetched == []
    assert reloaded == []
    # Non-skipped write for p1 still evicts prefetch and schedules reprefetch.
    MainWindow._on_files_translated(
        window,
        [{"source_path": p1, "output_path": out1, "output_check": chk1, "skipped": False}],
    )
    assert len(reprefetched) == 1

    # 5. Phase-1 preliminary scan interleaving: apply_scan_progress + live skipped completions + final_snap.
    prelims = []
    progress_updates = []
    final_snap = build_file_catalog_snapshot(
        [str(src_dir)],
        generation=5,
        output_folder=str(out_dir),
        on_preliminary=prelims.append,
        on_progress=progress_updates.append,
    )
    assert len(prelims) == 1 and progress_updates
    ws = managed_widget(request, FileWorkspace())
    batch_pushes = []
    prelim_window = SimpleNamespace(
        main_view=SimpleNamespace(
            file_list=ws,
            batch_edit_panel=SimpleNamespace(set_catalog_snapshot=batch_pushes.append),
        ),
        _main_catalog_generation=5,
        _main_catalog_loading=True,
        _file_catalog_snapshot=snap_clean,
        _archive_results={},
        _pending_task_failure_markers={},
        _pending_editor_open=None,
        editor_view=None,
        editor_logic=None,
        logger=SimpleNamespace(warning=lambda *_: None),
    )
    MainWindow._on_main_preliminary_ready(prelim_window, "main", 5, prelims[0])
    ws.prepare_for_task_run([p0, p1, p2], overwrite=False, output_layout=layout, workflow_mode="normal")
    # Live skip arrives while item.outputs_checking is True -> must update cleanly without pushing prelim to batch_edit_panel.
    MainWindow._on_files_translated(
        prelim_window,
        [{"source_path": p0, "output_path": out0, "output_check": chk0, "skipped": True}],
    )
    assert batch_pushes == []
    assert ws.catalog_model.item_for_path(p0).is_translated is True
    # Interleaved scan progress arrives -> counts remain exact.
    for upd in progress_updates:
        MainWindow._on_main_progress_ready(prelim_window, "main", 5, upd)
    folder_item = ws.catalog_model.item_for_path(str(src_dir))
    assert folder_item.outputs_checking is False
    assert folder_item.translated_count == 2
    assert folder_item.scanned_count == 3
    # Final verified snapshot reconciles cleanly and pushes once to batch_edit_panel.
    MainWindow._on_main_catalog_ready(prelim_window, "main", 5, final_snap)
    assert len(batch_pushes) == 1
    assert ws.catalog_model.item_for_path(str(src_dir)).translated_count == 2


def test_review_alignment_legacy_fallback_case_stem_skip_prefetch_and_stop_drain(tmp_path, monkeypatch):
    import json
    import threading
    from types import SimpleNamespace

    from app_logic import MainAppLogic, TranslationRunnable
    from editor.controller_document_service import EditorControllerDocumentService
    from editor.editor_logic import EditorLogic
    from editor.file_list_model import FileListModel
    from PIL import Image
    from services import file_list_data_service
    from services.file_list_data_service import build_file_catalog_snapshot

    def _save_tiny_image(path: Path) -> None:
        Image.new("RGB", (4, 4), color=(255, 255, 255)).save(path)

    # 1. Standard JSON owned by page.jpg must not block page.png from finding its legacy sidecar.
    folder = tmp_path / "legacy_mix"
    folder.mkdir()
    jpg = folder / "page.jpg"
    png = folder / "page.png"
    _save_tiny_image(jpg)
    _save_tiny_image(png)
    std_dir = folder / "manga_translator_work" / "json"
    std_dir.mkdir(parents=True)
    std_json = std_dir / "page_translations.json"
    std_json.write_text(json.dumps({str(jpg): {"regions": []}}), encoding="utf-8")
    legacy_json = folder / "page_translations.json"
    legacy_json.write_text(json.dumps({str(png): {"regions": []}}), encoding="utf-8")

    snap = build_file_catalog_snapshot([str(folder)], generation=1)
    assert Path(snap.json_by_file[str(jpg)]) == std_json
    assert Path(snap.json_by_file[str(png)]) == legacy_json

    # 2. Case-distinct stems on a case-sensitive filesystem are not treated as colliding.
    cs_folder = tmp_path / "case_sensitive_sim"
    cs_folder.mkdir()
    upper_img = cs_folder / "Page.png"
    lower_img = cs_folder / "other.jpg"
    _save_tiny_image(upper_img)
    _save_tiny_image(lower_img)
    builder = file_list_data_service._CatalogBuilder(1, [str(cs_folder)], (), (), None)
    folder_key = os.path.normcase(os.path.abspath(str(cs_folder)))
    builder._folder_duplicate_stems[folder_key] = {"page": frozenset({"page"})}
    monkeypatch.setattr(file_list_data_service.os.path, "samefile", lambda a, b: False)
    assert builder._is_shared_stem_in_folder(str(upper_img), folder_key) is False
    builder._folder_duplicate_stems[folder_key] = {"page": frozenset({"Page"})}
    assert builder._is_shared_stem_in_folder(str(upper_img), folder_key) is True

    # 3. Skipped notification without new JSON evicts stale prefetched cache without reprefetch/reload.
    ds = EditorControllerDocumentService.__new__(EditorControllerDocumentService)
    ds._is_shutdown = False
    ds._prefetch_lock = threading.RLock()
    ds._prefetch_generation = 1
    k_png = ds._prefetch_key(str(png))
    ds._prefetched_documents = {k_png: object()}
    ds._prefetch_key_versions = {k_png: 1}
    ds._prefetched_document_versions = {k_png: 1}
    ds._desired_prefetch_keys = {k_png}
    reprefetched: list = []
    reloaded: list = []
    ds._prefetch_executor = SimpleNamespace(submit=lambda *a, **kw: reprefetched.append(a))
    ds.do_load_image = reloaded.append
    ds.controller = SimpleNamespace(
        model=SimpleNamespace(get_source_image_path=lambda: str(jpg), get_regions=lambda: []),
        export_service=SimpleNamespace(has_unsaved_changes=lambda: False),
    )
    editor_logic = EditorLogic.__new__(EditorLogic)
    editor_logic.controller = SimpleNamespace(document_service=ds)
    editor_logic._snapshot = snap
    editor_logic._source_by_key = {
        os.path.normcase(os.path.abspath(k)): v for k, v in snap.source_by_file.items()
    }
    editor_logic.file_model = FileListModel()
    editor_logic.files_items_translated = SimpleNamespace(emit=lambda *_: None)
    editor_logic.on_files_translated([{"source_path": str(png), "output_path": str(png), "skipped": True}])
    assert k_png not in ds._prefetched_documents
    assert ds._prefetch_key_versions[k_png] == 2
    assert reprefetched == []
    assert reloaded == []

    # 4. Stopping a task flushes already-verified buffered completions and still drops late signals.
    delivered: list[tuple[list[dict], int]] = []
    runnable = TranslationRunnable.__new__(TranslationRunnable)
    runnable._is_running = True
    runnable._completed_lock = threading.Lock()
    runnable._pending_completed = [{"source_path": str(jpg), "output_path": str(jpg), "skipped": False}]
    runnable._completed_flush_scheduled = True
    runnable._progress_lock = threading.Lock()
    runnable._pending_progress = None
    runnable._progress_flush_scheduled = False
    runnable._worker = None
    runnable._current_task = None
    runnable._loop = None

    controller = MainAppLogic.__new__(MainAppLogic)
    controller.current_worker = runnable
    controller.current_task_id = 7
    controller._scan_request_id = 3
    controller._stop_requested = False
    controller._shutdown_started = False
    controller.state_manager = SimpleNamespace(set_status_message=lambda *_: None)
    controller.main_view = SimpleNamespace(set_stopping_state=lambda: None)
    controller._cleanup_stopped_task_when_idle = lambda: None
    controller._ui_log = lambda *a, **kw: None
    controller.on_files_completed = lambda batch, tid: delivered.append((batch, tid))

    assert MainAppLogic.stop_task(controller) is True
    assert delivered == [([{"source_path": str(jpg), "output_path": str(jpg), "skipped": False}], 7)]
    assert controller.current_task_id == 8
    assert runnable._is_running is False
    assert runnable._pending_completed == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
