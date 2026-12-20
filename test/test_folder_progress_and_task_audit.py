import _bootstrap  # noqa: F401, I001
from _qt_widgets import managed_widget

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication, QStyleOptionViewItem

import desktop_qt_ui.app_logic as app_logic_module
from desktop_qt_ui.app_logic import MainAppLogic
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils import Context
from services.file_list_data_service import (
    KIND_FOLDER,
    build_file_catalog_snapshot,
)
from services.i18n_service import I18nManager
from services.task_audit_service import (
    OutputDirectoryIndex,
    build_task_audit_report,
    export_failed_files,
)
from ui.secondary_pages.task_report_dialog import TaskReportDialog
from ui.widgets.file_list_view import FileCatalogModel
from ui.widgets.file_workspace import FileWorkspace

_QT_APP = QApplication.instance() or QApplication([])
LOCALE_DIR = _bootstrap.ROOT / "desktop_qt_ui" / "locales"


def _save_dummy_image(path: Path, color: str = "white") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (12, 12), color).save(path)
    return str(path)


def test_archive_marker_and_case_sensitive_names_match_the_saver(tmp_path):
    from manga_translator.utils.batch_skip import plan_batch_inputs

    output = tmp_path / "out"
    src = _save_dummy_image(output / "Vol" / "original_images" / "page.png")
    inside = _save_dummy_image(output / "Vol" / "page.png")
    opts = dict(output_folder=str(output))
    info = dict(opts, overwrite=False)
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    assert OutputDirectoryIndex().find_existing_output(src, **opts) is None
    assert not plan_batch_inputs(translator, [(src, None)], info).skipped_count

    (Path(src).parent / ".extract_meta.json").write_text("{}", encoding="utf-8")
    assert OutputDirectoryIndex().find_existing_output(src, **opts) == inside
    assert plan_batch_inputs(translator, [(src, None)], info).skipped_count == 1

    other = _save_dummy_image(tmp_path / "Straße.png")
    _save_dummy_image(output / "STRASSE.png")
    # Unicode casefold() conflates these independent files even on Windows.
    assert not (output / "Straße.png").exists()
    assert OutputDirectoryIndex().find_existing_output(other, **opts) is None
    assert not plan_batch_inputs(translator, [(other, None)], info).skipped_count


def test_same_named_roots_have_distinct_and_consistent_output_paths(tmp_path):
    from manga_translator.utils.batch_skip import plan_batch_inputs

    roots = [tmp_path / series / "Vol" for series in ("A", "B")]
    files = [_save_dummy_image(root / "01.png") for root in roots]
    mapping = dict(zip(files, map(str, roots)))
    output = tmp_path / "out"
    info = dict(output_folder=str(output), input_folders=set(mapping.values()), overwrite=False)
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    targets = [translator._calculate_output_path(p, info, create_dir=False) for p in files]
    assert targets[0] != targets[1]
    assert not output.exists()
    _save_dummy_image(Path(targets[0]))
    plan = plan_batch_inputs(translator, [(p, None) for p in files], info)
    assert plan.pending_items == [(files[1], None)]
    audit = build_task_audit_report(files, mapping, [], output_folder=str(output))
    assert audit.saved_files == (targets[0],)
    assert audit.all_issue_entries[0].expected_output_path == targets[1]
    snapshot = build_file_catalog_snapshot(list(mapping.values()), output_folder=str(output))
    assert [root.translated_count for root in snapshot.roots] == [1, 0]


def test_loose_images_cannot_collide_with_selected_folder_or_reserved_name(tmp_path):
    from manga_translator.output_paths import OutputLayout

    root = tmp_path / "books" / "Chapter"
    reserved = tmp_path / "books" / "loose_Chapter"
    paths = [_save_dummy_image(d / "page.png") for d in (
        root, reserved, tmp_path / "loose" / "Chapter", tmp_path / "loose" / "Other",
    )]
    mapping = dict(zip(paths, [str(root), str(reserved), None, None]))
    output = tmp_path / "out"
    layout = OutputLayout.from_sources(mapping)
    targets = [layout.image_path(p, str(output), None, False) for p in paths]
    reverse = OutputLayout.from_sources(dict(reversed(list(mapping.items()))))
    assert [reverse.image_path(p, str(output), None, False) for p in paths] == targets
    assert len(set(targets)) == len(paths)
    _save_dummy_image(Path(targets[0]))
    report = build_task_audit_report(paths, mapping, [], output_folder=str(output))
    assert report.succeeded_count == 1
    assert report.missing_count == 3
    catalog = build_file_catalog_snapshot([str(root), str(reserved), *paths[2:]], output_folder=str(output))
    assert sum(node.translated_count for node in catalog.roots) == 1


def test_empty_or_excluded_sibling_keeps_the_same_layout_for_saving_polling_and_audit(tmp_path):
    from desktop_qt_ui.app_logic import FileScannerRunnable
    from manga_translator.utils.batch_skip import plan_batch_inputs

    first, second = [tmp_path / parent / "Vol" for parent in ("A", "B")]
    page = _save_dummy_image(first / "page.png")
    second.mkdir(parents=True)
    output = tmp_path / "out"
    roots = [str(first), str(second)]
    service = SimpleNamespace(
        _natural_sort_key=str,
        get_supported_files_from_folder=lambda p, **_: ([page] if p == str(first) else [], []),
    )
    scanner = FileScannerRunnable(roots, set(), set(), service, str(output), None, None, None)
    completed = []
    scanner.signals.finished.connect(completed.append)
    scanner.run()
    files, mapping, _, _, _, layout, errors = completed[0]
    assert not errors
    assert files == [page]
    opts = dict(output_folder=str(output), output_layout=layout, overwrite=False)
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    expected = translator._calculate_output_path(page, opts, create_dir=False)
    assert expected == str(output / "A_Vol" / "page.png")
    _save_dummy_image(Path(expected))
    assert plan_batch_inputs(translator, [(page, None)], opts).skipped_count == 1
    index = OutputDirectoryIndex(layout)
    report = build_task_audit_report(files, mapping, [], output_folder=str(output), output_index=index)
    assert report.saved_files == (expected,)
    assert index.find_existing_output(page, source_root=str(first), output_folder=str(output)) == expected
    snapshot = build_file_catalog_snapshot(roots, output_folder=str(output))
    assert [n.translated_count for n in snapshot.roots] == [1, 0]


def test_ambiguous_stems_do_not_claim_unrelated_outputs(tmp_path):
    out = tmp_path / "out"
    src = _save_dummy_image(tmp_path / "a.jpg")
    for name in ("a.png", "a.webp"):
        _save_dummy_image(out / name)
    assert OutputDirectoryIndex().find_existing_output(src, output_folder=str(out)) is None
    assert OutputDirectoryIndex().find_existing_output(
        src, output_folder=str(out), output_format="png"
    ) == str(out / "a.png")


def test_archive_scan_keeps_conflicting_output_and_separates_same_names(tmp_path, monkeypatch):
    from zipfile import ZipFile

    from desktop_qt_ui.app_logic import FileScannerRunnable

    paths = []
    for series in ("A", "B"):
        source = _save_dummy_image(tmp_path / series / "page.png")
        archive = tmp_path / series / "Volume.cbz"
        with ZipFile(archive, "w") as z:
            z.write(source, "page.png")
        paths.append(str(archive))
    output = tmp_path / "out"
    previous = Path(_save_dummy_image(output / "Volume" / "unrelated.png"))
    scanner = FileScannerRunnable(
        paths, set(), set(),
        SimpleNamespace(is_archive_file=lambda _: True, _natural_sort_key=str),
        str(output), None, None, None,
    )
    from desktop_qt_ui.utils import archive_extractor
    monkeypatch.setattr(archive_extractor, "clear_output_extract_root", lambda *_: pytest.fail("must preserve existing output"))
    scanner.run()
    assert previous.is_file()
    assert set(scanner.file_to_folder_map.values()) == set(paths)
    assert len(scanner.file_to_folder_map) == 2
    assert all(Path(p).is_file() for p in scanner.file_to_folder_map)


def test_cancelling_archive_scan_retains_the_directory_for_cleanup(tmp_path, monkeypatch):
    from desktop_qt_ui.app_logic import FileScannerRunnable
    from desktop_qt_ui.utils import archive_extractor

    path = tmp_path / "book.cbz"
    path.touch()
    scanner = FileScannerRunnable(
        [str(path)], set(), set(),
        SimpleNamespace(is_archive_file=lambda _: True, _natural_sort_key=str),
        "", None, None, None,
    )
    extracted = str(tmp_path / "cached")

    def cancel_while_extracting(*args, **kwargs):
        scanner.stop()
        return [str(tmp_path / "page.png")], extracted

    monkeypatch.setattr(archive_extractor, "get_temp_extract_dir", lambda _, **kwargs: extracted)
    monkeypatch.setattr(archive_extractor, "extract_images_from_archive", cancel_while_extracting)
    scanner.run()
    assert scanner.archive_to_temp_map == {str(path): extracted}
    assert not scanner.file_to_folder_map


def test_text_workflow_completion_requires_its_own_artifact(tmp_path):
    from manga_translator.utils.path_manager import get_json_path, get_original_txt_path

    src = _save_dummy_image(tmp_path / "a.png")
    Path(get_json_path(src)).write_text("{}", encoding="utf-8")
    before = build_file_catalog_snapshot([src], workflow_mode="export_original")
    model = FileCatalogModel()
    model.set_snapshot(before)
    assert not model.item_for_path(src).is_translated
    Path(get_original_txt_path(src)).write_text("hello", encoding="utf-8")
    model.set_snapshot(build_file_catalog_snapshot([src], workflow_mode="export_original"))
    assert model.item_for_path(src).is_translated


def test_catalog_snapshot_compares_input_and_output_folders_without_json(tmp_path):
    in_root = tmp_path / "inputs"
    out_root = tmp_path / "outputs"

    ch1 = in_root / "Chapter1"
    ch1_sub = ch1 / "extra"
    ch2 = in_root / "Chapter2"

    p1 = _save_dummy_image(ch1 / "001.png")
    p2 = _save_dummy_image(ch1 / "002.jpg")
    p3 = _save_dummy_image(ch1_sub / "003.png")
    p4 = _save_dummy_image(ch2 / "001.png")

    # Output folder matches exact filename for 001.png and stem-matched extension for 002.jpg -> 002.png
    out1 = _save_dummy_image(out_root / "Chapter1" / "001.png", "green")
    out2 = _save_dummy_image(out_root / "Chapter1" / "002.png", "green")
    (out_root / "Chapter1" / "translation_map.json").write_text(json.dumps({out2: p2}), encoding="utf-8")
    _save_dummy_image(out_root / "Chapter2" / "001.png", "green")

    snapshot = build_file_catalog_snapshot(
        [str(ch1), str(ch2)],
        output_folder=str(out_root),
    )

    by_name = {node.name: node for node in snapshot.roots}
    assert by_name["Chapter1"].file_count == 3
    assert by_name["Chapter1"].translated_count == 2
    assert by_name["Chapter2"].file_count == 1
    assert by_name["Chapter2"].translated_count == 1

    model = FileCatalogModel()
    model.set_snapshot(snapshot)
    item1 = model.item_for_path(p1)
    item2 = model.item_for_path(p2)
    item3 = model.item_for_path(p3)
    item4 = model.item_for_path(p4)

    assert item1.is_translated and item1.output_path == os.path.abspath(out1)
    assert item2.is_translated and item2.output_path == os.path.abspath(out2)
    assert not item3.is_translated
    assert item4.is_translated

    # Enforcing explicit output_format="jpg" must NOT match 002.png
    strict_index = OutputDirectoryIndex()
    assert strict_index.find_existing_output(
        p2,
        source_root=str(ch1),
        output_folder=str(out_root),
        output_format="jpg",
    ) is None


