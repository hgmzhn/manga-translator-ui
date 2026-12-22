import _bootstrap  # noqa: F401, I001

import json
import os
import threading
from types import SimpleNamespace

from PIL import Image

from desktop_qt_ui.app_logic import MainAppLogic
from editor.controller_document_service import EditorControllerDocumentService
from editor.document_state import DocumentSnapshot
from editor.editor_logic import EditorLogic
from editor.file_list_model import FileListModel, FileType
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils import Context
from services.file_list_data_service import (
    KIND_FOLDER,
    KIND_IMAGE,
    FileCatalogNode,
    FileCatalogSnapshot,
)
from ui.widgets.file_list_view import FileCatalogModel, _resolve_thumbnail_source_path


class _SignalRecorder:
    def __init__(self):
        self.values = []

    def emit(self, *args):
        self.values.append(args)


def test_manga_translator_notify_file_completed_is_idempotent(tmp_path):
    source_file = tmp_path / "page1.png"
    output_file = tmp_path / "out" / "page1.png"
    json_file = tmp_path / "manga_translator_work" / "json" / "page1_translations.json"
    source_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    json_file.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), "white").save(source_file)
    Image.new("RGB", (8, 8), "green").save(output_file)
    json_file.write_text("{}", encoding="utf-8")

    translator = MangaTranslator.__new__(MangaTranslator)
    translator._file_completed_hooks = []
    events = []
    translator.add_file_completed_hook(lambda payload: events.append(payload))

    ctx = Context()
    ctx.image_name = str(source_file)
    ctx.output_path = str(output_file)
    ctx.json_path = str(json_file)
    ctx.success = True

    translator._notify_file_completed(ctx)
    translator._notify_file_completed(ctx)

    assert len(events) == 1
    assert events[0] is ctx

    failed_save_ctx = Context()
    failed_save_ctx.image_name = str(source_file)
    failed_save_ctx.result = object()
    failed_save_ctx.success = False
    translator._notify_file_completed(failed_save_ctx)
    assert len(events) == 1

    missing_orig_ctx = Context(
        image_name=str(source_file),
        success=True,
        skipped=True,
        skip_reason="missing_required_original_text",
    )
    translator._notify_file_completed(missing_orig_ctx)
    assert len(events) == 1


def test_app_logic_on_file_completed_filters_task_id_and_emits_signal(tmp_path):
    source_file = str(tmp_path / "page1.png")
    output_file = str(tmp_path / "out" / "page1.png")
    json_file = str(tmp_path / "work" / "page1_translations.json")

    logic = SimpleNamespace(
        current_task_id=5,
        _shutdown_started=False,
        completed_output_sources={},
        file_translated=_SignalRecorder(),
        _path_key=MainAppLogic._path_key,
    )

    # Stale task_id should be ignored
    MainAppLogic.on_file_completed(
        logic,
        {
            "source_path": source_file,
            "output_path": output_file,
            "json_path": json_file,
        },
        task_id=4,
    )
    assert logic.file_translated.values == []
    assert logic.completed_output_sources == {}

    # Active task_id should record mapping and emit signal
    MainAppLogic.on_file_completed(
        logic,
        {
            "source_path": source_file,
            "output_path": output_file,
            "json_path": json_file,
            "skipped": True,
        },
        task_id=5,
    )
    assert len(logic.file_translated.values) == 1
    emitted = logic.file_translated.values[0][0]
    assert emitted["source_path"] == source_file
    assert emitted["output_path"] == output_file
    assert emitted["json_path"] == json_file
    assert emitted["skipped"] is True
    assert logic.completed_output_sources[
        MainAppLogic._path_key(output_file)
    ] == os.path.normpath(source_file)


