import _bootstrap  # noqa: I001

from types import SimpleNamespace

import numpy as np
from PIL import Image
from PyQt6.QtWidgets import QApplication

from core.config_models import AppSettings
from desktop_qt_ui.app_logic import MainAppLogic
from desktop_qt_ui.editor.file_list_model import FileItem, FileType
from desktop_qt_ui.ui.editor.view import EditorView
from desktop_qt_ui.ui.main_window import MainWindow
from desktop_qt_ui.ui.widgets.editor_toolbar import EditorToolbar
from manga_translator.workflow_stages import WorkflowMode, resolve_workflow_mode

_QT_APP = QApplication.instance() or QApplication([])


def test_start_workflow_task_for_files_is_isolated_from_global_config(tmp_path):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    img_a = tmp_path / "01.png"
    img_b = tmp_path / "02.png"
    for p in (img_a, img_b):
        Image.fromarray(np.full((16, 16, 3), 255, dtype=np.uint8)).save(p)

    cfg = AppSettings()
    cfg.cli.detect_only = True
    cfg.cli.overwrite = False
    cfg.cli.save_text = False
    cfg.app.last_output_path = str(out_dir)

    started = []

    class _CfgSvc:
        def __init__(self, c):
            self._c = c

        def get_config(self):
            return self._c

        def flush_pending_writes(self):
            return True

    logic = SimpleNamespace(
        state_manager=SimpleNamespace(is_translating=lambda: False),
        config_service=_CfgSvc(cfg),
        _scan_future=None,
        _translate_future=None,
        _cleanup_future=None,
        _stop_requested=False,
        _active_task_origin="main",
        _active_task_mode=None,
        source_files=["D:/original_main_list.png"],
        file_to_folder_map={
            "D:/original_main_list.png": "D:/",
            str(img_b): str(tmp_path / "main_folder"),
        },
        _path_key=MainAppLogic._path_key,
        _ui_log=lambda *a, **kw: None,
        _t=lambda key, **kw: key,
        _validate_runtime_api_requirements=lambda _c: True,
        _start_translation_worker=lambda files, task_cfg, file_to_folder_map=None: started.append(
            (list(files), task_cfg, dict(file_to_folder_map or {}))
        ),
    )

    ok = MainAppLogic.start_workflow_task_for_files(
        logic,
        [str(img_a), str(img_a), str(img_b)],
        WorkflowMode.TRANSLATE_FROM_BOXES,
        origin="editor",
        folder_map={str(img_a): str(tmp_path), str(img_b): None},
        force_overwrite=True,
    )

    assert ok is True
    assert len(started) == 1
    files, task_cfg, folder_map = started[0]
    assert len(files) == 2
    assert resolve_workflow_mode(task_cfg) is WorkflowMode.TRANSLATE_FROM_BOXES
    assert task_cfg["cli"]["detect_only"] is False
    assert task_cfg["cli"]["translate_from_boxes"] is True
    assert task_cfg["cli"]["overwrite"] is True
    assert task_cfg["cli"]["save_text"] is True
    assert folder_map[files[0]] == str(tmp_path)
    # Explicit None in folder_map must fall back to MainAppLogic.file_to_folder_map.
    assert folder_map[files[1]] == str(tmp_path / "main_folder")

    # Global config, main file list, and main folder map remain untouched.
    assert cfg.cli.detect_only is True
    assert cfg.cli.translate_from_boxes is False
    assert cfg.cli.overwrite is False
    assert cfg.cli.save_text is False
    assert logic.source_files == ["D:/original_main_list.png"]
    assert logic.file_to_folder_map == {
        "D:/original_main_list.png": "D:/",
        str(img_b): str(tmp_path / "main_folder"),
    }
    assert logic._active_task_origin == "editor"
    assert logic._active_task_mode is WorkflowMode.TRANSLATE_FROM_BOXES