def test_folder_progress_propagates_on_translate_fail_overwrite_and_workspace_paint(tmp_path, request):
    ch1 = tmp_path / "Vol1"
    out_root = tmp_path / "out"
    p1 = _save_dummy_image(ch1 / "01.png")
    p2 = _save_dummy_image(ch1 / "02.png")
    p3 = _save_dummy_image(ch1 / "03.png")

    snapshot = build_file_catalog_snapshot([str(ch1)], output_folder=str(out_root))
    workspace = managed_widget(request, FileWorkspace())
    workspace.set_snapshot(snapshot)
    model = workspace.catalog_model

    folder_item = model.item_for_path(str(ch1))
    assert folder_item is not None
    assert folder_item.file_count == 3
    assert folder_item.translated_count == 0
    assert folder_item.failed_count == 0

    changed_paths: list[str] = []
    model.dataChanged.connect(
        lambda top, _bottom, _roles: changed_paths.append(top.data(256))
    )

    out1 = _save_dummy_image(out_root / "Vol1" / "01.png", "blue")
    workspace.mark_file_translated(p1, output_path=out1)
    assert folder_item.translated_count == 1
    assert model.item_for_path(p1).is_translated is True
    assert any(os.path.normcase(p) == os.path.normcase(str(ch1)) for p in changed_paths if p)

    workspace.mark_file_failed(p2, error_message="HTTP 429 rate limit")
    assert folder_item.failed_count == 1
    assert model.item_for_path(p2).failed is True
    assert "429" in str(model.data(model.index_for_path(p2), 3))

    # Overwrite run resets pending items to 0/3 without losing previously found json/output metadata
    workspace.prepare_for_task_run([p1, p2, p3], overwrite=True)
    assert folder_item.translated_count == 0
    assert folder_item.failed_count == 0
    assert not model.item_for_path(p1).is_translated

    # Output-folder sync updates translated counts cleanly
    out3 = _save_dummy_image(out_root / "Vol1" / "03.png", "green")
    workspace.sync_output_paths({p1: out1, p3: out3})
    assert folder_item.translated_count == 2
    assert model.item_for_path(p1).is_translated
    assert model.item_for_path(p3).is_translated

    # Expand folder and paint every row (folder + translated + untranslated/failed tiles)
    workspace.mark_file_failed(p2, error_message="Failed OCR")
    workspace.view.workspace_model.toggle_folder(str(ch1))
    workspace.resize(640, 480)
    canvas = QImage(640, 480, QImage.Format.Format_ARGB32)
    painter = QPainter(canvas)
    try:
        delegate = workspace.view._delegate
        wmodel = workspace.view.workspace_model
        assert wmodel.rowCount() == 4
        for row in range(wmodel.rowCount()):
            idx = wmodel.index(row, 0)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, row * 50, 600, 44 if idx.data(257) == KIND_FOLDER else 180)
            opt.font = workspace.view.font()
            delegate.paint(painter, opt, idx)
    finally:
        painter.end()


def test_polling_cannot_clear_failures_or_restore_old_output_after_directory_change(tmp_path):
    folder, out = tmp_path / "chapter", tmp_path / "out"
    a, b = [_save_dummy_image(folder / name) for name in ("1.png", "2.png")]
    first = _save_dummy_image(out / "chapter" / "1.png")
    second = _save_dummy_image(out / "chapter" / "2.png")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([str(folder)], output_folder=str(out)))
    model.prepare_for_task_run([a, b], overwrite=True)
    model.mark_file_failed(a, error_message="JSON write failed")
    Path(second).write_bytes(b"")
    assert not model.sync_output_paths({a: first, b: second})
    assert model.item_for_path(a).failed
    assert model.item_for_path(str(folder)).translated_count == 0
    _save_dummy_image(Path(second))
    model.finish_task_run()
    assert model.item_for_path(str(folder)).translated_count == 1
    assert model.item_for_path(a).failed
    model.mark_file_translated(a, output_path=first)
    assert not model.item_for_path(a).json_path
    assert model.item_for_path(str(folder)).translated_count == 2
    model.set_snapshot(build_file_catalog_snapshot([str(folder)], output_folder=str(tmp_path / "empty")))
    assert not model.item_for_path(a).output_path
    assert model.item_for_path(str(folder)).translated_count == 0


def test_archive_counts_as_one_item_after_audit_even_with_mixed_folder_and_rescan(tmp_path):
    folder = tmp_path / "chapter"
    image = _save_dummy_image(folder / "cover.png")
    archive = folder / "volume.cbz"
    archive.write_bytes(b"archive")
    pages = [_save_dummy_image(tmp_path / "extracted" / name) for name in ("1.png", "2.png")]
    mapped = dict.fromkeys(pages, str(archive))
    skipped = {"original_path": pages[0], "skipped": True, "output_path": _save_dummy_image(tmp_path / "out" / "1.png")}
    failed = {"original_path": pages[1], "success": False, "error": "bad page"}
    report = build_task_audit_report(pages, mapped, [skipped, failed])
    snapshot = build_file_catalog_snapshot([str(folder)])
    model = FileCatalogModel()
    model.set_snapshot(snapshot.with_archive_results(report.archive_results))
    root = model.item_for_path(str(folder))
    assert (root.file_count, root.translated_count, root.failed_count) == (2, 0, 1)
    assert model.item_for_path(str(archive)).failure_message == "bad page"
    model.prepare_for_task_run([image], overwrite=True)
    another_skip = {"original_path": pages[1], "skipped": True, "output_path": _save_dummy_image(tmp_path / "out" / "2.png")}
    report = build_task_audit_report(pages, mapped, [skipped, another_skip])
    model.set_snapshot(snapshot.with_archive_results(report.archive_results))
    root = model.item_for_path(str(folder))
    assert (root.translated_count, root.failed_count) == (1, 0)
    model.mark_file_translated(image, output_path=image)
    assert root.translated_count == root.file_count == 2


def test_batch_snapshot_updates_do_not_mutate_siblings_or_revive_failed_files(tmp_path):
    from services.task_audit_service import CheckedOutput

    folder = tmp_path / "chapter"
    paths = [_save_dummy_image(folder / part / name) for part in ("a", "b") for name in ("1.png", "2.png")]
    snapshot = build_file_catalog_snapshot([str(folder)])
    marked = snapshot.with_failures({paths[0]: "bad", paths[1]: "missing"})
    assert marked.roots[0].children[1] is snapshot.roots[0].children[1]
    synced = marked.with_task_completions({p: CheckedOutput.capture(p, 1) for p in paths})
    assert snapshot.roots[0].failed_count == 0
    assert synced.roots[0].failed_count == 2
    assert synced.roots[0].translated_count == 2
    assert synced.with_file_translated(paths[0], output_path=paths[0]).roots[0].failed_count == 1


def test_task_audit_groups_by_folder_detects_missing_and_exports_without_mixing(tmp_path):
    # Two distinct parent folders sharing the same leaf folder name ("Vol1") + another folder ("Vol2") + standalone file
    vol1_a = tmp_path / "SeriesA" / "Vol1"
    vol1_b = tmp_path / "SeriesB" / "Vol1"
    vol2 = tmp_path / "Vol2"
    standalone_dir = tmp_path / "loose"
    out_root = tmp_path / "output"

    a_ok = _save_dummy_image(vol1_a / "01.png")
    a_fail = _save_dummy_image(vol1_a / "02.png")
    a_missing = _save_dummy_image(vol1_a / "sub" / "03.png")
    b_fail = _save_dummy_image(vol1_b / "02.png")
    v2_ok = _save_dummy_image(vol2 / "01.png")
    loose_fail = _save_dummy_image(standalone_dir / "cover.png")

    # Only a_ok and v2_ok have output files on disk (a_missing reported success or dropped, but missing on disk!)
    out_a_ok = _save_dummy_image(out_root / "Vol1" / "01.png", "green")
    out_v2_ok = _save_dummy_image(out_root / "Vol2" / "01.png", "green")

    submitted = [a_ok, a_fail, a_missing, b_fail, v2_ok, loose_fail]
    folder_map = {
        a_ok: str(vol1_a),
        a_fail: str(vol1_a),
        a_missing: str(vol1_a),
        b_fail: str(vol1_b),
        v2_ok: str(vol2),
        loose_fail: None,
    }
    results = [
        {"success": True, "original_path": a_ok, "output_path": out_a_ok},
        {"success": False, "original_path": a_fail, "error": "429 Too Many Requests"},
        # a_missing intentionally omitted from results to test input-vs-output comparison!
        {"success": False, "original_path": b_fail, "error": "Timeout reading API"},
        {"success": True, "original_path": v2_ok, "output_path": out_v2_ok},
        {"success": False, "original_path": loose_fail, "error": "Inpainting OOM"},
    ]

    report = build_task_audit_report(
        submitted,
        folder_map,
        results,
        output_folder=str(out_root),
        standalone_label="Standalone Files",
    )

    assert report.total_files == 6
    assert report.succeeded_count == 2
    assert report.failed_count == 3
    assert report.missing_count == 1
    assert report.total_issue_count == 4
    # Vol2 had 0 failures so only 3 groups appear in issue groups: SeriesA/Vol1, SeriesB/Vol1, Standalone
    assert len(report.groups) == 3

    group_by_root = {g.source_root: g for g in report.groups}
    group_a = group_by_root[os.path.abspath(str(vol1_a))]
    group_b = group_by_root[os.path.abspath(str(vol1_b))]
    group_loose = group_by_root[None]

    # Duplicate folder names must be disambiguated so they never collide or mix
    assert group_a.group_label != group_b.group_label
    assert group_a.export_subdir != group_b.export_subdir
    assert "SeriesA" in group_a.group_label
    assert "SeriesB" in group_b.group_label
    assert group_a.failed_count == 1 and group_a.missing_count == 1
    assert group_b.failed_count == 1 and group_b.missing_count == 0
    assert group_loose.failed_count == 1

    # Export failed/missing copies preserving directory layout
    export_dir = tmp_path / "retry_export"
    export_result = export_failed_files(report, str(export_dir), standalone_subdir="standalone_files")

    assert export_result.copied_count == 4
    assert not export_result.missing_sources
    assert not export_result.errors

    expected_a_fail = export_dir / group_a.export_subdir / "02.png"
    expected_a_missing = export_dir / group_a.export_subdir / "sub" / "03.png"
    expected_b_fail = export_dir / group_b.export_subdir / "02.png"
    expected_loose = export_dir / "standalone_files" / "cover.png"

    assert expected_a_fail.is_file()
    assert expected_a_missing.is_file()
    assert expected_b_fail.is_file()
    assert expected_loose.is_file()
    # Originals remain untouched
    assert Path(a_fail).is_file()
    assert Path(a_missing).is_file()
    assert Path(b_fail).is_file()


def test_export_preserves_existing_targets_even_across_runs(tmp_path):
    source = _save_dummy_image(tmp_path / "source" / "page.png")
    destination = tmp_path / "output"
    original = Path(_save_dummy_image(destination / "page.png", "green"))
    before = original.read_bytes()
    report = build_task_audit_report([source], {}, [], output_folder="")

    for suffix in (2, 3):
        result = export_failed_files(report, str(destination))
        assert original.read_bytes() == before
        assert result.copied_files == ((source, str(destination / f"page_{suffix}.png")),)
        assert Path(result.copied_files[0][1]).read_bytes() == Path(source).read_bytes()

    blocked = export_failed_files(report, str(original))
    assert blocked.errors and not blocked.copied_files
    assert original.read_bytes() == before