def test_catalog_snapshot_and_model_mark_file_translated_and_resolve_thumbnail(tmp_path):
    folder = tmp_path / "chapter1"
    folder.mkdir()
    source_path = folder / "001.png"
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    output_path = output_dir / "001.png"
    json_dir = folder / "manga_translator_work" / "json"
    json_dir.mkdir(parents=True)
    json_path = json_dir / "001_translations.json"

    Image.new("RGB", (16, 16), (255, 0, 0)).save(source_path)
    Image.new("RGB", (16, 16), (0, 255, 0)).save(output_path)
    json_path.write_text(
        json.dumps(
            {
                str(source_path): {
                    "last_output_path": str(output_path),
                    "last_export_dir": str(output_dir),
                }
            }
        ),
        encoding="utf-8",
    )

    child_node = FileCatalogNode(
        path=str(source_path),
        kind=KIND_IMAGE,
        source_root=str(folder),
        mtime_ns=source_path.stat().st_mtime_ns,
        json_path=None,
    )
    folder_node = FileCatalogNode(
        path=str(folder),
        kind=KIND_FOLDER,
        source_root=str(folder),
        children=(child_node,),
        file_count=1,
    )
    snapshot = FileCatalogSnapshot(
        generation=1,
        sources=(str(folder),),
        roots=(folder_node,),
        files=(str(source_path),),
        image_files=(str(source_path),),
        editor_files=(str(source_path),),
        file_to_folder={str(source_path): str(folder)},
        source_by_file={str(source_path): str(source_path)},
        json_by_file={str(source_path): None},
    )

    updated_snapshot = snapshot.with_file_translated(
        str(source_path),
        json_path=str(json_path),
        output_path=str(output_path),
    )
    updated_leaf = updated_snapshot.roots[0].children[0]
    assert updated_leaf.json_path == os.path.abspath(os.path.normpath(str(json_path)))
    assert updated_leaf.output_path == os.path.abspath(
        os.path.normpath(str(output_path))
    )
    assert updated_snapshot.json_by_file[
        os.path.abspath(os.path.normpath(str(source_path)))
    ] == os.path.abspath(os.path.normpath(str(json_path)))

    model = FileCatalogModel()
    model.set_snapshot(snapshot)
    item = model.item_for_path(str(source_path))
    assert item is not None
    old_thumb_key = item.thumbnail_key
    model.set_thumbnail(str(source_path), "old_pixmap")

    updated_paths = model.mark_file_translated(
        str(source_path),
        output_path=str(output_path),
        json_path=str(json_path),
    )
    assert updated_paths == (str(source_path),)
    assert item.json_path == os.path.abspath(os.path.normpath(str(json_path)))
    assert item.output_path == os.path.abspath(os.path.normpath(str(output_path)))
    assert item.thumbnail_key != old_thumb_key
    assert model.set_thumbnail(
        str(source_path), "new_pixmap", expected_key=item.thumbnail_key
    )
    assert not model.set_thumbnail(
        str(source_path), "stale_pixmap", expected_key=old_thumb_key
    )

    # Verify FileListView._on_thumbnail_loaded compares the complete cache key, including the output version and size
    from collections import OrderedDict

    from PyQt6.QtGui import QImage
    from PyQt6.QtWidgets import QApplication
    from ui.widgets.file_list_view import THUMBNAIL_ROLE, FileListView

    _app = QApplication.instance() or QApplication([])
    dummy_view = SimpleNamespace(
        _view_generation=1,
        _thumbnail_size=160,
        _THUMBNAIL_CACHE_SIZE=16,
        _thumbnail_pending=set(),
        _thumbnail_cache=OrderedDict(),
        catalog_model=model,
    )
    qimg = QImage(4, 4, QImage.Format.Format_RGB32)
    qimg.fill(0xFF00FF00)
    stale_cache_key = (*old_thumb_key, 160)
    fresh_cache_key = (*item.thumbnail_key, 160)

    FileListView._on_thumbnail_loaded(
        dummy_view, 1, stale_cache_key, str(source_path), qimg
    )
    assert stale_cache_key not in dummy_view._thumbnail_cache

    FileListView._on_thumbnail_loaded(
        dummy_view, 1, fresh_cache_key, str(source_path), qimg
    )
    assert fresh_cache_key in dummy_view._thumbnail_cache
    assert (
        model.data(model.index_for_path(str(source_path)), THUMBNAIL_ROLE)
        == dummy_view._thumbnail_cache[fresh_cache_key]
    )

    # Thumbnail resolver should prefer output_path, or resolve from json_path
    assert _resolve_thumbnail_source_path(
        str(source_path),
        output_path=str(output_path),
        json_path=str(json_path),
    ) == str(output_path)
    assert _resolve_thumbnail_source_path(
        str(source_path),
        output_path=None,
        json_path=str(json_path),
    ) == os.path.normpath(str(output_path))