def test_main_window_on_task_completed_shows_toast_instead_of_dialog_for_editor_origin(monkeypatch):
    import desktop_qt_ui.ui.main_window as mw_mod

    dialogs = []
    toasts = []
    refreshed = []

    monkeypatch.setattr(mw_mod, "show_error_dialog", lambda *a, **kw: dialogs.append((a, kw)))

    stub = SimpleNamespace(
        app_logic=SimpleNamespace(
            _last_completed_task_origin="editor",
            _last_completed_task_mode=WorkflowMode.TRANSLATE_FROM_BOXES,
        ),
        editor_controller=SimpleNamespace(
            get_toast_manager=lambda: SimpleNamespace(
                show_success=lambda msg, dur=3000: toasts.append((msg, dur))
            )
        ),
        config_service=SimpleNamespace(get_config=lambda: AppSettings()),
        _request_main_file_snapshot=lambda: refreshed.append(True),
        _t=lambda key, **kw: key.format(**kw) if kw else key,
        logger=SimpleNamespace(error=lambda *a, **kw: None),
    )

    MainWindow.on_task_completed(stub, ["D:/out/01.png", "D:/out/02.png"])

    assert refreshed == [True]
    assert dialogs == []
    assert len(toasts) == 1
    assert "2" in toasts[0][0]


def test_editor_toolbar_resume_translation_state_and_retranslate():
    toolbar = EditorToolbar()
    try:
        current_clicks = []
        all_clicks = []
        toolbar.resume_current_page_requested.connect(lambda: current_clicks.append(True))
        toolbar.resume_all_detected_requested.connect(lambda: all_clicks.append(True))

        toolbar.update_resume_translate_state(
            has_current_image=False, detected_count=0, is_translating=False
        )
        assert toolbar.resume_translate_button.isEnabled() is False
        assert toolbar.resume_current_action.isEnabled() is False
        assert toolbar.resume_all_detected_action.isEnabled() is False

        toolbar.update_resume_translate_state(
            has_current_image=True, detected_count=3, is_translating=False
        )
        assert toolbar.resume_translate_button.isEnabled() is True
        assert toolbar.resume_current_action.isEnabled() is True
        assert toolbar.resume_all_detected_action.isEnabled() is True
        assert "3" in toolbar.resume_all_detected_action.text()

        toolbar.resume_current_action.trigger()
        toolbar.resume_all_detected_action.trigger()
        assert current_clicks == [True]
        assert all_clicks == [True]

        # Language refresh rebuilds menus and preserves current resume state.
        toolbar.refresh_ui_texts()
        assert toolbar.resume_translate_button.isEnabled() is True
        assert toolbar.resume_current_action.isEnabled() is True
        assert toolbar.resume_all_detected_action.isEnabled() is True
        assert "3" in toolbar.resume_all_detected_action.text()

        toolbar.update_resume_translate_state(
            has_current_image=True, detected_count=3, is_translating=True
        )
        assert toolbar.resume_translate_button.isEnabled() is False
        assert toolbar.resume_current_action.isEnabled() is False
        assert toolbar.resume_all_detected_action.isEnabled() is False
    finally:
        toolbar.close()
        toolbar.deleteLater()
        _QT_APP.processEvents()