def test_task_report_dialog_displays_grouped_issues_and_exports(tmp_path, request, monkeypatch):
    from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool
    from ui.secondary_pages import task_report_dialog

    pool = QThreadPool()
    monkeypatch.setattr(task_report_dialog, "QThreadPool", SimpleNamespace(globalInstance=lambda: pool))
    ch1 = tmp_path / "Ch01"
    ch2 = tmp_path / "Ch02"
    out_root = tmp_path / "out"
    export_dest = tmp_path / "exported_failed"

    p1 = _save_dummy_image(ch1 / "001.png")
    p1_skip = _save_dummy_image(ch1 / "000.png")
    p2 = _save_dummy_image(ch1 / "002.png")
    p3 = _save_dummy_image(ch2 / "005.png")
    out0 = _save_dummy_image(out_root / "Ch01" / "000.png", "green")
    out1 = _save_dummy_image(out_root / "Ch01" / "001.png", "green")

    report = build_task_audit_report(
        [p1_skip, p1, p2, p3],
        {p1_skip: str(ch1), p1: str(ch1), p2: str(ch1), p3: str(ch2)},
        [
            {"success": True, "skipped": True, "original_path": p1_skip, "output_path": out0},
            {"success": True, "original_path": p1, "output_path": out1},
            {"success": False, "original_path": p2, "error": "Rate limit 429"},
        ],
        output_folder=str(out_root),
    )

    i18n = I18nManager(locale_dir=str(LOCALE_DIR), fallback_locale="zh_CN", config_language="zh_CN")
    dialog = TaskReportDialog(
        report,
        translate=i18n.translate,
        can_open_editor=True,
        directory_picker=lambda *_args: str(export_dest),
    )
    managed_widget(request, dialog)

    def finish_copies():
        # Run before managed_widget even when the signal wait times out.
        assert pool.waitForDone(5000)
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.MetaCall)

    request.addfinalizer(finish_copies)
    assert dialog.issue_tree.topLevelItemCount() == 2
    first_group = dialog.issue_tree.topLevelItem(0)
    second_group = dialog.issue_tree.topLevelItem(1)
    assert first_group.text(0) == "Ch01"
    assert first_group.text(1) == "2/3"  # 1 skipped + 1 succeeded out of 3
    assert first_group.childCount() == 1
    assert first_group.child(0).text(0) == "002.png"
    assert second_group.text(0) == "Ch02"
    assert second_group.childCount() == 1
    assert second_group.child(0).text(0) == "005.png"

    finished = QSignalSpy(dialog.export_finished)
    dialog.export_failed_button.click()
    assert not dialog.export_failed_button.isEnabled()
    assert finished.wait(5000)
    assert dialog.export_failed_button.isEnabled()

    assert dialog.last_export_result is not None
    assert dialog.last_export_result.copied_count == 2
    assert (export_dest / "Ch01" / "002.png").is_file()
    assert (export_dest / "Ch02" / "005.png").is_file()
    display_path = str(export_dest).replace("\\", "\\\u200b").replace("/", "/\u200b")
    assert display_path in dialog.export_status_label.text()

    # An invalid destination must clear feedback from the preceding success.
    dialog.export_failed_to(str(export_dest / "Ch01" / "002.png"))
    assert dialog.last_export_result is None
    assert finished.wait(5000)
    assert dialog.last_export_result.errors
    assert dialog.open_exported_button.isHidden()
    assert display_path not in dialog.export_status_label.text()
    assert i18n.translate("task_report_export_errors", count=len(dialog.last_export_result.errors)) in (
        dialog.export_status_label.text()
    )


def test_manga_translator_notify_file_failed_is_idempotent(tmp_path):
    src = str(tmp_path / "page1.png")
    translator = MangaTranslator.__new__(MangaTranslator)
    translator._file_failed_hooks = []
    events = []
    translator.add_file_failed_hook(lambda ctx: events.append(ctx))

    ok_ctx = Context(image_name=src, success=True)
    translator._notify_file_failed(ok_ctx)
    assert events == []

    skipped_ctx = Context(image_name=src, skipped=True, success=False)
    translator._notify_file_failed(skipped_ctx)
    assert events == []

    fail_ctx = Context(image_name=src, success=False, translation_error="Boom")
    translator._notify_file_failed(fail_ctx)
    translator._notify_file_failed(fail_ctx)
    assert len(events) == 1
    assert events[0] is fail_ctx


def test_app_logic_on_task_finished_emits_audit_report_with_missing_output(tmp_path, monkeypatch):
    ch1 = tmp_path / "Ch01"
    out_root = tmp_path / "out"
    p1 = _save_dummy_image(ch1 / "01.png")
    p2 = _save_dummy_image(ch1 / "02.png")
    out1 = _save_dummy_image(out_root / "Ch01" / "01.png", "green")

    class _Signal:
        def __init__(self):
            self.values = []

        def emit(self, *args):
            self.values.append(args)

    i18n = I18nManager(locale_dir=str(LOCALE_DIR), fallback_locale="zh_CN", config_language="zh_CN")
    report_sig = _Signal()
    err_sig = _Signal()
    done_sig = _Signal()
    statuses = []
    logic = SimpleNamespace(
        current_task_id=3,
        current_worker=object(),
        saved_files_count=0,
        completed_output_sources={},
        _task_failures=[],
        _task_failure_keys=set(),
        _active_task_files=[p1, p2],
        _active_task_file_to_folder_map={p1: str(ch1), p2: str(ch1)},
        _active_task_config={"app": {"last_output_path": str(out_root)}, "cli": {}},
        _path_key=MainAppLogic._path_key,
        _normalize_task_error_summary=lambda msg, limit=160: str(msg)[:limit],
        _ui_log=lambda *_args: None,
        _t=i18n.translate,
        state_manager=SimpleNamespace(
            set_translating=lambda _v: None,
            set_status_message=statuses.append,
        ),
        warning_dialog_requested=_Signal(),
        error_dialog_requested=err_sig,
        task_completed=done_sig,
        task_report_ready=report_sig,
        receivers=lambda _sig: 1,
        archive_to_temp_map={"old.cbz": "old-cache", "shared.cbz": "shared-cache"},
        _report_archives={}, _waiting_archive_cleanup=[],
        _cleanup_future=None, _scan_future=None, _shutdown_started=False,
    )
    logic._record_task_failure = lambda p, e: MainAppLogic._record_task_failure(logic, p, e)
    monkeypatch.setattr(app_logic_module.QTimer, "singleShot", lambda *_args: None)

    MainAppLogic.on_task_finished(
        logic,
        [{"success": True, "original_path": p1, "output_path": out1},
         {"success": True, "original_path": p2}],
        task_id=3,
    )

    assert len(report_sig.values) == 1
    report = report_sig.values[0][0]
    assert report.succeeded_count == 1
    assert report.missing_count == 1
    assert report.groups[0].group_label == "Ch01"
    assert report.groups[0].failed_entries[0].relative_path == "02.png"
    assert "失败 1 个文件" in statuses[-1]
    assert err_sig.values == []
    assert done_sig.values == [([os.path.normpath(out1)],)]

    # A second scan has started before Qt delivers the previous report.
    from ui.main_window import MainWindow

    assert not logic.archive_to_temp_map
    calls = []
    from concurrent.futures import Future

    def submit(fn, paths):
        calls.append(paths)
        future = Future()
        future.set_result(None)
        return future

    logic._task_executor = SimpleNamespace(submit=submit)
    logic._cleanup_archive_paths = lambda _paths: None
    logic._cleanup_after_task = lambda *a: MainAppLogic._cleanup_after_task(logic, *a)
    logic._flush_archive_cleanup = lambda: MainAppLogic._flush_archive_cleanup(logic)
    logic.source_files = [p1]
    logic.excluded_files = set()
    logic.excluded_subfolders = set()
    logic.file_service = object()
    logic.on_worker_log = lambda *_: None
    logic._scan_request_id = 1
    monkeypatch.setattr(app_logic_module, "FileScannerRunnable", lambda **kw: SimpleNamespace(archive_to_temp_map={}))
    logic._task_executor = SimpleNamespace(submit=lambda fn: Future())
    MainAppLogic.start_file_scanning(logic, {})
    assert logic._last_task_report is None
    logic._task_executor = SimpleNamespace(submit=submit)
    stopped = []
    window = SimpleNamespace(app_logic=logic, _stop_output_sync_polling=lambda: stopped.append(True))
    MainWindow._on_task_report_ready(window, report)
    assert not calls and not stopped

    current = {"shared.cbz": "shared-cache", "new.cbz": "new-cache"}
    assert logic._scan_request_id == 2
    logic._start_translation_worker = lambda *args: None
    MainAppLogic.on_scanning_finished(logic, 2, {}, [p1], {}, current.copy(), set(), set())
    assert calls == [{"old.cbz": "old-cache"}]
    assert logic.archive_to_temp_map == current
    MainWindow._on_task_report_ready(window, report)
    assert calls == [{"old.cbz": "old-cache"}]
    logic._cleanup_after_task()
    assert calls == [{"old.cbz": "old-cache"}, current]


def test_audit_requires_current_nonempty_outputs_and_ignores_unsubmitted_paths(tmp_path):
    paths = [_save_dummy_image(tmp_path / "src" / f"{n}.png") for n in range(4)]
    output = tmp_path / "out"
    targets = [Path(_save_dummy_image(output / f"{n}.png")) for n in range(4)]
    targets[0].write_bytes(b"")
    for f in targets[1:3]:
        os.utime(f, (10, 10))
    results = [
        {"success": True, "original_path": paths[i], "output_path": str(targets[i])} for i in (0, 1)
    ] + [{"success": False, "original_path": str(tmp_path / "foreign.png")}]
    report = build_task_audit_report(
        paths, {}, results, output_folder=str(output), min_output_mtime_ns=20_000_000_000
    )
    assert report.total_files == 4
    assert report.saved_files == (str(targets[3]),)
    assert [item.source_path for item in report.all_issue_entries] == paths[:3]
    incremental = build_task_audit_report(paths, {}, [], output_folder=str(output), min_output_mtime_ns=None)
    assert incremental.succeeded_count == 3