def test_editor_on_file_translated_evicts_stale_prefetch_and_updates_file_model(tmp_path):
    page1 = str(tmp_path / "001.png")
    page2 = str(tmp_path / "002.png")
    json2 = str(tmp_path / "002_translations.json")
    out2 = str(tmp_path / "out_002.png")

    doc_service = EditorControllerDocumentService.__new__(
        EditorControllerDocumentService
    )
    doc_service._is_shutdown = False
    doc_service._prefetch_lock = threading.RLock()
    doc_service._prefetch_generation = 3
    key2 = doc_service._prefetch_key(page2)
    doc_service._prefetched_documents = {
        key2: DocumentSnapshot(
            source_path=page2,
            image=Image.new("RGB", (4, 4), "white"),
            display_image_path=page2,
            regions=[],
        )
    }
    doc_service._desired_prefetch_keys = {key2}
    submitted_prefetch = []
    doc_service._prefetch_executor = SimpleNamespace(
        submit=lambda fn, docs, gen, **kwargs: submitted_prefetch.append(
            (fn, docs, gen, kwargs)
        )
    )
    reloaded = []
    doc_service.do_load_image = lambda path: reloaded.append(path)
    doc_service.controller = SimpleNamespace(
        model=SimpleNamespace(
            get_source_image_path=lambda: page1,
            get_regions=lambda: [{"text": "already loaded"}],
        ),
        export_service=SimpleNamespace(has_unsaved_changes=lambda: False),
    )

    logic = EditorLogic.__new__(EditorLogic)
    logic.controller = SimpleNamespace(document_service=doc_service)
    logic._snapshot = FileCatalogSnapshot.empty()
    logic._source_by_key = {}
    logic.file_model = FileListModel()
    logic.file_model.replace_from_snapshot(
        SimpleNamespace(
            editor_files=(page1, page2),
            json_by_file={page1: None, page2: None},
        )
    )
    emitted_items = []
    logic.file_item_translated = SimpleNamespace(
        emit=lambda src, out, jsn: emitted_items.append((src, out, jsn))
    )

    assert logic.file_model.get_file_item(page2).file_type == FileType.UNTRANSLATED

    logic.on_file_translated(page2, output_path=out2, json_path=json2)

    item2 = logic.file_model.get_file_item(page2)
    assert item2.file_type == FileType.SOURCE
    assert item2.json_path == json2
    assert len(emitted_items) == 1
    assert key2 not in doc_service._prefetched_documents
    assert len(submitted_prefetch) == 1
    assert submitted_prefetch[0][1] == [(key2, os.path.abspath(os.path.normpath(page2)))]
    assert submitted_prefetch[0][3] == {"force": True}
    assert reloaded == []


def test_in_flight_prefetch_cannot_write_stale_snapshot_after_file_translated(
    tmp_path, monkeypatch
):
    import editor.controller_document_service as cds_module

    page2 = str(tmp_path / "002.png")
    doc_service = EditorControllerDocumentService.__new__(
        EditorControllerDocumentService
    )
    doc_service._is_shutdown = False
    doc_service._prefetch_lock = threading.RLock()
    doc_service._prefetch_generation = 1
    doc_service._aux_load_executor = None
    key2 = doc_service._prefetch_key(page2)
    doc_service._prefetched_documents = {}
    doc_service._prefetch_key_versions = {}
    doc_service._prefetched_document_versions = {}
    doc_service._desired_prefetch_keys = {key2}
    doc_service._prefetch_executor = SimpleNamespace(submit=lambda *_a, **_kw: None)
    doc_service.controller = SimpleNamespace(
        model=SimpleNamespace(
            get_source_image_path=lambda: None,
            get_regions=lambda: [],
        ),
        export_service=SimpleNamespace(has_unsaved_changes=lambda: False),
    )

    stale_snapshot = DocumentSnapshot(
        source_path=page2,
        image=Image.new("RGB", (4, 4), "white"),
        display_image_path=page2,
        regions=[],
    )

    class _FakeWorker:
        def __init__(self, *_args, **_kwargs):
            pass

        def load(self):
            # Simulate translation completing while this worker was loading pre-translation data
            doc_service.on_file_translated(page2)
            return stale_snapshot

    monkeypatch.setattr(cds_module, "DocumentLoadWorker", _FakeWorker)
    doc_service._prefetch_documents_worker([(key2, page2)], generation=1)

    assert key2 not in doc_service._prefetched_documents
    assert doc_service._take_prefetched_document(page2) is None