def test_editor_view_resume_actions_auto_save_and_collect_detected_pages(tmp_path):
    img_a = tmp_path / "01.png"
    img_b = tmp_path / "02.png"
    img_c = tmp_path / "03.png"
    for p in (img_a, img_b, img_c):
        Image.fromarray(np.full((16, 16, 3), 255, dtype=np.uint8)).save(p)

    saves = []
    launched = []
    info_toasts = []
    pending_reloads = []
    is_dirty = {"value": True}

    stub = SimpleNamespace(
        model=SimpleNamespace(
            get_source_image_path=lambda: str(img_a),
            get_regions=lambda: [{"lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]}],
            is_detect_only=lambda: True,
        ),
        controller=SimpleNamespace(
            export_service=SimpleNamespace(has_unsaved_changes=lambda: is_dirty["value"]),
            document_service=SimpleNamespace(
                mark_pending_reload=lambda paths: pending_reloads.append(list(paths))
            ),
            get_toast_manager=lambda: SimpleNamespace(
                show_info=lambda msg, dur=3000: info_toasts.append(msg)
            ),
        ),
        logic=SimpleNamespace(
            file_model=SimpleNamespace(
                files=[
                    FileItem(path=str(img_a), file_type=FileType.SOURCE, json_path="a.json", detect_only=True),
                    FileItem(path=str(img_b), file_type=FileType.SOURCE, json_path="b.json", detect_only=False),
                    FileItem(path=str(img_c), file_type=FileType.SOURCE, json_path="c.json", detect_only=True),
                ]
            ),
            _source_folders={"root": str(tmp_path)},
            _path_is_within=lambda p, f: str(p).lower().startswith(str(f).lower()),
        ),
        app_logic=SimpleNamespace(
            start_workflow_task_for_files=lambda files, mode, **kw: launched.append((list(files), mode, kw)) or True
        ),
        _t=lambda key, **kw: key,
    )

    def _save():
        saves.append(True)
        is_dirty["value"] = False
        return True

    stub.save_editor_state = _save
    stub._collect_detected_page_paths = lambda: EditorView._collect_detected_page_paths(stub)
    stub._collect_editor_folder_map = lambda paths: EditorView._collect_editor_folder_map(stub, paths)
    stub._ensure_current_editor_saved_before_resume = (
        lambda **kw: EditorView._ensure_current_editor_saved_before_resume(stub, **kw)
    )

    # 1. Resume current page auto-saves dirty edits first and launches for img_a only.
    EditorView._on_resume_current_page_requested(stub)
    assert saves == [True]
    assert len(launched) == 1
    assert launched[0][0] == [str(img_a.resolve())]
    assert launched[0][1] is WorkflowMode.TRANSLATE_FROM_BOXES
    assert launched[0][2]["origin"] == "editor"
    assert pending_reloads == [[str(img_a.resolve())]]

    # 2. Resume all detected pages collects only detect_only pages (img_a, img_c), skipping translated img_b.
    is_dirty["value"] = True
    EditorView._on_resume_all_detected_requested(stub)
    assert len(saves) == 2
    assert len(launched) == 2
    assert launched[1][0] == [str(img_a.resolve()), str(img_c.resolve())]
    assert launched[1][1] is WorkflowMode.TRANSLATE_FROM_BOXES
    assert pending_reloads[1] == [str(img_a.resolve()), str(img_c.resolve())]
    assert not info_toasts

    # 3. Unmatched files are omitted from editor folder_map so app_logic can fall back.
    stub.logic._source_folders = {}
    assert EditorView._collect_editor_folder_map(stub, [str(img_a)]) == {}


def test_document_service_reloads_translated_page_when_marked_pending_reload(tmp_path):
    import threading
    from desktop_qt_ui.editor.controller_document_service import EditorControllerDocumentService

    img_a = tmp_path / "01.png"
    Image.fromarray(np.full((16, 16, 3), 255, dtype=np.uint8)).save(img_a)

    reloaded = []
    dirty = {"value": False}
    svc = SimpleNamespace(
        _is_shutdown=False,
        _prefetch_lock=threading.RLock(),
        _prefetch_key_versions={},
        _prefetched_document_versions={},
        _prefetched_documents={},
        _desired_prefetch_keys=set(),
        _prefetch_generation=0,
        _loading_source_path=None,
        _pending_reload_keys=set(),
        model=SimpleNamespace(
            get_source_image_path=lambda: str(img_a),
            get_regions=lambda: [{"translation": "旧译文"}],
            is_detect_only=lambda: False,
        ),
        controller=SimpleNamespace(
            export_service=SimpleNamespace(has_unsaved_changes=lambda: dirty["value"])
        ),
        _prefetch_key=EditorControllerDocumentService._prefetch_key,
        _ensure_prefetch_version_maps=lambda: (svc._prefetch_key_versions, svc._prefetched_document_versions),
        _is_untranslated_detection_draft=lambda: False,
        do_load_image=lambda p: reloaded.append(p),
    )

    # Without pending reload mark, already-translated page is NOT auto-reloaded.
    EditorControllerDocumentService.on_file_translated(svc, str(img_a))
    assert reloaded == []

    # With pending reload mark and clean editor, already-translated page IS hot-reloaded once.
    EditorControllerDocumentService.mark_pending_reload(svc, [str(img_a)])
    EditorControllerDocumentService.on_file_translated(svc, str(img_a))
    assert reloaded == [str(img_a)]
    assert svc._pending_reload_keys == set()

    # If user made new unsaved edits while translating, do not clobber them.
    dirty["value"] = True
    EditorControllerDocumentService.mark_pending_reload(svc, [str(img_a)])
    EditorControllerDocumentService.on_file_translated(svc, str(img_a))
    assert reloaded == [str(img_a)]