def test_incremental_folder_skip_handles_prefix_boundary_stem_match_and_zero_byte_outputs(tmp_path):
    from manga_translator.config import Config, Translator, TranslatorConfig
    from manga_translator.utils.batch_skip import input_path, plan_batch_inputs

    in_root = tmp_path / "manga"
    vol1 = in_root / "Vol1"
    vol10 = in_root / "Vol10"
    out_root = tmp_path / "output"

    v1_done = _save_dummy_image(vol1 / "001.jpg")
    v1_zero = _save_dummy_image(vol1 / "002.png")
    v1_missing = _save_dummy_image(vol1 / "003.png")
    v10_done = _save_dummy_image(vol10 / "001.png")
    v10_missing = _save_dummy_image(vol10 / "002.png")

    # Vol1/001.jpg already translated as Vol1/001.png (unspecified format stem fallback)
    translated = _save_dummy_image(out_root / "Vol1" / "001.png", "green")
    (out_root / "Vol1" / "translation_map.json").write_text(json.dumps({translated: v1_done}), encoding="utf-8")
    # Vol1/002.png has a 0-byte corrupted output file -> MUST NOT be skipped!
    (out_root / "Vol1" / "002.png").write_bytes(b"")
    # Vol10/001.png already translated -> must resolve to output/Vol10/001.png (not corrupted by Vol1 prefix!)
    _save_dummy_image(out_root / "Vol10" / "001.png", "green")

    translator = MangaTranslator(
        params={"translator": "none", "use_gpu": False, "filter_text_enabled": False}
    )
    cfg = Config(translator=TranslatorConfig(translator=Translator.openai))
    save_info = {
        "output_folder": str(out_root),
        "format": None,
        "overwrite": False,
        "input_folders": {str(vol1), str(vol10)},
        "save_to_source_dir": False,
    }
    items = [
        (v1_done, cfg),
        (v1_zero, cfg),
        (v1_missing, cfg),
        (v10_done, cfg),
        (v10_missing, cfg),
    ]
    plan = plan_batch_inputs(translator, items, save_info)

    assert [input_path(item) for item in plan.pending_items] == [
        v1_zero,
        v1_missing,
        v10_missing,
    ]
    assert [ctx.image_name for ctx in plan.skipped_contexts] == [
        v1_done,
        v10_done,
    ]
    assert os.path.normcase(plan.skipped_contexts[1].output_path) == os.path.normcase(
        str(out_root / "Vol10" / "001.png")
    )

    # Read-only skip planning must not create directories for completely untranslated folders
    vol99 = in_root / "Vol99"
    v99_page = _save_dummy_image(vol99 / "001.png")
    plan2 = plan_batch_inputs(
        translator,
        [(v99_page, cfg)],
        {
            **save_info,
            "input_folders": {str(vol99)},
        },
    )
    assert len(plan2.pending_items) == 1
    assert not (out_root / "Vol99").exists()


def test_incremental_gap_detection_1_to_60_recovers_middle_20_to_30_and_tail_51_to_60(tmp_path, monkeypatch):
    """Verify non-contiguous gap recovery: 1-19 & 31-50 exist; 20-30 (missing/0-byte) & 51-60 must both run."""
    import asyncio
    import json

    from manga_translator.config import Config, Translator, TranslatorConfig
    from manga_translator.utils.batch_skip import (
        input_path,
        plan_batch_inputs,
        slice_batch_indices,
    )
    from manga_translator.utils.concurrent_pipeline import ConcurrentPipeline
    from manga_translator.utils.path_manager import get_json_path

    folder_a = tmp_path / "FolderA"
    out_root = tmp_path / "output"
    all_sources = [_save_dummy_image(folder_a / f"{i:03d}.png") for i in range(1, 61)]

    # 1..19 and 31..50 already have valid non-empty outputs
    for i in list(range(1, 20)) + list(range(31, 51)):
        _save_dummy_image(out_root / "FolderA" / f"{i:03d}.png", "green")
    # Put a 0-byte corrupted file at page 25 (inside the 20..30 gap) -> must still be re-translated and overwritten
    corrupt_25 = out_root / "FolderA" / "025.png"
    corrupt_25.write_bytes(b"")

    cfg = Config(translator=TranslatorConfig(translator=Translator.openai))
    save_info = {
        "output_folder": str(out_root),
        "format": None,
        "overwrite": False,
        "input_folders": {str(folder_a)},
        "save_to_source_dir": False,
    }
    items = [(path, cfg) for path in all_sources]

    # Case 1: context_size=0 and NO JSON files — gap 20..30 and tail 51..60 MUST both be detected AND never merged into one batch
    translator_no_ctx = MangaTranslator(
        params={"translator": "none", "use_gpu": False, "filter_text_enabled": False, "context_size": 0}
    )
    plan_no_ctx = plan_batch_inputs(translator_no_ctx, items, save_info)
    expected_pending = [all_sources[i - 1] for i in list(range(20, 31)) + list(range(51, 61))]
    expected_skipped = [all_sources[i - 1] for i in list(range(1, 20)) + list(range(31, 51))]

    assert [input_path(it) for it in plan_no_ctx.pending_items] == expected_pending
    assert [ctx.image_name for ctx in plan_no_ctx.skipped_contexts] == expected_skipped
    assert len(plan_no_ctx.pending_items) == 21
    assert len(plan_no_ctx.skipped_contexts) == 39

    slices_no_ctx = slice_batch_indices(
        plan_no_ctx.pending_items,
        10,
        plan_no_ctx.resume_pages,
        plan_no_ctx.resume_order,
        source_order=plan_no_ctx.source_order,
        skipped_orders=plan_no_ctx.skipped_orders,
    )
    # Must split cleanly into [20..29] (10), [30] (1), [51..60] (10) — NEVER mixing 30 and 51!
    assert slices_no_ctx == [(0, 10), (10, 11), (11, 21)]

    # Verify _save_translated_image overwrites 0-byte 025.png even with overwrite=False, while preserving valid 001.png
    img_ok = Image.new("RGB", (8, 8), "red")
    try:
        saved_25 = translator_no_ctx._save_translated_image(
            img_ok, str(corrupt_25), all_sources[24], overwrite=False
        )
        assert saved_25 is True
        assert corrupt_25.stat().st_size > 0

        existing_01 = out_root / "FolderA" / "001.png"
        before_bytes = existing_01.read_bytes()
        skipped_01 = translator_no_ctx._save_translated_image(
            img_ok, str(existing_01), all_sources[0], overwrite=False
        )
        assert skipped_01 is None
        assert existing_01.read_bytes() == before_bytes
    finally:
        img_ok.close()
    # Restore 025.png to missing for Case 2
    corrupt_25.unlink()

    # Case 2: context_size=5 with JSON history on skipped pages + ConcurrentPipeline
    for i in (18, 19, 49, 50):
        src = all_sources[i - 1]
        jp = Path(get_json_path(src, create_dir=True))
        jp.write_text(
            json.dumps({src: {"regions": [{"text": f"orig-{i}", "translation": f"trans-{i}", "lines": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}]}}, ensure_ascii=False),
            encoding="utf-8",
        )

    translator_ctx = MangaTranslator(
        params={"translator": "none", "use_gpu": False, "filter_text_enabled": False, "context_size": 5}
    )
    plan_ctx = plan_batch_inputs(translator_ctx, items, save_info)
    translator_ctx._prepare_resume_context(plan_ctx)

    observed_batches = []

    async def fake_translate(batch, _batch_size):
        observed_batches.append((
            [os.path.basename(ctx.image_name) for ctx, _c in batch],
            [p[0]["translation"] for p in translator_ctx.all_page_translations if p],
        ))
        for ctx, _c in batch:
            name = os.path.basename(ctx.image_name)
            translator_ctx.all_page_translations.append([{"text": name, "translation": f"done-{name}"}])
        return batch

    monkeypatch.setattr(translator_ctx, "_batch_translate_contexts", fake_translate)
    pipeline = ConcurrentPipeline(translator_ctx, batch_size=10)
    try:
        # Simulate ConcurrentPipeline receiving a mixed queue batch spanning 029, 030, 051, 052
        mixed = [
            (Context(image_name=all_sources[28], text_regions=[]), cfg),
            (Context(image_name=all_sources[29], text_regions=[]), cfg),
            (Context(image_name=all_sources[50], text_regions=[]), cfg),
            (Context(image_name=all_sources[51], text_regions=[]), cfg),
        ]
        asyncio.run(pipeline._process_translation_batch(mixed))
    finally:
        pipeline._detection_executor.shutdown(wait=False)
        pipeline._translation_executor.shutdown(wait=False)
        pipeline._inpaint_executor.shutdown(wait=False)
        pipeline._render_executor.shutdown(wait=False)

    assert [b[0] for b in observed_batches] == [
        ["029.png", "030.png"],
        ["051.png", "052.png"],
    ]
    assert observed_batches[0][1] == ["trans-18", "trans-19"]
    assert "trans-49" in observed_batches[1][1] and "trans-50" in observed_batches[1][1]

    # Case 3: Folder snapshot UI progress reflects exact 39/60 before incremental run
    snapshot = build_file_catalog_snapshot([str(folder_a)], output_folder=str(out_root))
    assert snapshot.roots[0].file_count == 60
    assert snapshot.roots[0].translated_count == 39


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_same_stem_inputs_only_claim_their_own_outputs(tmp_path):
    from manga_translator.output_paths import OutputLayout
    from manga_translator.utils.batch_skip import plan_batch_inputs

    folder = tmp_path / "Vol"
    files = [_save_dummy_image(folder / name) for name in ("page.jpg", "page.png")]
    output = tmp_path / "out"
    _save_dummy_image(output / "Vol" / "page.png")
    mapping = dict.fromkeys(files, str(folder))
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    opts = dict(output_folder=str(output), input_folders={str(folder)}, overwrite=False)
    plan = plan_batch_inputs(translator, [(p, None) for p in files], opts)
    assert plan.pending_items == [(files[0], None)]
    report = build_task_audit_report(files, mapping, [], output_folder=str(output))
    assert report.succeeded_count == report.missing_count == 1
    snapshot = build_file_catalog_snapshot([str(folder)], output_folder=str(output))
    assert snapshot.roots[0].translated_count == 1
    layout = OutputLayout.from_sources(mapping)
    targets = [layout.image_path(src, str(output), "png", False) for src in files]
    assert len(set(targets)) == 2


def test_required_artifact_cannot_turn_green_after_it_disappears(tmp_path):
    page = _save_dummy_image(tmp_path / "page.png")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([page], workflow_mode="translate_json_only"))
    missing = tmp_path / "missing.json"
    for content in (None, b""):
        if content is not None:
            missing.write_bytes(content)
        assert not model.mark_file_translated(page, output_path=str(missing))
        assert not model.item_for_path(page).is_translated
        assert not model.snapshot.roots[0].translated_count
    missing.write_bytes(b"{}")
    assert model.mark_file_translated(page, output_path=str(missing)) == (page,)


def test_archive_skipped_for_missing_input_is_not_a_completed_archive(tmp_path):
    page = _save_dummy_image(tmp_path / "page.png")
    archive = str(tmp_path / "book.cbz")
    result = dict(original_path=page, skipped=True, skip_reason="missing_required_original_text")
    report = build_task_audit_report([page], {page: archive}, [result], workflow_mode="translate_json_only")
    assert report.skipped_count == 1 and not report.archive_results


@pytest.mark.parametrize("mode", ["export_original", "export_translation"])
def test_intentional_empty_template_export_survives_audit_rescan_and_incremental_plan(tmp_path, mode):
    import json

    from desktop_qt_ui.services import workflow_service
    from manga_translator.utils.batch_skip import plan_batch_inputs
    from manga_translator.utils.path_manager import (
        get_json_path,
        get_original_txt_path,
        get_translated_txt_path,
    )

    source = _save_dummy_image(tmp_path / "input.png")
    project = Path(get_json_path(source))
    project.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
    original = mode == "export_original"
    target = Path((get_original_txt_path if original else get_translated_txt_path)(source))
    target.write_bytes(b"")
    assert not OutputDirectoryIndex().find_existing_output(source, workflow_mode=mode)
    generate = workflow_service.generate_original_text if original else workflow_service.generate_translated_text
    template = tmp_path / "zero.txt"
    template.write_text("<original>|<translated>", encoding="utf-8")
    assert generate(str(project), str(template), output_path=str(target)) == str(target)
    assert target.stat().st_size == 0
    result = dict(original_path=source, output_path=str(target), success=True)
    report = build_task_audit_report([source], {}, [result], workflow_mode=mode)
    assert report.saved_files == (str(target),)
    snapshot = build_file_catalog_snapshot([source], workflow_mode=mode)
    model = FileCatalogModel()
    model.set_snapshot(snapshot)
    assert model.item_for_path(source).is_translated
    assert model.mark_file_translated(source, output_path=str(target)) == (source,)
    translator = MangaTranslator(params={
        "translator": "none", "use_gpu": False, "template": original,
        "generate_and_export": not original, "save_text": True,
    })
    plan = plan_batch_inputs(translator, [(source, None)], {"overwrite": False})
    assert plan.skipped_count == 1
    # Truncation after a later edit is not a confirmed empty export.
    old = target.stat().st_mtime_ns - 10_000_000_000
    os.utime(target, ns=(old, old))
    assert not OutputDirectoryIndex().find_existing_output(source, workflow_mode=mode)