def test_with_file_translated_does_not_mutate_original_snapshot(tmp_path):
    folder = tmp_path / "chapter1"
    folder.mkdir()
    source_path = folder / "001.png"
    json_path = folder / "manga_translator_work" / "json" / "001_translations.json"
    json_path.parent.mkdir(parents=True)
    Image.new("RGB", (8, 8), (255, 0, 0)).save(source_path)
    json_path.write_text("{}", encoding="utf-8")

    child_node = FileCatalogNode(
        path=str(source_path),
        kind=KIND_IMAGE,
        source_root=str(folder),
        mtime_ns=source_path.stat().st_mtime_ns,
        json_path=None,
    )
    folder_node = FileCatalogNode(
        path=str(folder),
        kind=KIND_FOLDER,
        source_root=str(folder),
        children=(child_node,),
        file_count=1,
    )
    original_json_by_file = {str(source_path): None}
    snapshot = FileCatalogSnapshot(
        generation=1,
        sources=(str(folder),),
        roots=(folder_node,),
        files=(str(source_path),),
        image_files=(str(source_path),),
        editor_files=(str(source_path),),
        file_to_folder={str(source_path): str(folder)},
        source_by_file={str(source_path): str(source_path)},
        json_by_file=original_json_by_file,
    )
    snapshot_before = dict(snapshot.json_by_file)

    updated_snapshot = snapshot.with_file_translated(
        str(source_path),
        json_path=str(json_path),
    )

    norm_src = os.path.abspath(os.path.normpath(str(source_path)))
    norm_json = os.path.abspath(os.path.normpath(str(json_path)))
    assert updated_snapshot.json_by_file is not snapshot.json_by_file
    assert updated_snapshot.json_by_file[norm_src] == norm_json
    assert snapshot.json_by_file == snapshot_before

    # When json_path holds a non-JSON image path (e.g. used as translated marker), resolver falls back cleanly
    assert (
        _resolve_thumbnail_source_path(str(source_path), json_path=str(source_path))
        == str(source_path)
    )



def test_editor_keeps_image_only_completion_separate_from_project_metadata(tmp_path):
    source = str(tmp_path / "page.png")
    output = str(tmp_path / "out" / "page.png")
    project = str(tmp_path / "page_translations.json")
    logic = EditorLogic.__new__(EditorLogic)
    logic.controller = SimpleNamespace()
    logic._snapshot = FileCatalogSnapshot.empty()
    logic._source_by_key = {}
    logic.file_model = FileListModel()
    logic.file_model.replace_from_snapshot(SimpleNamespace(editor_files=(source,), json_by_file={}))
    logic.file_item_translated = _SignalRecorder()
    logic.on_file_translated(source, output_path=output)
    item = logic.file_model.get_file_item(source)
    assert item.json_path is None
    assert item.file_type == FileType.UNTRANSLATED
    assert logic.file_item_translated.values == [(source, output, None)]
    logic.on_file_translated(source, output_path=output, json_path=project)
    logic.on_file_translated(source, output_path=output)
    assert item.json_path == project and item.file_type == FileType.SOURCE


