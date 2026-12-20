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


def test_replaced_image_between_validation_and_stat_is_not_counted(tmp_path, monkeypatch):
    from services.task_audit_service import OutputDirectoryIndex, TaskOutputPoller

    source = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    target = Path(_save_dummy_image(out / "page.png"))
    find = OutputDirectoryIndex.find_existing_output

    def replace_after_check(index, path, **kwargs):
        found = find(index, path, **kwargs)
        assert found == str(target)
        target.write_bytes(b"broken")
        return found

    monkeypatch.setattr(OutputDirectoryIndex, "find_existing_output", replace_after_check)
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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