def test_scan_with_only_a_broken_archive_shows_the_actual_error():
    failures = []
    owner = SimpleNamespace(
        _scan_request_id=7, _shutdown_started=False, _ui_log=lambda *_: None, _flush_archive_cleanup=lambda: None,
        on_scanning_error=lambda request, reason: failures.append((request, reason)),
    )
    message = "Failed to extract book.pdf: Page 2: page render failed"
    MainAppLogic.on_scanning_finished(owner, 7, {}, [], {}, {}, set(), set(), archive_errors={"book.pdf": message})
    assert failures == [(7, message)]


@pytest.mark.parametrize("ext", ["pdf", "epub"])
def test_failed_page_is_reported_and_the_next_scan_retries_the_book(tmp_path, monkeypatch, ext):
    import fitz
    from test_epub_extractor import _create_sample_epub

    from desktop_qt_ui.app_logic import FileScannerRunnable

    archive = tmp_path / f"book.{ext}"
    if ext == "pdf":
        with fitz.open() as doc:
            doc.new_page(width=32, height=32)
            doc.new_page(width=32, height=32)
            doc.save(archive)
    else:
        archive.write_bytes(_create_sample_epub())
    output = tmp_path / "out"
    output.mkdir()
    other = _save_dummy_image(tmp_path / "unrelated.png")
    scanner = FileScannerRunnable(
        [str(archive), other], set(), set(),
        SimpleNamespace(is_archive_file=lambda p: p == str(archive), validate_image_file=lambda _: True, _natural_sort_key=str),
        str(output), None, None, None,
    )
    completed = []
    scanner.signals.finished.connect(completed.append)
    render = fitz.Page.get_pixmap

    def fail_later(page, *args, **kwargs):
        if page.number:
            raise OSError("page render failed")
        return render(page, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fitz.Page, "get_pixmap", fail_later)
        scanner.run()

    assert not list(output.rglob(".extract_meta.json"))
    files, mapping, _, _, _, layout, errors = completed[0]
    assert files == [other] and "page render failed" in errors[str(archive)]
    report = build_task_audit_report(
        files, mapping, [{"original_path": other, "skipped": True}],
        output_index=OutputDirectoryIndex(layout), archive_errors=errors,
    )
    assert report.failed_count == 1 and report.skipped_count == 1
    assert report.archive_results[str(archive)]
    assert report.all_issue_entries[0].source_path == str(archive)
    pages = _scan_archive(archive, output)
    assert len(pages) == (2 if ext == "pdf" else 3)
    assert _scan_archive(archive, output) == pages


def _scan_archive(archive, output):
    from desktop_qt_ui.app_logic import FileScannerRunnable

    scanner = FileScannerRunnable(
        [str(archive)], set(), set(),
        SimpleNamespace(is_archive_file=lambda _: True, _natural_sort_key=str),
        str(output), None, None, None,
    )
    scanner.run()
    return list(scanner.file_to_folder_map)


@pytest.mark.parametrize("missing, legacy", [(1, False), (2, False), (2, True)])
@pytest.mark.parametrize("temporary", [False, True])
def test_archive_scan_recovers_incomplete_extractions_without_removing_old_files(
    tmp_path, monkeypatch, missing, legacy, temporary,
):
    from zipfile import ZipFile

    from desktop_qt_ui.utils import archive_extractor

    monkeypatch.setattr(archive_extractor.tempfile, "gettempdir", lambda: str(tmp_path))
    output = "" if temporary else tmp_path / "out"
    if output:
        output.mkdir()
    archive = tmp_path / "book.cbz"
    with ZipFile(archive, "w") as book:
        for name in ("one.png", "two.png"):
            book.write(_save_dummy_image(tmp_path / name), name)
    first = [Path(p) for p in _scan_archive(archive, output)]
    assert len(first) == 2
    folder = first[0].parent
    meta_path = folder / ".extract_meta.json"
    if legacy:
        data = json.loads(meta_path.read_bytes())
        del data["image_names"]
        del data["archive_version"]
        meta_path.write_text(json.dumps(data), encoding="utf-8")
    original_meta = meta_path.read_bytes()
    for page in first[:missing]:
        page.rename(tmp_path / page.name)
    monkeypatch.setattr(
        archive_extractor, "_clear_extract_output_dir", lambda *_: pytest.fail("must preserve the old cache"),
    )
    next_pages = _scan_archive(archive, output)
    assert {Path(p).name for p in next_pages} == {p.name for p in first}
    assert all(Path(p).is_file() and Path(p).parent != folder for p in next_pages)
    assert all(p.is_file() for p in first[missing:])
    assert (folder / ".extract_meta.json").read_bytes() == original_meta
    assert _scan_archive(archive, output) == next_pages
    if temporary:
        calls = []
        monkeypatch.setattr(archive_extractor.shutil, "rmtree", lambda path, **kwargs: calls.append(Path(path)))
        active = Path(next_pages[0]).parent
        archive_extractor.cleanup_archive_temp(str(archive), extracted_dir=str(active))
        assert calls == [active]


@pytest.mark.parametrize("temporary", [False, True])
def test_in_place_archive_change_with_identical_size_and_time_reloads_pages(tmp_path, monkeypatch, temporary):
    from zipfile import ZipFile

    from desktop_qt_ui.utils import archive_extractor

    monkeypatch.setattr(archive_extractor.tempfile, "gettempdir", lambda: str(tmp_path))
    output = "" if temporary else tmp_path / "out"
    if output:
        output.mkdir()
    archive = tmp_path / "book.cbz"
    source = tmp_path / "page.bmp"

    def rewrite(color):
        Image.new("RGB", (12, 15), color).save(source)
        with ZipFile(archive, "w") as book:
            book.write(source, source.name)
        os.utime(archive, (1600000000, 1600000000))
        info = archive.stat()
        return info.st_ino, info.st_size, info.st_mtime_ns

    before = rewrite("red")
    first, = _scan_archive(archive, output)
    original = Path(first).read_bytes()
    assert rewrite("blue") == before
    second, = _scan_archive(archive, output)
    assert Path(second).read_bytes() == source.read_bytes() != original
    assert Path(first).read_bytes() == original

    # A cache hit must not read the archive again for each older extraction.
    calls = []
    digest = archive_extractor.archive_digest

    def count_reads(path, cancelled=None):
        calls.append(path)
        return digest(path, cancelled)

    monkeypatch.setattr(archive_extractor, "archive_digest", count_reads)
    assert _scan_archive(archive, output) == [second]
    assert calls == [str(archive)]


def test_archive_scan_can_stop_while_reading_the_digest(tmp_path):
    from desktop_qt_ui.utils.archive_extractor import archive_digest

    archive = tmp_path / "book.cbz"
    archive.write_bytes(b"contents")
    with pytest.raises(InterruptedError, match="cancelled"):
        archive_digest(str(archive), cancelled=lambda: True)


def test_replacing_an_archive_preserves_the_old_reports_extracted_page(tmp_path, monkeypatch):
    from zipfile import ZipFile

    from desktop_qt_ui.utils import archive_extractor
    from manga_translator.output_paths import OutputLayout

    output = tmp_path / "out"
    output.mkdir()
    archive = tmp_path / "book.cbz"
    source = tmp_path / "page.png"

    def scan():
        page, = _scan_archive(archive, output)
        return page

    def replace(color, comment):
        Image.new("RGB", (12, 15), color).save(source)
        with ZipFile(archive, "w") as book:
            book.write(source, source.name)
            book.comment = comment
        os.utime(archive, (1600000000, 1600000000))

    monkeypatch.setattr(
        archive_extractor, "_clear_extract_output_dir", lambda *_: pytest.fail("must keep extracted originals"),
    )
    replace("red", b"")
    first = scan()
    assert scan() == first
    meta_path = Path(first).parent / ".extract_meta.json"
    legacy = json.loads(meta_path.read_bytes())
    del legacy["archive_version"]
    del legacy["image_names"]
    meta_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert scan() == first
    sources = {first: str(archive)}
    layout = OutputLayout.from_sources(sources)
    layout.capture_source(first)
    report = build_task_audit_report(
        [first], sources, [{"original_path": first, "success": False, "error": "retry"}],
        output_index=OutputDirectoryIndex(layout),
    )
    previous = Path(first).read_bytes()
    replace("blue", b"second archive")
    second = scan()
    assert second != first and scan() == second
    assert Path(second).read_bytes() != previous
    exported = export_failed_files(report, str(tmp_path / "export"))
    assert exported.copied_count == 1
    assert Path(exported.copied_files[0][1]).read_bytes() == previous


@pytest.mark.parametrize("kind", ["archive", "folder", "loose"])
def test_failure_export_rejects_replaced_original(tmp_path, kind):
    from services.task_audit_service import OutputDirectoryIndex

    from manga_translator.output_paths import OutputLayout

    root = {"archive": str(tmp_path / "book.cbz"), "folder": str(tmp_path / "extracted"), "loose": None}[kind]
    source = _save_dummy_image(tmp_path / "extracted" / "page.png")
    layout = OutputLayout.from_sources({source: root})
    layout.capture_source(source)
    report = build_task_audit_report(
        [source], {source: root}, [{"original_path": source, "success": False, "error": "retry"}],
        output_index=OutputDirectoryIndex(layout),
    )
    assert export_failed_files(report, str(tmp_path / "first")).copied_count == 1
    Image.new("RGB", (19, 24), "red").save(source)
    changed = export_failed_files(report, str(tmp_path / "second"))
    assert not changed.copied_files and changed.errors


def test_archive_cache_distinguishes_same_name_and_timestamp(tmp_path, monkeypatch):
    from desktop_qt_ui.utils import archive_extractor

    monkeypatch.setattr(archive_extractor.tempfile, "gettempdir", lambda: str(tmp_path))
    caches = []
    for series in ("a", "b"):
        path = tmp_path / series / "book.cbz"
        path.parent.mkdir()
        path.write_bytes(b"archive")
        os.utime(path, (1600000000, 1600000000))
        caches.append(archive_extractor.get_temp_extract_dir(str(path)))
    assert caches[0] != caches[1]
    # A new archive with a preserved timestamp must not reuse a directory
    # whose pages are still held by a previous report.
    path.write_bytes(b"another archive")
    os.utime(path, (1600000000, 1600000000))
    second = archive_extractor.get_temp_extract_dir(str(path))
    assert second != caches[-1]
    replacement = path.with_suffix(".new")
    replacement.write_bytes(b"another edition")
    assert replacement.stat().st_size == path.stat().st_size
    os.utime(replacement, (1600000000, 1600000000))
    replacement.replace(path)
    assert archive_extractor.get_temp_extract_dir(str(path)) != second