def test_large_skip_worker_batching_progress_priority_and_stop_safety(tmp_path):
    import asyncio
    import time

    from desktop_qt_ui.app_logic import MainAppLogic, TranslationRunnable
    from manga_translator.config import Config
    from manga_translator.output_paths import OutputLayout
    from PyQt6.QtWidgets import QApplication
    from services.task_audit_service import CheckedOutput
    from ui.main_window import MainWindow
    from ui.widgets.file_list_view import FileCatalogModel

    _app = QApplication.instance() or QApplication([])

    # 1. translate_batch reports skipped progress BEFORE firing per-file completion hooks.
    src_dir = tmp_path / "vol"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()
    pages = []
    outputs = []
    jsons = []
    json_dir = src_dir / "manga_translator_work" / "json"
    json_dir.mkdir(parents=True)
    for i in range(40):
        src = src_dir / f"{i:03d}.png"
        out = out_dir / "vol" / f"{i:03d}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), "white").save(src)
        Image.new("RGB", (8, 8), "green").save(out)
        jsn = json_dir / f"{i:03d}_translations.json"
        jsn.write_text(json.dumps({str(src): {"regions": []}}), encoding="utf-8")
        pages.append(str(src))
        outputs.append(str(out))
        jsons.append(str(jsn))

    translator = MangaTranslator(params={"use_gpu": False, "save_text": True})
    timeline = []

    async def progress_hook(state, _finished):
        if state.startswith("batch:"):
            timeline.append(("progress", state))

    completed_ctxs = []

    def completed_hook(ctx):
        timeline.append(("file", ctx.image_name))
        completed_ctxs.append(ctx)

    translator.add_progress_hook(progress_hook)
    translator.add_file_completed_hook(completed_hook)
    layout = OutputLayout([str(src_dir)], ())
    save_info = {
        "output_folder": str(out_dir),
        "overwrite": False,
        "input_folders": {str(src_dir)},
        "output_layout": layout,
        "save_to_source_dir": False,
    }
    config = Config()
    results = asyncio.run(
        translator.translate_batch([(p, config) for p in pages], save_info=save_info)
    )
    assert len(results) == 40
    assert timeline[0] == ("progress", "batch:40:40:40:0:40")
    assert len(completed_ctxs) == 40
    assert all(ctx.json_path == jsons[i] and getattr(ctx, "_json_path_verified", False) for i, ctx in enumerate(completed_ctxs))

    # 2. TranslationRunnable coalesces burst file_completed events into bounded batches,
    #    delivers skipped progress strictly BEFORE queued file_completed batches, flushes
    #    trailing tail items via its loop timer, and handles concurrent emitters + stop() safely.
    received_batches = []
    received_progress = []
    delivery_order = []

    async def exercise_runnable():
        runnable = TranslationRunnable(
            files=pages,
            config_dict={"cli": {"overwrite": False}},
            output_folder=str(out_dir),
            root_dir=str(tmp_path),
            file_to_folder_map=dict.fromkeys(pages, str(src_dir)),
            finished_callback=None,
            error_callback=None,
            progress_callback=lambda c, t, m: (
                received_progress.append((c, t, m)),
                delivery_order.append(("progress", c, t)),
            ),
            file_completed_callback=None,
            files_completed_callback=lambda batch: (
                received_batches.append(batch),
                delivery_order.append(("files", len(batch))),
            ),
            output_layout=layout,
            audit_options={"workflow_mode": "normal"},
        )
        runnable._loop = asyncio.get_running_loop()
        runnable._COMPLETED_BATCH_SIZE = 16
        runnable._COMPLETED_BATCH_INTERVAL_SEC = 0.03
        runnable._PROGRESS_EMIT_INTERVAL_SEC = 0.03

        # Burst progress: 0/40 immediately, then 20/40 and 39/40 jump -> must reach Qt queue BEFORE files_completed.
        runnable._emit_progress(0, 40, "start")
        runnable._emit_progress(20, 40, "mid")
        runnable._emit_progress(39, 40, "skipped")

        # Burst 40 file completions immediately -> coalesced into <= 5 batches (not 40 events).
        for src, out, jsn in zip(pages, outputs, jsons):
            runnable._emit_file_completed(
                {"source_path": src, "output_path": out, "json_path": jsn, "skipped": True}
            )
        await asyncio.sleep(0.08)
        _app.processEvents()

        # Verify small throttled progress (step < 16) is still flushed ahead of a subsequent files_completed batch.
        small_order = []
        runnable_small = TranslationRunnable(
            files=pages,
            config_dict={"cli": {"overwrite": False}},
            output_folder=str(out_dir),
            root_dir=str(tmp_path),
            file_to_folder_map=dict.fromkeys(pages, str(src_dir)),
            finished_callback=None,
            error_callback=None,
            progress_callback=lambda c, t, m: small_order.append(("progress", c)),
            file_completed_callback=None,
            files_completed_callback=lambda batch: small_order.append(("files", len(batch))),
            output_layout=layout,
            audit_options={"workflow_mode": "normal"},
        )
        runnable_small._loop = asyncio.get_running_loop()
        runnable_small._COMPLETED_BATCH_SIZE = 4
        runnable_small._PROGRESS_EMIT_INTERVAL_SEC = 0.5
        runnable_small._emit_progress(0, 40, "start")
        runnable_small._emit_progress(1, 40, "first")
        runnable_small._emit_progress(2, 40, "throttled_step")
        for src, out, jsn in zip(pages[:4], outputs[:4], jsons[:4]):
            runnable_small._emit_file_completed(
                {"source_path": src, "output_path": out, "json_path": jsn, "skipped": False}
            )
        await asyncio.sleep(0.02)
        _app.processEvents()
        # Progress 2 must arrive before the files batch that triggered flush.
        assert ("progress", 2) in small_order
        assert small_order.index(("progress", 2)) < next(
            i for i, item in enumerate(small_order) if item[0] == "files"
        )
        runnable_small.stop()

        # Verify stop() clears queued buffers, cancels timer handles, and stays safe under concurrent threads.
        runnable._last_completed_flush_at = time.monotonic()
        runnable._emit_file_completed(
            {"source_path": pages[0], "output_path": outputs[0], "json_path": jsons[0], "skipped": True}
        )
        runnable.stop()
        assert runnable._pending_completed == []
        assert runnable._pending_progress is None
        runnable._flush_completed_batch(force=True)
        runnable._flush_pending_progress()
        await asyncio.sleep(0.05)
        _app.processEvents()

        # Multi-threaded emitter stress + mid-flight stop() (ConcurrentPipeline render threads).
        import concurrent.futures

        mt_batches = []
        mt_runnable = TranslationRunnable(
            files=pages,
            config_dict={"cli": {"overwrite": False}},
            output_folder=str(out_dir),
            root_dir=str(tmp_path),
            file_to_folder_map=dict.fromkeys(pages, str(src_dir)),
            finished_callback=None,
            error_callback=None,
            progress_callback=lambda *_a: None,
            file_completed_callback=None,
            files_completed_callback=mt_batches.append,
            output_layout=layout,
            audit_options={"workflow_mode": "normal"},
        )
        mt_runnable._loop = asyncio.get_running_loop()
        mt_runnable._COMPLETED_BATCH_SIZE = 8
        mt_runnable._COMPLETED_BATCH_INTERVAL_SEC = 0.01

        def worker_emit(indices):
            for idx in indices:
                mt_runnable._emit_file_completed(
                    {"source_path": pages[idx], "output_path": outputs[idx], "json_path": jsons[idx], "skipped": True}
                )
                mt_runnable._emit_progress(idx + 1, 40, "mt")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker_emit, range(k, 40, 4)) for k in range(4)]
            await asyncio.sleep(0.005)
            mt_runnable.stop()
            for fut in futs:
                fut.result()
        await asyncio.sleep(0.03)
        _app.processEvents()
        assert mt_runnable._pending_completed == []
        assert mt_runnable._pending_progress is None
        assert mt_runnable._completed_flush_handle is None
        assert mt_runnable._progress_flush_handle is None

    asyncio.run(exercise_runnable())
    assert 1 <= len(received_batches) <= 5
    flattened = [item for batch in received_batches for item in batch]
    assert len(flattened) == 40
    assert all(isinstance(item.get("output_check"), CheckedOutput) for item in flattened)
    assert received_progress[0][:2] == (0, 40)
    assert received_progress[-1][:2] == (39, 40)
    first_files_idx = next(i for i, item in enumerate(delivery_order) if item[0] == "files")
    assert delivery_order[:first_files_idx] == [
        ("progress", 0, 40),
        ("progress", 20, 40),
        ("progress", 39, 40),
    ]

    # 3. MainAppLogic.on_files_completed filters stale task_id and batches active task events.
    app_logic = SimpleNamespace(
        current_task_id=7,
        _shutdown_started=False,
        completed_output_sources={},
        files_translated=_SignalRecorder(),
        _path_key=MainAppLogic._path_key,
    )
    MainAppLogic.on_files_completed(app_logic, flattened[:3], task_id=6)
    assert app_logic.files_translated.values == []
    MainAppLogic.on_files_completed(app_logic, flattened[:3], task_id=7)
    assert len(app_logic.files_translated.values) == 1
    assert len(app_logic.files_translated.values[0][0]) == 3

    # 4. Mixed batch with one valid and one rejected output clears only the accepted failure marker.
    bad_out = out_dir / "vol" / "corrupt.png"
    bad_out.write_bytes(b"corrupt")
    from services.file_list_data_service import build_file_catalog_snapshot

    snap = build_file_catalog_snapshot([str(src_dir)], output_folder=None)
    model = FileCatalogModel()
    model.set_snapshot(snap)
    model.mark_file_failed(pages[0], "err0")
    model.mark_file_failed(pages[1], "err1")
    fake_file_list = SimpleNamespace(
        catalog_model=model,
        mark_files_translated=model.mark_files_translated,
    )
    from manga_translator.output_paths import path_key

    window = SimpleNamespace(
        main_view=SimpleNamespace(file_list=fake_file_list),
        _file_catalog_snapshot=snap,
        _pending_task_failure_markers={
            path_key(pages[0]): "err0",
            path_key(pages[1]): "err1",
        },
        editor_logic=None,
    )
    MainWindow._on_files_translated(
        window,
        [
            {"source_path": pages[0], "output_path": outputs[0], "json_path": jsons[0]},
            {"source_path": pages[1], "output_path": str(bad_out), "json_path": None},
        ],
    )
    assert path_key(pages[0]) not in window._pending_task_failure_markers
    assert path_key(pages[1]) in window._pending_task_failure_markers
    assert model.item_for_path(pages[0]).failed is False
    assert model.item_for_path(pages[1]).failed is True