@pytest.mark.parametrize("mode", ["export_original", "export_translation", "translate_json_only"])
def test_audited_archive_accepts_aggregate_completion_without_a_page_path(tmp_path, mode):
    folder = tmp_path / "series"
    folder.mkdir()
    archive = folder / "vol.cbz"
    archive.write_bytes(b"volume")
    page = _save_dummy_image(folder / "page.png")
    snapshot = build_file_catalog_snapshot([str(folder)], workflow_mode=mode)
    assert snapshot.with_file_translated(page) is snapshot
    done = snapshot.with_archive_results({str(archive): None})
    assert done.roots[0].translated_count == 1
    assert next(child for child in done.roots[0].children if child.path == str(archive)).translated_count == 1


def test_archive_result_survives_unrelated_selection_but_not_replacement_or_removal(tmp_path):
    from ui.main_window import MainWindow

    archive = tmp_path / "volume.cbz"
    archive.write_bytes(b"one")
    cover = _save_dummy_image(tmp_path / "cover.png")
    snapshots = []
    window = SimpleNamespace(
        _file_catalog_snapshot=build_file_catalog_snapshot([str(archive)]),
        _archive_results={str(archive): None}, _pending_task_failure_markers={},
        _main_catalog_generation=7, _pending_editor_open=None, editor_view=None,
        _request_main_file_snapshot=lambda: None,
        main_view=SimpleNamespace(file_list=SimpleNamespace(set_snapshot=snapshots.append)),
    )

    def rescan(paths):
        MainWindow._on_file_sources_changed(window)
        MainWindow._on_main_catalog_ready(window, "main", 7, build_file_catalog_snapshot(paths))
        return next((node for node in snapshots[-1].roots if node.path == str(archive)), None)

    assert rescan([str(archive), cover]).translated_count == 1
    assert window._archive_results == {str(archive): None}
    old_mtime = archive.stat().st_mtime_ns
    replacement = tmp_path / "new.cbz"
    replacement.write_bytes(b"two")
    os.utime(replacement, ns=(old_mtime, old_mtime))
    replacement.replace(archive)
    assert rescan([str(archive), cover]).translated_count == 0
    assert not window._archive_results
    window._archive_results = {str(archive): "error"}
    rescan([cover])
    assert not window._archive_results
    assert not rescan([str(archive), cover]).failed_count


def test_editor_receives_extracted_page_completion_outside_main_catalog(tmp_path):
    from ui.main_window import MainWindow

    source = _save_dummy_image(tmp_path / "unpacked" / "page.png")
    output = _save_dummy_image(tmp_path / "out" / "page.png")
    events = []
    window = SimpleNamespace(
        main_view=SimpleNamespace(file_list=SimpleNamespace(mark_file_translated=lambda *_a, **_k: ())),
        editor_logic=SimpleNamespace(on_file_translated=lambda path, **kw: events.append((path, kw))),
    )
    MainWindow._on_file_translated(window, {"source_path": source, "output_path": output})
    assert events == [(source, {"output_path": output, "json_path": None})]


def test_forced_format_reserves_generated_names_across_flat_sources(tmp_path):
    from manga_translator.output_paths import OutputLayout

    paths = [_save_dummy_image(tmp_path / name) for name in (
        "a/page.jpg.png", "b/page.jpg", "b/page.png", "a/page.jpg_2.png",
    )]
    targets = []
    for ordering in (paths, list(reversed(paths))):
        layout = OutputLayout.from_sources(dict.fromkeys(ordering))
        targets.append([layout.image_path(p, str(tmp_path / "out"), "png", False) for p in paths])
    assert targets[0] == targets[1]
    assert len(set(targets[0])) == len(paths)
    assert Path(targets[0][0]).name == "page.jpg.png"


def test_cross_format_skip_requires_source_provenance(tmp_path):
    from manga_translator.utils.batch_skip import plan_batch_inputs

    source = _save_dummy_image(tmp_path / "src" / "page.jpg")
    other = _save_dummy_image(tmp_path / "previous" / "page.png")
    out = tmp_path / "out"
    image = _save_dummy_image(out / "page.png")
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    info = dict(output_folder=str(out), overwrite=False)
    for mapped, expected in ((None, 0), (other, 0), (source, 1)):
        if mapped:
            (out / "translation_map.json").write_text(json.dumps({image: mapped}), encoding="utf-8")
        assert plan_batch_inputs(translator, [(source, None)], info).skipped_count == expected
        report = build_task_audit_report([source], {}, [], output_folder=str(out))
        assert report.succeeded_count == expected
        assert build_file_catalog_snapshot([source], output_folder=str(out)).roots[0].translated_count == expected


def test_overwrite_accepts_coarse_timestamp_only_after_observed_change(tmp_path):
    from services.task_audit_service import capture_output_versions

    from manga_translator.output_paths import OutputLayout

    files = [_save_dummy_image(tmp_path / "input" / f"{i}.png") for i in range(4)]
    out = tmp_path / "out"
    out.mkdir()
    targets = [out / Path(p).name for p in files]
    for target in targets[:2]:
        _save_dummy_image(target, "red")
        os.utime(target, (100, 100))
    layout = OutputLayout.from_sources(dict.fromkeys(files))
    options = {"output_layout": layout, "output_folder": str(out), "overwrite": True}
    capture_output_versions(files, options, "normal")
    for target in targets[1:]:
        staged = out / "replacement.png"
        Image.new("RGB", (8, 13), "blue").save(staged)
        os.utime(staged, (100, 100))
        os.replace(staged, target)
    os.utime(targets[-1], (90, 90))
    minimum = 101_900_000_000
    index = OutputDirectoryIndex(layout)
    for i, source in enumerate(files):
        found = index.find_existing_output(source, output_folder=str(out), min_mtime_ns=minimum)
        assert bool(found) == (i in (1, 2))
    for results in ([], [
        dict(success=True, original_path=src, output_path=str(target)) for src, target in zip(files, targets)
    ]):
        audit = build_task_audit_report(
            files, {}, results, output_folder=str(out), output_index=index, min_output_mtime_ns=minimum,
        )
        assert audit.saved_files == tuple(str(p) for p in targets[1:3])
        assert [e.source_path for e in audit.all_issue_entries] == [files[0], files[3]]


def test_editor_reuses_disambiguated_targets_and_never_overwrites_source(tmp_path):
    from services.export_service import ExportService

    from manga_translator.output_paths import OutputLayout
    from manga_translator.utils.path_manager import get_json_path

    sources = [_save_dummy_image(tmp_path / name) for name in ("page.png", "page.jpg")]
    out = tmp_path / "result"
    out.mkdir()
    service = ExportService()
    options = dict(cli={"format": "png"}, app={"last_output_path": str(out)})
    layout = OutputLayout.from_sources(dict.fromkeys(sources))
    expected = [layout.image_path(p, str(out), "png", False) for p in sources]
    assert [service.build_output_path(options, p) for p in sources] == expected
    target = out / "page.jpg_2.png"
    project = Path(get_json_path(sources[1]))
    project.write_text(json.dumps({sources[1]: {
        "regions": [], "last_export_dir": str(out), "last_output_path": str(target),
    }}), encoding="utf-8")
    assert service.build_output_path(options, sources[1]) == str(target)
    service.save_editor_project(sources[1], [], None, options)
    assert service.build_output_path(options, sources[1]) == str(target)
    options["cli"]["format"] = "webp"
    assert service.build_output_path(options, sources[1]) == layout.image_path(sources[1], str(out), "webp", False)
    assert service.build_output_path({}, sources[0]) == str(tmp_path / "manga_translator_work" / "result" / "page.png")


@pytest.mark.parametrize("original", [True, False])
def test_empty_export_marker_conflict_preserves_previous_text(tmp_path, original):
    from services.workflow_service import (
        generate_original_text,
        generate_translated_text,
    )

    project = tmp_path / "project.json"
    project.write_text(json.dumps({"page": {"regions": []}}), encoding="utf-8")
    output = tmp_path / "page.txt"
    output.write_bytes(b"previous translation")
    marker = tmp_path / ".page.txt.mt-empty"
    marker.mkdir()
    generate = generate_original_text if original else generate_translated_text
    template = tmp_path / "zero.txt"
    template.write_text("<original>|<translated>", encoding="utf-8")
    assert generate(str(project), str(template), output_path=str(output)).startswith("Error writing")
    assert output.read_bytes() == b"previous translation"
    assert marker.is_dir()


def test_poll_and_hook_keep_aliases_and_thumbnail_versions_in_sync(tmp_path):
    source = _save_dummy_image(tmp_path / "source.png")
    alias = _save_dummy_image(tmp_path / "alias" / "translated.png")
    (tmp_path / "alias" / "translation_map.json").write_text(json.dumps({alias: source}), encoding="utf-8")
    output = _save_dummy_image(tmp_path / "out" / "page.png")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source, alias]))
    for timestamp in (30, 33, 42):
        os.utime(output, (timestamp, timestamp))
        if timestamp == 42:
            changed = model.mark_file_translated(source, output_path=output)
        else:
            changed = model.sync_output_paths({source: output})
        assert set(changed) == {source, alias}
        for node in model.snapshot.roots:
            item = model.item_for_path(node.path)
            assert item.is_translated and node.translated_count == 1
            assert item.output_mtime_ns == node.output_mtime_ns == timestamp * 1_000_000_000


def test_failure_marker_survives_adding_other_files_and_expires_on_source_change(tmp_path):
    from ui.main_window import MainWindow

    page = _save_dummy_image(tmp_path / "a.png")
    added = _save_dummy_image(tmp_path / "b.png")
    out = tmp_path / "out"
    _save_dummy_image(out / "a.png")
    snapshots = []
    window = SimpleNamespace(
        _file_catalog_snapshot=build_file_catalog_snapshot([page]), _archive_results={},
        _pending_task_failure_markers={os.path.normcase(page): "save failed"},
        _main_catalog_generation=7, _pending_editor_open=None, editor_view=None,
        _request_main_file_snapshot=lambda: None,
        main_view=SimpleNamespace(file_list=SimpleNamespace(set_snapshot=snapshots.append)),
    )

    def rescan():
        MainWindow._on_file_sources_changed(window)
        snapshot = build_file_catalog_snapshot([page, added], output_folder=str(out))
        MainWindow._on_main_catalog_ready(window, "main", 7, snapshot)
        return snapshots[-1].roots[0]

    assert rescan().failed
    Path(page).write_bytes(b"replacement")
    assert not rescan().failed and not window._pending_task_failure_markers


def test_archive_cleanup_targets_captured_cache_and_refuses_other_directories(tmp_path, monkeypatch):
    from desktop_qt_ui.utils import archive_extractor

    monkeypatch.setattr(archive_extractor.tempfile, "gettempdir", lambda: str(tmp_path))
    archive = tmp_path / "file.cbz"
    archive.write_bytes(b"archive")
    os.utime(archive, (100, 100))
    captured = Path(archive_extractor.get_temp_extract_dir(str(archive)))
    captured.mkdir()
    os.utime(archive, (101, 101))
    current = Path(archive_extractor.get_temp_extract_dir(str(archive)))
    current.mkdir()
    calls = []
    monkeypatch.setattr(archive_extractor.shutil, "rmtree", lambda path, **kwargs: calls.append(Path(path)))
    owner = SimpleNamespace(_ui_log=lambda *_: None)
    MainAppLogic._cleanup_archive_paths(owner, {str(archive): str(captured)})
    assert calls == [captured]
    MainAppLogic._cleanup_archive_paths(owner, {str(archive): str(tmp_path)})
    assert calls == [captured]


def test_editor_reuses_own_single_page_output_despite_unselected_sibling(tmp_path):
    from services.export_service import ExportService

    from manga_translator.output_paths import OutputLayout
    from manga_translator.utils.path_manager import get_json_path

    source, sibling = [_save_dummy_image(tmp_path / name) for name in ("page.jpg", "page.png")]
    out = tmp_path / "out"
    out.mkdir()
    service = ExportService()
    options = dict(cli={"format": "png"}, app={"last_output_path": str(out)})
    target = OutputLayout.from_sources({source: None}).image_path(source, str(out), "png", False)
    assert target == str(out / "page.png")
    _save_dummy_image(Path(target))
    project = Path(get_json_path(source))
    info = {"regions": [], "last_export_dir": str(out), "last_output_path": target}
    project.write_text(json.dumps({source: info}), encoding="utf-8")
    # A historical path alone cannot authorize replacing an occupied alternate.
    assert service.build_output_path(options, source) == str(out / "page.jpg.png")
    # A different page's metadata and an explicitly conflicting map are not proof of ownership.
    separate = str(out / "page.jpg.png")
    project.write_text(json.dumps({sibling: info}), encoding="utf-8")
    assert service.build_output_path(options, source) == separate
    project.write_text(json.dumps({source: info}), encoding="utf-8")
    (out / "translation_map.json").write_text(json.dumps({target: sibling}), encoding="utf-8")
    assert service.build_output_path(options, source) == separate
    (out / "translation_map.json").write_text(json.dumps({target: source}), encoding="utf-8")
    assert service.build_output_path(options, source) == target
    options["cli"]["format"] = "webp"
    assert service.build_output_path(options, source) == str(out / "page.jpg.webp")


def test_editor_never_uses_unowned_occupied_history_as_an_alternate_target(tmp_path):
    from services.export_service import ExportService

    from manga_translator.utils.path_manager import get_json_path

    source = _save_dummy_image(tmp_path / "page.jpg")
    out = tmp_path / "out"
    out.mkdir()
    other = out / "page.jpg_2.png"
    Path(get_json_path(source)).write_text(json.dumps({source: {
        "regions": [], "last_export_dir": str(out), "last_output_path": str(other),
    }}), encoding="utf-8")
    editor = ExportService()
    config = {"cli": {"format": "png"}, "app": {"last_output_path": str(out)}}
    earlier = editor.build_output_path(config, source)
    assert earlier == str(other)
    _save_dummy_image(other)
    before = other.read_bytes()
    assert editor.build_output_path(config, source) == str(out / "page.png")
    with pytest.raises(FileExistsError):
        editor._save_rendered_image(Image.new("RGB", (8, 6)), earlier, config, source_path=source)
    assert other.read_bytes() == before
    (out / "translation_map.json").write_text(json.dumps({earlier: source}), encoding="utf-8")
    assert editor.build_output_path(config, source) == earlier


def test_editor_later_sibling_reserves_a_previously_numbered_target(tmp_path):
    from services.export_service import ExportService

    from manga_translator.utils.path_manager import get_json_path

    first = _save_dummy_image(tmp_path / "page.jpg")
    _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    out.mkdir()
    previous = out / "page.jpg_2.png"
    Path(get_json_path(first)).write_text(json.dumps({first: {
        "regions": [], "last_export_dir": str(out), "last_output_path": str(previous),
    }}), encoding="utf-8")
    service = ExportService()
    config = {"cli": {"format": "png"}, "app": {"last_output_path": str(out)}}
    assert service.build_output_path(config, first) == str(previous)
    other = _save_dummy_image(tmp_path / previous.name)
    assert service.build_output_path(config, other) == str(previous)
    assert service.build_output_path(config, first) != str(previous)


def test_future_dated_unmodified_output_is_not_a_current_save(tmp_path):
    from manga_translator.output_paths import OutputLayout, valid_output

    target = tmp_path / "out.png"
    _save_dummy_image(target, "red")
    os.utime(target, (9999, 9999))
    layout = OutputLayout()
    layout.capture_output(str(target))
    assert not valid_output(str(target), 500_000_000_000, layout=layout)
    _save_dummy_image(target, "blue")
    assert valid_output(str(target), 500_000_000_000, layout=layout)


def test_failed_marker_creation_can_be_retried_without_replacing_earlier_text(tmp_path, monkeypatch):
    import builtins
    from unittest.mock import MagicMock

    from manga_translator.output_paths import valid_output, write_text_export

    output = tmp_path / "result.txt"
    output.write_bytes(b"earlier text")
    marker = tmp_path / ".result.txt.mt-empty"
    original = builtins.open

    def wrap(path, mode="r", *args, **kwargs):
        file = original(path, mode, *args, **kwargs)
        if Path(path) != marker or mode != "xb":
            return file
        broken = MagicMock()
        broken.__enter__.return_value.write.side_effect = OSError("disk full")
        broken.__exit__.side_effect = lambda *_: file.close()
        return broken

    with monkeypatch.context() as active:
        active.setattr(builtins, "open", wrap)
        with pytest.raises(OSError):
            write_text_export(str(output), "")
    assert not marker.exists()
    assert output.read_bytes() == b"earlier text"
    write_text_export(str(output), "")
    assert valid_output(str(output), text_output=True)


@pytest.mark.parametrize("poll", [True, False])
def test_inflight_catalog_cannot_erase_active_success_but_new_context_can(tmp_path, poll):
    page = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([page], output_folder=str(out)))
    model.prepare_for_task_run([page], overwrite=True)
    stale = build_file_catalog_snapshot([page], output_folder=str(out))
    result = _save_dummy_image(out / "page.png")
    if poll:
        model.sync_output_paths({page: result})
    else:
        model.mark_file_translated(page, output_path=result)
    for _ in range(2):
        model.set_snapshot(stale)
        assert model.item_for_path(page).is_translated
        assert model.snapshot.roots[0].output_path == result
        assert model.snapshot.roots[0].translated_count == 1
    model.finish_task_run()
    model.set_snapshot(build_file_catalog_snapshot([page], output_folder=str(tmp_path / "new")))
    assert not model.item_for_path(page).is_translated


def test_task_reports_use_the_current_scan_instead_of_the_preceding_catalog(tmp_path):
    from ui.main_window import MainWindow

    from manga_translator.output_paths import OutputLayout, path_key

    archive = tmp_path / "volume.cbz"
    image = tmp_path / "page.png"
    archive.write_bytes(b"old")
    _save_dummy_image(image)
    sources = [str(archive), str(image)]
    before = build_file_catalog_snapshot(sources)
    archive.write_bytes(b"replacement archive")
    image.write_bytes(b"replacement page")
    layout = OutputLayout()
    for source in sources:
        layout.capture_source(source)
    window = SimpleNamespace(
        _file_catalog_snapshot=before, _archive_results={str(archive): None},
        _pending_task_failure_markers={path_key(str(image)): "failed"},
        _task_source_versions=layout.source_versions,
        _main_catalog_generation=7, _pending_editor_open=None, editor_view=None,
        main_view=SimpleNamespace(file_list=SimpleNamespace(set_snapshot=lambda *_: None)),
    )
    MainWindow._on_main_catalog_ready(window, "main", 7, build_file_catalog_snapshot(sources))
    assert window._archive_results and window._pending_task_failure_markers
    image.write_bytes(b"newer image")
    archive.write_bytes(b"newer archive")
    MainWindow._on_main_catalog_ready(window, "main", 7, build_file_catalog_snapshot(sources))
    assert not window._archive_results and not window._pending_task_failure_markers


def test_empty_text_follows_the_same_target_as_nonempty_export(tmp_path, monkeypatch):
    from manga_translator.output_paths import valid_output, write_text_export

    target = tmp_path / "shared" / "page.txt"
    target.parent.mkdir()
    target.write_text("previous", encoding="utf-8")
    alias = tmp_path / "export.txt"
    try:
        alias.symlink_to(target)
        linked = True
    except OSError:
        # Windows may restrict symbolic link creation. Still exercise the
        # publication and marker paths after resolving a linked destination.
        linked = False
        realpath = os.path.realpath

        def resolve(path, **kwargs):
            return str(target) if Path(path) == alias else realpath(path, **kwargs)

        monkeypatch.setattr(os.path, "realpath", resolve)
    write_text_export(str(alias), "")
    assert target.read_bytes() == b""
    assert valid_output(str(target), text_output=True)
    if linked:
        assert alias.is_symlink() and valid_output(str(alias), text_output=True)
    write_text_export(str(alias), "edited")
    assert target.read_text(encoding="utf-8") == "edited"
    assert alias.is_symlink() if linked else not alias.exists()


@pytest.mark.parametrize("old_key", ["/moved/book/page.jpg", r"C:\moved\book\page.jpg"])
def test_editor_uses_a_moved_project_only_for_its_full_filename(tmp_path, old_key):
    from services.export_service import ExportService

    from manga_translator.utils.path_manager import get_json_path

    source = _save_dummy_image(tmp_path / "page.jpg")
    out = tmp_path / "previous"
    out.mkdir()
    global_dir = tmp_path / "global"
    global_dir.mkdir()
    project = Path(get_json_path(source))
    settings = {"app": {"last_output_path": str(global_dir)}, "cli": {"format": "png"}}
    info = {"regions": [], "last_export_dir": str(out), "last_output_path": str(out / "page.jpg_2.png")}
    service = ExportService()
    project.write_text(json.dumps({old_key: info}), encoding="utf-8")
    assert service.build_output_path(settings, source) == str(out / "page.jpg_2.png")
    project.write_text(json.dumps({old_key.replace(".jpg", ".png"): info}), encoding="utf-8")
    assert service.build_output_path(settings, source) == str(global_dir / "page.png")


def test_replay_only_updates_the_alias_with_the_same_source_version(tmp_path):
    source = _save_dummy_image(tmp_path / "source.png")
    alias = _save_dummy_image(tmp_path / "other" / "page.png")
    (tmp_path / "other" / "translation_map.json").write_text(json.dumps({alias: source}), encoding="utf-8")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source, alias]))
    model.prepare_for_task_run([source, alias], overwrite=True)
    result = _save_dummy_image(tmp_path / "out" / "page.png")
    assert set(model.mark_file_translated(source, output_path=result)) == {source, alias}
    Image.new("RGB", (15, 12), "red").save(alias)
    refreshed = build_file_catalog_snapshot([source, alias])
    model.set_snapshot(refreshed)
    assert model.item_for_path(source).is_translated
    pages = {node.path: node for node in model.snapshot.roots}
    assert pages[source].output_path == result
    assert pages[alias] == next(node for node in refreshed.roots if node.path == alias)
    assert not model.item_for_path(alias).is_translated


@pytest.mark.parametrize("extension", ["png", "jpg"])
def test_unreadable_nonempty_image_is_not_a_skip_or_a_success(tmp_path, extension):
    from manga_translator.utils.batch_skip import plan_batch_inputs

    name = "page." + extension
    source = _save_dummy_image(tmp_path / "src" / name)
    out = tmp_path / "out"
    target = Path(_save_dummy_image(out / name))
    target.write_bytes(target.read_bytes()[:24])
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    info = dict(output_folder=str(out), overwrite=False)
    assert not plan_batch_inputs(translator, [(source, None)], info).skipped_count
    assert not build_file_catalog_snapshot([source], output_folder=str(out)).roots[0].translated_count
    for results in ([], [dict(success=True, original_path=source, output_path=str(target))]):
        report = build_task_audit_report([source], {}, results, output_folder=str(out))
        assert report.missing_count == 1 and not report.saved_files


def test_future_dated_alternate_is_not_proof_of_an_overwrite(tmp_path):
    from services.task_audit_service import capture_output_versions

    from manga_translator.output_paths import OutputLayout

    source = _save_dummy_image(tmp_path / "src" / "page.jpg")
    out = tmp_path / "out"
    other = _save_dummy_image(out / "page.png")
    os.utime(other, (9999, 9999))
    (out / "translation_map.json").write_text(json.dumps({other: source}), encoding="utf-8")
    layout = OutputLayout.from_sources({source: None})
    capture_output_versions([source], dict(output_layout=layout, output_folder=str(out), overwrite=True), "normal")
    index = OutputDirectoryIndex(layout)
    assert index.find_existing_output(source, output_folder=str(out)) == other
    for results in ([], [dict(success=True, original_path=source, output_path=other)]):
        audit = build_task_audit_report(
            [source], {}, results, output_folder=str(out), output_index=index, min_output_mtime_ns=1_000_000_000,
        )
        assert audit.missing_count == 1 and not audit.saved_files


def test_freshness_uses_the_expected_spelling_on_case_insensitive_posix(tmp_path, monkeypatch):
    from manga_translator.output_paths import OutputFileIndex, OutputLayout

    original = _save_dummy_image(tmp_path / "Page.png")
    alias = str(tmp_path / "page.png")
    if not os.path.exists(alias):
        os.link(original, alias)
    os.utime(original, (9999, 9999))
    monkeypatch.setattr(os.path, "normcase", lambda path: str(path))
    # The simulated volume returns one stored spelling, despite accepting both.
    from manga_translator.output_paths import filename_bucket

    monkeypatch.setattr(OutputFileIndex, "_scan", lambda self, directory: {filename_bucket("Page"): [original]})
    layout = OutputLayout()
    layout.capture_output(alias)
    index = OutputFileIndex()
    assert index.find(alias, layout=layout) == original
    assert index.find(alias, min_mtime_ns=1_000_000_000, layout=layout) is None
    source = _save_dummy_image(tmp_path / "source.jpg")
    foreign = _save_dummy_image(tmp_path / "foreign.jpg")
    (tmp_path / "translation_map.json").write_text(json.dumps({original: source}), encoding="utf-8")
    assert index.belongs_to(alias, source, require_map=True)
    assert not index.belongs_to(alias, foreign)
    from manga_translator.output_paths import valid_output

    assert valid_output(original, layout=layout, verified_only=True)
    Image.new("RGB", (5, 5), "blue").save(original)
    assert not valid_output(original, layout=layout, verified_only=True)


def test_worker_audits_and_gui_reuses_only_verified_image_versions(tmp_path, monkeypatch):
    from desktop_qt_ui.app_logic import TranslationRunnable
    from manga_translator import output_paths
    from manga_translator.output_paths import OutputLayout

    source = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    target = _save_dummy_image(out / "page.png")
    layout = OutputLayout.from_sources({source: None})
    results = [dict(original_path=source, output_path=target, success=True)]
    events, completed = [], []
    worker = SimpleNamespace(
        _is_running=True, output_layout=layout,
        audit_options=dict(submitted_files=[source], file_to_folder_map={}, output_folder=str(out),
                           output_index=OutputDirectoryIndex(layout)),
        signals=SimpleNamespace(
            finished=SimpleNamespace(emit=events.append),
            file_completed=SimpleNamespace(emit=completed.append),
        ),
    )
    event = {"source_path": source, "output_path": target}
    TranslationRunnable._emit_file_completed(worker, event)
    assert completed == [event]
    output_paths._readable_image.cache_clear()

    def no_second_decode(*args):
        pytest.fail("the confirmed image version was already decoded by the worker")

    monkeypatch.setattr(output_paths, "check_image", no_second_decode)
    TranslationRunnable._emit_finished(worker, results)
    ((returned, report),) = events
    assert returned == results and report.saved_files == (target,)
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source]))
    model.prepare_for_task_run([source], overwrite=True, output_layout=layout)
    assert model.mark_file_translated(source, output_path=target) == (source,)
    Path(target).write_bytes(b"unverified replacement")
    assert not model.sync_output_paths({source: target})
    assert not model.mark_file_translated(source, output_path=target)


@pytest.mark.parametrize("other_filename", ["page.jpg", "page.png"])
def test_separate_runs_cannot_use_an_exact_name_owned_by_another_source(tmp_path, other_filename):
    from services.export_service import ExportService

    from manga_translator.output_paths import OutputLayout
    from manga_translator.utils.batch_skip import plan_batch_inputs

    other = _save_dummy_image(tmp_path / "first" / other_filename)
    current = _save_dummy_image(tmp_path / "second" / "page.png")
    out = tmp_path / "out"
    occupied = _save_dummy_image(out / "page.png", "blue")
    mapping = out / "translation_map.json"
    mapping.write_text(json.dumps({occupied: other}), encoding="utf-8")
    info = dict(output_folder=str(out), overwrite=False, output_layout=OutputLayout.from_sources({current: None}))
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False})
    assert not plan_batch_inputs(translator, [(current, None)], info).skipped_count
    assert not build_file_catalog_snapshot([current], output_folder=str(out)).roots[0].translated_count
    destination = translator._calculate_output_path(current, info, create_dir=False)
    assert destination != occupied
    assert ExportService().build_output_path({"app": {"last_output_path": str(out)}}, current) == destination
    assert translator._save_translated_image(Image.new("RGB", (5, 5)), destination, current, overwrite=False)
    assert plan_batch_inputs(translator, [(current, None)], info).skipped_count == 1
    assert json.loads(mapping.read_bytes()) == {occupied: other, destination: current}
    assert build_task_audit_report([current], {}, [], output_folder=str(out)).saved_files == (destination,)


@pytest.mark.parametrize("poll", [False, True])
def test_new_scan_does_not_replay_removed_output_during_active_task(tmp_path, poll, monkeypatch):
    from manga_translator import output_paths

    source = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source], output_folder=str(out)))
    model.prepare_for_task_run([source], overwrite=True)
    target = _save_dummy_image(out / "page.png")
    if poll:
        model.sync_output_paths({source: target})
    else:
        model.mark_file_translated(source, output_path=target)
    assert model.item_for_path(source).is_translated
    Path(target).rename(out / "removed.png")
    refreshed = build_file_catalog_snapshot([source], output_folder=str(out))
    monkeypatch.setattr(output_paths, "check_image", lambda _: pytest.fail("GUI decoded an image"))
    model.set_snapshot(refreshed)
    assert not model.item_for_path(source).is_translated
    assert not model.snapshot.roots[0].output_path


@pytest.mark.parametrize("state", ["old", "gone", "truncated", "foreign"])
def test_audit_rechecks_skipped_outputs_without_applying_the_overwrite_cutoff(tmp_path, state):
    source = _save_dummy_image(tmp_path / "page.png")
    out = tmp_path / "out"
    target = _save_dummy_image(out / "page.png")
    os.utime(target, (10, 10))
    result = dict(original_path=source, output_path=target, success=True, skipped=True, skip_reason="existing_output")
    if state == "gone":
        Path(target).rename(out / "removed.png")
    if state == "truncated":
        Path(target).write_bytes(b"broken")
    if state == "foreign":
        (out / "translation_map.json").write_text(
            json.dumps({target: str(tmp_path / "other.png")}), encoding="utf-8",
        )
    report = build_task_audit_report(
        [source], {}, [result], output_folder=str(out), min_output_mtime_ns=20_000_000_000,
    )
    assert report.skipped_count == int(state == "old")
    assert report.missing_count == int(state != "old")
    assert not report.failed_count and not report.saved_files


def test_folder_progress_renders_a_single_failure_even_after_199_successes(tmp_path, request):
    folder = tmp_path / "chapter"
    _save_dummy_image(folder / "01.png")
    workspace = managed_widget(request, FileWorkspace())
    workspace.set_snapshot(build_file_catalog_snapshot([str(folder)]))
    item = workspace.catalog_model.item_for_path(str(folder))
    item.file_count, item.translated_count, item.failed_count = 200, 199, 1
    view = workspace.view
    option = QStyleOptionViewItem()
    option.rect, option.font = QRect(0, 0, 600, 44), view.font()
    canvas = QImage(600, 44, QImage.Format.Format_ARGB32)
    canvas.fill(0)
    painter = QPainter(canvas)
    try:
        view._delegate.paint(painter, option, view.workspace_model.index(0, 0))
    finally:
        painter.end()
    # Restrict to the track, excluding the red failure count in the label.
    assert any(canvas.pixelColor(x, 21).name() in {"#dc2626", "#f87171"} for x in range(495, 583))


@pytest.mark.parametrize("state", ["empty", "pending", "foreign", "corrupt"])
def test_json_only_audit_and_catalog_require_a_committed_page(tmp_path, state):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.utils.path_manager import get_json_path

    source = _save_dummy_image(tmp_path / "page.png")
    project = Path(get_json_path(source))
    key = source if state != "foreign" else str(tmp_path / "other.png")
    project.write_text("{" if state == "corrupt" else json.dumps({key: {"regions": []}}), encoding="utf-8")
    if state == "pending":
        Path(pending_project_path(str(project))).touch()
    valid = state == "empty"
    index = OutputDirectoryIndex()
    mode = "translate_json_only"
    assert index.valid_reported_output(str(project), source, mode) is valid
    assert bool(index.find_existing_output(source, workflow_mode=mode)) is valid
    report = build_task_audit_report(
        [source], {}, [dict(original_path=source, success=True, output_path=str(project))], workflow_mode=mode,
    )
    assert (report.succeeded_count, report.missing_count) == (int(valid), int(not valid))
    snapshot = build_file_catalog_snapshot([source], workflow_mode=mode)
    assert snapshot.roots[0].translated_count == int(valid)


def test_completion_replay_uses_the_source_seen_by_the_task(tmp_path):
    from manga_translator.output_paths import OutputLayout, valid_output

    source = _save_dummy_image(tmp_path / "page.png")
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot([source]))
    Image.new("RGB", (17, 13), "red").save(source)
    layout = OutputLayout.from_sources({source: None})
    layout.capture_source(source)
    model.prepare_for_task_run([source], overwrite=True, output_layout=layout)
    out = tmp_path / "out"
    scan = build_file_catalog_snapshot([source], output_folder=str(out))
    target = _save_dummy_image(out / "page.png")
    assert valid_output(target, layout=layout)
    assert model.mark_file_translated(source, output_path=target) == (source,)
    model.set_snapshot(scan)
    assert model.item_for_path(source).is_translated
    assert model.snapshot.roots[0].output_path == target


@pytest.mark.parametrize("removed", [True, False])
def test_catalog_compares_each_output_when_its_page_is_scanned(tmp_path, monkeypatch, removed):
    pages = [_save_dummy_image(tmp_path / name) for name in ("a.png", "b.png")]
    out = tmp_path / "out"
    out.mkdir()
    model = FileCatalogModel()
    model.set_snapshot(build_file_catalog_snapshot(pages))
    model.prepare_for_task_run(pages, overwrite=True)
    find = OutputDirectoryIndex.checked_output

    def finish_after_first_check(index, source, **kwargs):
        found = find(index, source, **kwargs)
        if source == pages[0]:
            # Both complete after the first directory enumeration, before page B is inspected.
            for page in pages:
                target = _save_dummy_image(out / Path(page).name)
                assert model.mark_file_translated(page, output_path=target)
            if removed:
                (out / "b.png").rename(out / "moved.png")
        return found

    monkeypatch.setattr(OutputDirectoryIndex, "checked_output", finish_after_first_check)
    scan = build_file_catalog_snapshot(pages, output_folder=str(out))
    model.set_snapshot(scan)
    assert model.item_for_path(pages[0]).is_translated
    assert model.item_for_path(pages[1]).is_translated is not removed
    assert [bool(node.output_path) for node in model.snapshot.roots] == [True, not removed]
