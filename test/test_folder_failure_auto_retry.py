import _bootstrap  # noqa: I001
from _qt_widgets import managed_widget

import asyncio
import json
import os
import time
from pathlib import Path
from string import Formatter
from types import SimpleNamespace

import httpx
import pytest
import requests
from PIL import Image
from pydantic import ValidationError
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget
from urllib3.exceptions import ReadTimeoutError

import desktop_qt_ui.app_logic as app_logic_mod
from desktop_qt_ui.app_logic import MainAppLogic, TranslationWorker
from core.config_models import AppSettings, CliSettings
from manga_translator.config import Config, Translator, TranslatorConfig
from manga_translator.manga_translator import FileTranslationFailure, MangaTranslator
from manga_translator.utils import Context
from manga_translator.utils.batch_skip import plan_batch_inputs, slice_batch_indices
from services.file_list_data_service import build_file_catalog_snapshot
from services.i18n_service import I18nManager
from services.task_audit_service import (
    build_task_audit_report,
    canonical_path_key,
    partition_files_for_folder_execution,
)
from ui.main_page.dynamic_settings import _create_param_widgets, _on_numeric_input_changed
from ui.secondary_pages.task_report_dialog import TaskReportDialog


REPO_ROOT = str(_bootstrap.ROOT)
DESKTOP_UI_ROOT = os.path.join(REPO_ROOT, "desktop_qt_ui")
_QT_APP = QApplication.instance() or QApplication([])


def _create_image(path: Path, color: tuple[int, int, int] = (80, 140, 210)) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path, "PNG")
    return str(path)


def _placeholders(text: str) -> set[str]:
    return {field for _, field, _, _ in Formatter().parse(text) if field}


class _DummySignal:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def emit(self, *args) -> None:
        self.events.append(args)


def _make_worker(
    files: list[str],
    file_to_folder_map: dict[str, str | None],
    output_folder: str,
    *,
    file_retry_count: int = 1,
    overwrite: bool = True,
    i18n=None,
) -> TranslationWorker:
    config = {
        "cli": {
            "file_retry_count": file_retry_count,
            "overwrite": overwrite,
            "format": "png",
            "save_to_source_dir": False,
        },
        "app": {"last_output_path": output_folder},
    }
    worker = TranslationWorker(list(files), config, output_folder, REPO_ROOT, file_to_folder_map=dict(file_to_folder_map))
    worker.i18n = i18n
    worker.logger = SimpleNamespace(log=lambda *_args, **_kwargs: None)
    worker.file_service = None
    return worker


def _base_progress_context() -> dict:
    return {
        "skipped_count": 0,
        "processing_started_at": time.perf_counter(),
        "detail": "处理中",
        "failed_count": 0,
        "unit_base_skipped": 0,
        "unit_base_failed": 0,
        "in_retry": False,
        "retry_anchor_current": 0,
        "retry_folder_label": "",
        "retry_attempt": 0,
        "retry_total_attempts": 0,
        "retry_total_files": 0,
    }


def test_file_retry_count_round_trips_through_desktop_and_runtime_config():
    example = json.loads((_bootstrap.ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    assert example["cli"]["file_retry_count"] == Config().cli.file_retry_count == 1
    for value in (0, 3, 10):
        settings = CliSettings(file_retry_count=value, attempts=5)
        runtime = Config.model_validate({"cli": settings.model_dump()})
        assert runtime.cli.file_retry_count == value and runtime.cli.attempts == 5
        assert CliSettings.model_validate(runtime.cli.model_dump()).file_retry_count == value
    for invalid in (-1, 11):
        with pytest.raises(ValidationError):
            Config.model_validate({"cli": {"file_retry_count": invalid}})


def test_file_retry_count_config_defaults_bounds_settings_and_locales():
    cli_default = CliSettings()
    assert cli_default.file_retry_count == 1
    assert AppSettings.model_validate({"cli": {"overwrite": False}}).cli.file_retry_count == 1
    assert CliSettings(file_retry_count=0).file_retry_count == 0
    assert CliSettings(file_retry_count=10).file_retry_count == 10

    with pytest.raises(ValidationError):
        CliSettings(file_retry_count=-1)
    with pytest.raises(ValidationError):
        CliSettings(file_retry_count=11)

    assert TranslationWorker._resolve_file_retry_count({}) == 1
    assert TranslationWorker._resolve_file_retry_count({"file_retry_count": None}) == 1
    assert TranslationWorker._resolve_file_retry_count({"file_retry_count": ""}) == 1
    assert TranslationWorker._resolve_file_retry_count({"file_retry_count": 0}) == 0
    assert TranslationWorker._resolve_file_retry_count({"file_retry_count": -5}) == 0
    assert TranslationWorker._resolve_file_retry_count({"file_retry_count": 99}) == 10

    layout_path = Path(DESKTOP_UI_ROOT) / "ui" / "main_page" / "settings_tab_layout.json"
    layout_data = json.loads(layout_path.read_text(encoding="utf-8"))
    general_items = layout_data["tabs"][0]["items"]
    assert "cli.file_retry_count" in general_items
    assert "cli.folder_retry_count" not in general_items
    assert general_items.index("cli.file_retry_count") == general_items.index("cli.attempts") + 1

    locales_dir = Path(DESKTOP_UI_ROOT) / "locales"
    expected_labels = {
        "zh_CN": ("API重试次数", "文件失败重试次数"),
        "zh_TW": ("API重試次數", "檔案失敗重試次數"),
        "en_US": ("API Retry Attempts", "File Failure Retry Count"),
        "fr_FR": ("Tentatives de réessai API", "Nombre de réessais en cas d'échec de fichier"),
        "ja_JP": ("API再試行回数", "ファイル失敗リトライ回数"),
        "ko_KR": ("API 재시도 횟수", "파일 실패 재시도 횟수"),
        "es_ES": ("Reintentos de API", "Reintentos de archivos fallidos"),
    }
    expected_placeholders = {"folder", "attempt", "total_attempts", "count"}
    for locale_name, (api_label, file_label) in expected_labels.items():
        data = json.loads((locales_dir / f"{locale_name}.json").read_text(encoding="utf-8"))
        assert data["label_attempts"] == api_label
        assert data["label_file_retry_count"] == file_label
        assert data.get("desc_cli_file_retry_count")
        assert _placeholders(data["file_retry_progress_detail"]) == expected_placeholders
        assert "label_folder_retry_count" not in data
        assert "desc_cli_folder_retry_count" not in data
        assert "folder_retry_progress_detail" not in data


def test_settings_numeric_input_validation_for_file_retry_count():
    emitted: list[tuple[str, object]] = []

    class _FakeLineEdit:
        def __init__(self, text: str) -> None:
            self._text = text

        def setText(self, val: str) -> None:
            self._text = val

    fake_cfg = AppSettings(cli=CliSettings(file_retry_count=2))
    dummy_view = SimpleNamespace(
        setting_changed=SimpleNamespace(emit=lambda k, v: emitted.append((k, v))),
        config_service=SimpleNamespace(get_config=lambda: fake_cfg),
        _settings_value_bindings={},
    )

    widget = _FakeLineEdit("")
    _on_numeric_input_changed(dummy_view, "", "cli.file_retry_count", int, widget)
    assert emitted[-1] == ("cli.file_retry_count", 1)
    assert widget._text == "1"

    _on_numeric_input_changed(dummy_view, "0", "cli.file_retry_count", int, widget)
    assert emitted[-1] == ("cli.file_retry_count", 0)

    _on_numeric_input_changed(dummy_view, "4", "cli.file_retry_count", int, widget)
    assert emitted[-1] == ("cli.file_retry_count", 4)

    count_before = len(emitted)
    _on_numeric_input_changed(dummy_view, "99", "cli.file_retry_count", int, widget)
    assert len(emitted) == count_before
    assert widget._text == "2"

    _on_numeric_input_changed(dummy_view, "-1", "cli.file_retry_count", int, widget)
    assert len(emitted) == count_before
    assert widget._text == "2"


def test_partition_files_disambiguates_duplicate_folder_basenames(tmp_path):
    dir_a = tmp_path / "SeriesA" / "Vol01"
    dir_b = tmp_path / "SeriesB" / "Vol01"
    a1 = _create_image(dir_a / "001.png")
    a2 = _create_image(dir_a / "002.png")
    b1 = _create_image(dir_b / "001.png")
    loose = _create_image(tmp_path / "cover.png")

    units = partition_files_for_folder_execution(
        [a1, a2, b1, loose],
        {a1: str(dir_a), a2: str(dir_a), b1: str(dir_b), loose: None},
        standalone_label="Standalone",
    )
    assert len(units) == 3
    assert units[0].group_label == "Vol01 (SeriesA)"
    assert units[0].files == (a1, a2)
    assert units[1].group_label == "Vol01 (SeriesB)"
    assert units[1].files == (b1,)
    assert units[2].group_label == "Standalone"
    assert units[2].files == (loose,)


def test_multi_folder_retries_folder_a_failures_and_missing_before_entering_folder_b(tmp_path):
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    out_dir = tmp_path / "output"
    a1 = _create_image(folder_a / "001.png")
    a2 = _create_image(folder_a / "002.png")
    a3 = _create_image(folder_a / "003.png")
    a4 = _create_image(folder_a / "004.png")
    b1 = _create_image(folder_b / "001.png")
    b2 = _create_image(folder_b / "002.png")

    file_map = {
        a1: str(folder_a),
        a2: str(folder_a),
        a3: str(folder_a),
        a4: str(folder_a),
        b1: str(folder_b),
        b2: str(folder_b),
    }
    worker = _make_worker(
        [a1, a2, a3, a4, b1, b2],
        file_map,
        str(out_dir),
        file_retry_count=1,
        overwrite=False,
    )

    calls: list[tuple[list[str], bool, int, int]] = []
    attempt_counter: dict[str, int] = {}

    class _FakeTranslator:
        async def translate_batch(
            self,
            images_with_configs,
            save_info=None,
            global_offset=0,
            global_total=None,
        ):
            batch_files = [fp for fp, _ in images_with_configs]
            calls.append((batch_files, bool(save_info.get("overwrite")), global_offset, global_total))
            contexts = []
            for fp in batch_files:
                key = canonical_path_key(fp)
                attempt_counter[key] = attempt_counter.get(key, 0) + 1
                n = attempt_counter[key]
                folder_name = Path(file_map[fp]).name
                out_path = out_dir / folder_name / Path(fp).name

                if fp == a2 and n == 1:
                    contexts.append(SimpleNamespace(image_name=fp, translation_error="Error code: 429"))
                elif fp == a3 and n == 1:
                    continue
                elif fp == a4 and n == 1:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(b"")
                    contexts.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_path)))
                elif fp == a4 and n == 2:
                    contexts.append(SimpleNamespace(image_name=fp, translation_error="CUDA out of memory"))
                elif fp == b2 and n == 1:
                    contexts.append(SimpleNamespace(image_name=fp, translation_error="Timeout"))
                else:
                    _create_image(out_path, (36, 152, 88))
                    contexts.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_path)))
            return contexts

    completed_signal = _DummySignal()
    progress_events: list[tuple[int, int, str]] = []
    save_info = {
        "output_folder": str(out_dir),
        "format": "png",
        "overwrite": False,
        "input_folders": {str(folder_a), str(folder_b)},
        "save_to_source_dir": False,
    }

    results = asyncio.run(
        worker._execute_units_with_folder_retry(
            _FakeTranslator(),
            SimpleNamespace(),
            save_info,
            workflow_mode_key="normal",
            file_retry_count=1,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda c, t, d=None: progress_events.append((c, t, d or "")),
            file_completed_signal=completed_signal,
            hook_completed_keys=set(),
        )
    )

    assert [c[0] for c in calls] == [
        [a1, a2, a3, a4],
        [a2, a3, a4],
        [b1, b2],
        [b2],
    ]
    assert [c[1] for c in calls] == [False] * 4
    assert calls[0][2:] == (0, 6)
    assert calls[2][2:] == (4, 6)

    report = build_task_audit_report(
        submitted_files=[a1, a2, a3, a4, b1, b2],
        file_to_folder_map=file_map,
        results=results,
        output_folder=str(out_dir),
        output_format="png",
        verify_disk_outputs=True,
    )
    assert report.succeeded_count == 5
    assert report.failed_count == 1
    assert report.missing_count == 0
    assert [e.source_path for e in report.all_issue_entries] == [os.path.abspath(a4)]
    assert "CUDA out of memory" in report.all_issue_entries[0].error

    emitted_sources = {canonical_path_key(ev[0]["source_path"]) for ev in completed_signal.events}
    assert {canonical_path_key(a2), canonical_path_key(a3), canonical_path_key(b2)}.issubset(emitted_sources)


def test_file_retry_count_zero_disables_retry(tmp_path):
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    out_dir = tmp_path / "output"
    a1 = _create_image(folder_a / "001.png")
    a2 = _create_image(folder_a / "002.png")
    b1 = _create_image(folder_b / "001.png")
    file_map = {a1: str(folder_a), a2: str(folder_a), b1: str(folder_b)}
    worker = _make_worker([a1, a2, b1], file_map, str(out_dir), file_retry_count=0)

    calls: list[list[str]] = []

    class _FakeTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            calls.append(batch)
            out = []
            for fp in batch:
                if fp == a2:
                    out.append(SimpleNamespace(image_name=fp, translation_error="Rate limit"))
                else:
                    out_p = out_dir / Path(file_map[fp]).name / Path(fp).name
                    _create_image(out_p)
                    out.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_p)))
            return out

    results = asyncio.run(
        worker._execute_units_with_folder_retry(
            _FakeTranslator(),
            SimpleNamespace(),
            {"output_folder": str(out_dir), "format": "png", "overwrite": True, "save_to_source_dir": False},
            workflow_mode_key="normal",
            file_retry_count=0,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda *_args: None,
            file_completed_signal=_DummySignal(),
            hook_completed_keys=set(),
        )
    )

    assert calls == [[a1, a2], [b1]]
    report = build_task_audit_report(
        submitted_files=[a1, a2, b1],
        file_to_folder_map=file_map,
        results=results,
        output_folder=str(out_dir),
        output_format="png",
    )
    assert [e.source_path for e in report.all_issue_entries] == [os.path.abspath(a2)]


def test_multi_round_retry_narrows_candidates_stops_early_and_caps_at_max_rounds(tmp_path):
    folder_a = tmp_path / "FolderA"
    out_dir = tmp_path / "output"
    a1 = _create_image(folder_a / "001.png")
    a2 = _create_image(folder_a / "002.png")
    a3 = _create_image(folder_a / "003.png")
    file_map = {a1: str(folder_a), a2: str(folder_a), a3: str(folder_a)}
    worker = _make_worker([a1, a2, a3], file_map, str(out_dir), file_retry_count=3)

    calls: list[list[str]] = []
    counts: dict[str, int] = {}

    class _EarlyRecoverTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            calls.append(batch)
            out = []
            for fp in batch:
                counts[fp] = counts.get(fp, 0) + 1
                if (fp == a2 and counts[fp] < 2) or (fp == a3 and counts[fp] < 3):
                    out.append(SimpleNamespace(image_name=fp, translation_error="Transient error"))
                else:
                    out_p = out_dir / "FolderA" / Path(fp).name
                    _create_image(out_p)
                    out.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_p)))
            return out

    results = asyncio.run(
        worker._execute_units_with_folder_retry(
            _EarlyRecoverTranslator(),
            SimpleNamespace(),
            {"output_folder": str(out_dir), "format": "png", "overwrite": True, "save_to_source_dir": False},
            workflow_mode_key="normal",
            file_retry_count=3,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda *_args: None,
            file_completed_signal=_DummySignal(),
            hook_completed_keys=set(),
        )
    )

    assert calls == [[a1, a2, a3], [a2, a3], [a3]]
    report = build_task_audit_report(
        submitted_files=[a1, a2, a3],
        file_to_folder_map=file_map,
        results=results,
        output_folder=str(out_dir),
        output_format="png",
    )
    assert not report.has_issues
    assert report.succeeded_count == 3

    # Verify persistent failure caps at exact file_retry_count=2 and preserves latest error
    out_dir_2 = tmp_path / "output2"
    worker_cap = _make_worker([a1, a2], {a1: str(folder_a), a2: str(folder_a)}, str(out_dir_2), file_retry_count=2)
    cap_calls: list[list[str]] = []
    cap_counts: dict[str, int] = {}

    class _AlwaysFailTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            cap_calls.append(batch)
            out = []
            for fp in batch:
                cap_counts[fp] = cap_counts.get(fp, 0) + 1
                if fp == a2:
                    out.append(SimpleNamespace(image_name=fp, translation_error=f"Fail round {cap_counts[fp]}"))
                else:
                    out_p = out_dir_2 / "FolderA" / Path(fp).name
                    _create_image(out_p)
                    out.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_p)))
            return out

    cap_results = asyncio.run(
        worker_cap._execute_units_with_folder_retry(
            _AlwaysFailTranslator(),
            SimpleNamespace(),
            {"output_folder": str(out_dir_2), "format": "png", "overwrite": True, "save_to_source_dir": False},
            workflow_mode_key="normal",
            file_retry_count=2,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda *_args: None,
            file_completed_signal=_DummySignal(),
            hook_completed_keys=set(),
        )
    )
    assert cap_calls == [[a1, a2], [a2], [a2]]
    cap_report = build_task_audit_report(
        submitted_files=[a1, a2],
        file_to_folder_map={a1: str(folder_a), a2: str(folder_a)},
        results=cap_results,
        output_folder=str(out_dir_2),
        output_format="png",
    )
    assert len(cap_report.all_issue_entries) == 1
    assert cap_report.all_issue_entries[0].error == "Fail round 3"


def test_overwrite_mode_ignores_stale_output_when_detecting_missing_for_retry(tmp_path):
    folder_a = tmp_path / "FolderA"
    out_dir = tmp_path / "output"
    a1 = _create_image(folder_a / "001.png")
    a2 = _create_image(folder_a / "002.png")
    stale_out_a2 = out_dir / "FolderA" / "002.png"
    _create_image(stale_out_a2, (200, 200, 200))
    old_ts = time.time() - 120
    os.utime(stale_out_a2, (old_ts, old_ts))

    file_map = {a1: str(folder_a), a2: str(folder_a)}
    worker = _make_worker([a1, a2], file_map, str(out_dir), file_retry_count=1, overwrite=True)

    calls: list[list[str]] = []

    class _FakeTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            calls.append(batch)
            out = []
            for fp in batch:
                if fp == a2 and len(calls) == 1:
                    continue
                out_p = out_dir / "FolderA" / Path(fp).name
                _create_image(out_p, (36, 152, 88))
                out.append(SimpleNamespace(image_name=fp, success=True, output_path=str(out_p)))
            return out

    results = asyncio.run(
        worker._execute_units_with_folder_retry(
            _FakeTranslator(),
            SimpleNamespace(),
            {"output_folder": str(out_dir), "format": "png", "overwrite": True, "save_to_source_dir": False},
            workflow_mode_key="normal",
            file_retry_count=1,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda *_args: None,
            file_completed_signal=_DummySignal(),
            hook_completed_keys=set(),
        )
    )

    assert calls == [[a1, a2], [a2]]
    assert len(results) == 2
    assert all(r["success"] for r in results)


def test_incremental_skipped_files_not_retried_and_cancellation_halts_retry(tmp_path):
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    out_dir = tmp_path / "output"
    a1 = _create_image(folder_a / "001.png")
    a2 = _create_image(folder_a / "002.png")
    b1 = _create_image(folder_b / "001.png")
    existing_a1 = _create_image(out_dir / "FolderA" / "001.png")
    file_map = {a1: str(folder_a), a2: str(folder_a), b1: str(folder_b)}

    worker = _make_worker([a1, a2], file_map, str(out_dir), file_retry_count=1, overwrite=False)
    calls: list[list[str]] = []

    class _SkipTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            calls.append(batch)
            if len(calls) == 1:
                return [
                    SimpleNamespace(image_name=a1, skipped=True, output_path=existing_a1, skip_message="Skipped"),
                    SimpleNamespace(image_name=a2, translation_error="Network timeout"),
                ]
            out_a2 = _create_image(out_dir / "FolderA" / "002.png")
            return [SimpleNamespace(image_name=a2, success=True, output_path=out_a2)]

    results = asyncio.run(
        worker._execute_units_with_folder_retry(
            _SkipTranslator(),
            SimpleNamespace(),
            {"output_folder": str(out_dir), "format": "png", "overwrite": False, "save_to_source_dir": False},
            workflow_mode_key="normal",
            file_retry_count=1,
            progress_context=_base_progress_context(),
            emit_eta_progress=lambda *_args: None,
            file_completed_signal=_DummySignal(),
            hook_completed_keys=set(),
        )
    )
    assert calls == [[a1, a2], [a2]]
    assert results[0]["skipped"] is True
    assert results[1]["success"] is True

    worker_cancel = _make_worker([a1, a2, b1], file_map, str(out_dir), file_retry_count=2)
    cancel_calls: list[list[str]] = []

    class _CancelTranslator:
        async def translate_batch(self, images_with_configs, **_kwargs):
            batch = [fp for fp, _ in images_with_configs]
            cancel_calls.append(batch)
            worker_cancel._is_running = False
            return [SimpleNamespace(image_name=a1, translation_error="Error")]

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            worker_cancel._execute_units_with_folder_retry(
                _CancelTranslator(),
                SimpleNamespace(),
                {"output_folder": str(out_dir), "format": "png", "overwrite": True, "save_to_source_dir": False},
                workflow_mode_key="normal",
                file_retry_count=2,
                progress_context=_base_progress_context(),
                emit_eta_progress=lambda *_args: None,
                file_completed_signal=_DummySignal(),
                hook_completed_keys=set(),
            )
        )
    assert cancel_calls == [[a1, a2]]


def test_end_to_end_do_processing_live_snapshot_progress_and_task_report(tmp_path, monkeypatch, request):
    """Full end-to-end simulation of _do_processing -> live hooks -> FileCatalogSnapshot -> TaskReportDialog."""
    i18n = I18nManager(
        locale_dir=os.path.join(DESKTOP_UI_ROOT, "locales"),
        fallback_locale="zh_CN",
        config_language="zh_CN",
    )
    i18n.set_locale("zh_CN")
    monkeypatch.setattr(app_logic_mod, "get_i18n_manager", lambda: i18n)

    dir_a = tmp_path / "SeriesA" / "Vol01"
    dir_b = tmp_path / "SeriesB" / "Vol01"
    dir_c = tmp_path / "SeriesC" / "Vol02"
    out_dir = tmp_path / "output"

    a_files = [_create_image(dir_a / f"{i:03d}.png") for i in range(1, 5)]
    a_nested = _create_image(dir_a / "bonus" / "005.png")
    a_files.append(a_nested)
    b_files = [_create_image(dir_b / f"{i:03d}.png") for i in range(1, 4)]
    c_files = [_create_image(dir_c / f"{i:03d}.png") for i in range(1, 3)]
    loose = _create_image(tmp_path / "cover.png")

    # Pre-existing incremental output for a_files[0]
    existing_a1 = _create_image(out_dir / "SeriesA_Vol01" / "001.png", (36, 152, 88))

    submitted = a_files + b_files + c_files + [loose]
    file_map = {
        **{p: str(dir_a) for p in a_files},
        **{p: str(dir_b) for p in b_files},
        **{p: str(dir_c) for p in c_files},
        loose: None,
    }

    # Build real FileCatalogSnapshot before the task starts
    snapshot = build_file_catalog_snapshot(
        [str(dir_a), str(dir_b), str(dir_c), loose],
        output_folder=str(out_dir),
        save_to_source_dir=False,
        output_format="png",
    )

    execution_trace: list[tuple[str, list[str]]] = []
    attempts_per_file: dict[str, int] = {}

    class _SimulatedMangaTranslator:
        def __init__(self, params=None):
            self.params = params or {}
            self._progress_hooks = []
            self._completed_hooks = []
            self._failed_hooks = []

        def add_progress_hook(self, hook):
            self._progress_hooks.append(hook)

        def add_file_completed_hook(self, hook):
            self._completed_hooks.append(hook)

        def add_file_failed_hook(self, hook):
            self._failed_hooks.append(hook)

        async def translate_batch(
            self,
            images_with_configs,
            save_info=None,
            global_offset=0,
            global_total=None,
        ):
            batch_files = [fp for fp, _ in images_with_configs]
            tag = "retry" if "source_positions" in save_info else "pass1"
            execution_trace.append((tag, [os.path.basename(p) for p in batch_files]))
            contexts = []
            failed_local = 0
            skipped_local = 0
            total_for_hook = global_total if global_total is not None else len(batch_files)

            for idx, fp in enumerate(batch_files, start=1):
                key = canonical_path_key(fp)
                attempts_per_file[key] = attempts_per_file.get(key, 0) + 1
                n = attempts_per_file[key]

                out_p = Path(MangaTranslator._calculate_output_path(None, fp, save_info, create_dir=False))

                if fp == a_files[0] and not save_info.get("overwrite"):
                    skipped_local += 1
                    ctx = SimpleNamespace(
                        image_name=fp,
                        skipped=True,
                        output_path=existing_a1,
                        skip_message="Output exists",
                    )
                    contexts.append(ctx)
                elif fp == a_files[1] and n == 1:
                    # Explicit HTTP 429 fail -> recovers on retry!
                    failed_local += 1
                    ctx = SimpleNamespace(
                        image_name=fp,
                        translation_error="Error code: 429 - Rate limit reached",
                    )
                    for h in self._failed_hooks:
                        h(ctx)
                    contexts.append(ctx)
                elif fp == a_files[2] and n == 1:
                    # Silent disk omission -> detected & recovers on retry!
                    pass
                elif fp == a_files[3]:
                    # Fails on pass 1 AND still fails on retry -> ONLY file in final TaskReportDialog!
                    failed_local += 1
                    ctx = SimpleNamespace(
                        image_name=fp,
                        translation_error="CUDA out of memory. Tried to allocate 1.50 GiB",
                    )
                    for h in self._failed_hooks:
                        h(ctx)
                    contexts.append(ctx)
                elif fp == a_nested and n == 1:
                    # Nested bonus/005.png writes 0-byte corrupted file -> detected & recovers on retry!
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_bytes(b"")
                    ctx = SimpleNamespace(image_name=fp, success=True, output_path=str(out_p))
                    contexts.append(ctx)
                elif fp == b_files[1] and n == 1:
                    # Folder B failure -> recovers on Folder B retry!
                    failed_local += 1
                    ctx = SimpleNamespace(
                        image_name=fp,
                        translation_error="Translation count mismatch",
                    )
                    for h in self._failed_hooks:
                        h(ctx)
                    contexts.append(ctx)
                elif fp == loose and n == 1:
                    # Standalone failure -> recovers on retry!
                    failed_local += 1
                    ctx = SimpleNamespace(
                        image_name=fp,
                        translation_error="Connection timed out",
                    )
                    for h in self._failed_hooks:
                        h(ctx)
                    contexts.append(ctx)
                else:
                    _create_image(out_p, (36, 152, 88))
                    ctx = SimpleNamespace(image_name=fp, success=True, output_path=str(out_p))
                    for h in self._completed_hooks:
                        h(ctx)
                    contexts.append(ctx)

                for hook in self._progress_hooks:
                    await hook(
                        f"batch:{global_offset + idx - 1}:{global_offset + idx}:{total_for_hook}:{failed_local}:{skipped_local}",
                        False,
                    )
            return contexts

    import desktop_qt_ui.utils.memory_cleanup as mc_mod
    import manga_translator.manga_translator as mt_mod

    monkeypatch.setattr(mt_mod, "MangaTranslator", _SimulatedMangaTranslator)
    monkeypatch.setattr(mc_mod, "full_memory_cleanup", lambda **_kwargs: None)

    config_dict = {
        "cli": {
            "verbose": False,
            "overwrite": False,
            "file_retry_count": 1,
            "format": "png",
            "batch_size": 2,
            "save_to_source_dir": False,
        },
        "app": {
            "last_output_path": str(out_dir),
            "unload_models_after_translation": False,
        },
        "render": {},
        "upscale": {},
        "translator": {},
        "detector": {},
        "colorizer": {},
        "inpainter": {},
        "ocr": {},
    }
    worker = TranslationWorker(
        submitted,
        config_dict,
        str(out_dir),
        REPO_ROOT,
        file_to_folder_map=file_map,
    )

    progress_history: list[tuple[int, int, str]] = []
    finished_results: list[list[dict]] = []
    errors: list[str] = []

    def on_file_completed(info: dict):
        nonlocal snapshot
        snapshot = snapshot.with_file_translated(
            info["source_path"],
            output_path=info.get("output_path"),
            json_path=info.get("json_path"),
        )

    def on_file_failed(info: dict):
        nonlocal snapshot
        snapshot = snapshot.with_file_failed(
            info["source_path"],
            error_message=info.get("summary") or info.get("error"),
        )

    worker.progress.connect(lambda c, t, m: progress_history.append((c, t, m)))
    worker.file_completed.connect(on_file_completed)
    worker.file_failed.connect(on_file_failed)
    worker.finished.connect(lambda res: finished_results.append(res))
    worker.error.connect(lambda msg: errors.append(msg))

    asyncio.run(worker._do_processing())

    assert not errors
    assert len(finished_results) == 1
    results = finished_results[0]

    # Exact folder-by-folder & pre-next-folder retry sequence
    assert execution_trace == [
        ("pass1", ["001.png", "002.png", "003.png", "004.png", "005.png"]),
        ("retry", ["002.png", "003.png", "004.png", "005.png"]),
        ("pass1", ["001.png", "002.png", "003.png"]),
        ("retry", ["002.png"]),
        ("pass1", ["001.png", "002.png"]),
        ("pass1", ["cover.png"]),
        ("retry", ["cover.png"]),
    ]

    # Progress bar NEVER regressed and NEVER exceeded total (11)
    currents = [c for c, _t, _m in progress_history]
    assert currents == sorted(currents)
    assert all(0 <= c <= len(submitted) for c in currents)
    assert any("重试 Vol01 (SeriesA) 失败文件（第 1/1 次" in m for _c, _t, m in progress_history)
    assert any("重试 Vol01 (SeriesB) 失败文件（第 1/1 次" in m for _c, _t, m in progress_history)

    assert any("剩余 0 张）" in m for _c, _t, m in progress_history)
    assert (out_dir / "SeriesA_Vol01" / "002.png").is_file()
    assert (out_dir / "SeriesB_Vol01" / "002.png").is_file()
    assert "app" not in config_dict["cli"]

    # Live FileCatalogSnapshot: recovered files flipped back to green translated, ONLY a_files[3] stayed failed
    vol_a_node = next(n for n in snapshot.roots if canonical_path_key(n.path) == canonical_path_key(str(dir_a)))
    vol_b_node = next(n for n in snapshot.roots if canonical_path_key(n.path) == canonical_path_key(str(dir_b)))
    loose_node = next(n for n in snapshot.roots if canonical_path_key(n.path) == canonical_path_key(loose))
    assert vol_a_node.translated_count == 4
    assert vol_a_node.failed_count == 1
    assert vol_b_node.translated_count == 3
    assert vol_b_node.failed_count == 0
    assert loose_node.translated_count == 1
    assert loose_node.failed_count == 0

    # Feed into MainAppLogic.on_task_finished -> TaskReportDialog contains ONLY a_files[3]
    logic = MainAppLogic.__new__(MainAppLogic)
    QObject.__init__(logic)
    logic._is_running = False
    logic._shutdown_started = False
    logic.current_task_id = 1
    logic.current_worker = None
    logic.saved_files_count = 0
    logic.completed_output_sources = {}
    logic._task_failures = []
    logic._task_failure_keys = set()
    logic._active_task_files = list(submitted)
    logic._active_task_file_to_folder_map = dict(file_map)
    logic._active_task_config = config_dict
    logic._active_task_started_at_ns = 0
    logic._last_task_report = None
    logic.state_manager = SimpleNamespace(
        set_translating=lambda *_a: None,
        set_status_message=lambda *_a: None,
    )
    logic.i18n = i18n
    logic._ui_log = lambda *_a, **_kw: None
    logic._cleanup_after_task = lambda: None
    logic.task_completed = _DummySignal()
    logic.task_report_ready = _DummySignal()
    logic.error_dialog_requested = _DummySignal()
    logic.warning_dialog_requested = _DummySignal()
    logic.receivers = lambda _sig: 1

    logic.on_task_finished(results, 1)
    report = logic._last_task_report
    assert report is not None
    assert report.total_files == 11
    assert report.skipped_count == 1
    assert report.succeeded_count == 9
    assert report.failed_count == 1
    assert report.missing_count == 0
    assert len(report.groups) == 1
    assert report.groups[0].group_label == "Vol01 (SeriesA)"
    assert [e.relative_path for e in report.groups[0].failed_entries] == ["004.png"]

    # Verify TaskReportDialog renders ONLY that 1 remaining issue
    dlg = managed_widget(request, TaskReportDialog(report, translate=i18n.translate, can_open_editor=True))
    assert dlg.issue_tree.topLevelItemCount() == 1
    assert dlg.issue_tree.topLevelItem(0).text(0) == "Vol01 (SeriesA)"
    assert dlg.issue_tree.topLevelItem(0).text(1) == "4/5"
    assert dlg.issue_tree.topLevelItem(0).childCount() == 1
    assert dlg.issue_tree.topLevelItem(0).child(0).text(0) == "004.png"


def _run_rounds(
    worker, translator, *, retries=2, overwrite=True, progress=None, completed=None, config=None, output_format="png",
    mode="normal",
):
    return asyncio.run(worker._execute_units_with_folder_retry(
        translator, config or SimpleNamespace(),
        {"output_folder": worker.output_folder, "format": output_format, "overwrite": overwrite},
        workflow_mode_key=mode, file_retry_count=retries,
        progress_context=progress if progress is not None else _base_progress_context(),
        emit_eta_progress=lambda *_: None,
        file_completed_signal=completed or _DummySignal(), hook_completed_keys=set(),
    ))


def test_retry_preserves_completed_pages_order_and_isolates_history_after_exceptions(tmp_path):
    a, b, out = tmp_path / "A", tmp_path / "B", tmp_path / "out"
    pages = [_create_image(a / f"{i}.png") for i in range(4)]
    other = _create_image(b / "1.png")
    worker = _make_worker(pages + [other], {p: str(Path(p).parent) for p in pages + [other]}, str(out))
    batches = []
    histories = []

    class Backend:
        ignore_errors = False
        history = "old"

        def _clear_colorizer_history(self):
            histories.append(self.history)
            self.history = None

        async def translate_batch(self, items, save_info, **_):
            batch = [p for p, _ in items]
            batches.append(batch)
            self.history = batch[0]
            if len(batches) == 1:
                for p in (pages[0], pages[2]):
                    _create_image(out / "A" / Path(p).name)
                raise TimeoutError("transient error after writing two files")
            if len(batches) == 2:
                raise ConnectionError("retry failed")
            if len(batches) == 3:
                plan = plan_batch_inputs(self, items, save_info)
                assert plan.pending_orders == (1, 3)
                assert list(plan.source_order.values()) == [1, 3]
                assert slice_batch_indices(
                    plan.pending_items, 8, plan.resume_pages, plan.resume_order,
                    pending_orders=plan.pending_orders,
                ) == [(0, 1), (1, 2)]
            assert self.ignore_errors
            for p in batch:
                _create_image(out / Path(p).parent.name / Path(p).name)
            return []

    backend = Backend()
    results = _run_rounds(worker, backend)
    assert batches == [pages, pages[1::2], pages[1::2], [other]]
    assert histories == ["old", pages[0], pages[1], pages[1]]
    assert not backend.ignore_errors
    assert [r["original_path"] for r in results] == pages + [other]
    assert all(r["success"] for r in results)


def test_retry_verifies_current_artifact_and_never_promotes_unrelated_or_stale_files(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    a, b, c, d = [_create_image(src / f"{i}.png") for i in range(4)]
    rogue = _create_image(tmp_path / "unrelated.png")
    pages = [a, b, c, d]
    mapping = dict.fromkeys(pages, str(src))
    worker = _make_worker(pages, mapping, str(out))
    completed = _DummySignal()
    calls = []

    class Backend:
        async def translate_batch(self, items, **_):
            batch = [p for p, _ in items]
            calls.append(batch)
            old = out / "src" / "1.png"
            if len(calls) == 1:
                _create_image(old)
                os.utime(old, (time.time() - 100, time.time() - 100))
                return [SimpleNamespace(image_name=p, translation_error="write failed") for p in pages]
            _create_image(out / "src" / "0.png")  # successful save with no returned context
            empty = out / "src" / "2.png"
            empty.write_bytes(b"")
            return [
                SimpleNamespace(image_name=b, success=True, output_path=str(old)),
                SimpleNamespace(image_name=c, success=True, output_path=str(empty)),
                SimpleNamespace(image_name=d, translation_error="still broken"),
                SimpleNamespace(image_name=rogue, translation_error="out of scope"),
            ]

    results = _run_rounds(worker, Backend(), retries=1, overwrite=False, completed=completed)
    assert calls == [pages, pages]
    assert [r["original_path"] for r in results] == pages
    assert [r["success"] for r in results] == [True, False, False, False]
    assert [e[0]["source_path"] for e in completed.events] == [a]
    report = build_task_audit_report(pages, mapping, results, output_folder=str(out))
    assert (report.succeeded_count, report.failed_count, report.missing_count) == (1, 1, 2)


@pytest.mark.parametrize("error", [
    asyncio.CancelledError(),
    ValueError("invalid configuration"),
    FileTranslationFailure("model preparation", FileNotFoundError("model missing"), retryable=False),
])
def test_fatal_errors_and_cancellation_do_not_retry_or_leak_backend_state(tmp_path, error):
    src = _create_image(tmp_path / "page.png")
    worker = _make_worker([src], {src: None}, str(tmp_path / "out"))

    class Backend:
        ignore_errors = False
        calls = 0

        async def translate_batch(self, items, **_):
            self.calls += 1
            raise error

    backend = Backend()
    with pytest.raises(type(error)):
        _run_rounds(worker, backend)
    assert backend.calls == 1
    assert not backend.ignore_errors


@pytest.mark.parametrize("engine", [Translator.openai, Translator.openai_hq])
def test_real_translation_batch_exhausted_api_is_per_file_and_later_folder_runs(tmp_path, monkeypatch, engine):
    pages = [_create_image(tmp_path / folder / "001.png") for folder in ("A", "B")]
    worker = _make_worker(pages, {p: str(Path(p).parent) for p in pages}, str(tmp_path / "out"))
    translator = MangaTranslator(params={"use_gpu": False, "batch_size": 1, "filter_text_enabled": False})
    assert not translator.ignore_errors
    attempted, failed = [], []

    async def preprocessed(image, _config):
        return Context(input=image, image_name=image.name, text_regions=[SimpleNamespace(text=image.name)])

    async def prompts(_config, ctx):
        return ctx

    async def exhausted(texts, *_args, **_kwargs):
        attempted.extend(texts)
        raise RuntimeError("API retries exhausted")

    monkeypatch.setattr(translator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_translate_until_translation", preprocessed)
    monkeypatch.setattr(translator, "_load_and_prepare_prompts", prompts)
    monkeypatch.setattr(translator, "_batch_translate_texts", exhausted)
    translator.add_file_failed_hook(lambda ctx: failed.append(ctx.image_name))
    config = Config(translator=TranslatorConfig(translator=engine))
    results = _run_rounds(worker, translator, retries=1, config=config)
    assert attempted == failed == [pages[0], pages[0], pages[1], pages[1]]
    assert [r["original_path"] for r in results] == pages
    assert all(not r["success"] and "API retries exhausted" in r["error"] for r in results)
    assert not translator.ignore_errors


def test_retry_settings_build_actual_controls_and_commit_bounded_values(request):
    translations = I18nManager(locale_dir=os.path.join(DESKTOP_UI_ROOT, "locales"), config_language="en_US")
    controller = SimpleNamespace(
        _t=translations.translate, get_options_for_key=lambda _: None,
        translation_service=SimpleNamespace(get_target_languages=dict, get_keep_languages=dict),
    )
    controller.get_display_mapping = lambda key: MainAppLogic.get_display_mapping(controller, key)
    view = SimpleNamespace(
        _t=translations.translate, controller=controller, _settings_value_bindings={},
        config_service=SimpleNamespace(get_config=AppSettings), setting_changed=_DummySignal(),
    )
    view._on_numeric_input_changed = lambda *args: _on_numeric_input_changed(view, *args)
    panel = managed_widget(request, QWidget())
    layout = QVBoxLayout(panel)
    assert _create_param_widgets(view, {"attempts": 3, "file_retry_count": 1}, layout, "cli") == 2
    control = view._settings_value_bindings["cli.file_retry_count"][0]
    assert control.text() == "1" and control.hasAcceptableInput()
    for value in ("0", "10"):
        control.setText(value)
        assert control.hasAcceptableInput()
        control.editingFinished.emit()
    control.setText("11")
    assert not control.hasAcceptableInput()
    assert view.setting_changed.events == [("cli.file_retry_count", 0), ("cli.file_retry_count", 10)]
    assert view._settings_rows_by_key["cli.file_retry_count"]._title == "File Failure Retry Count"


@pytest.fixture
def blank_page_translator(monkeypatch):
    """Exercise real planning, saving and auditing without model inference."""
    translator = MangaTranslator(params={"use_gpu": False, "save_text": True, "filter_text_enabled": False})
    attempts = []

    async def preprocess(image, _config):
        attempts.append(image.name)
        return Context(image_name=image.name, input=image, text_regions=[])

    async def render(ctx, _config):
        ctx.result = ctx.input.copy()
        return ctx

    monkeypatch.setattr(translator, "_translate_until_translation", preprocess)
    monkeypatch.setattr(translator, "_complete_translation_pipeline", render)
    monkeypatch.setattr(translator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_restore_image_context", lambda *_: True)
    return translator, attempts


@pytest.mark.parametrize(
    ("engine", "extension", "recover"),
    [(Translator.openai, "png", True), (Translator.openai_hq, "jpg", True), (Translator.openai, "png", False)],
)
def test_retry_publishes_matching_image_and_project_only_after_both_succeed(
    tmp_path, monkeypatch, blank_page_translator, engine, extension, recover,
):
    from manga_translator.utils.path_manager import get_json_path

    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    output.mkdir()
    target = output / f"page.{extension}"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    translator, _ = blank_page_translator
    config = Config(translator=TranslatorConfig(translator=engine))
    write_json = translator._save_text_to_file
    writes = []

    def flaky_json(*args):
        assert not target.exists()
        writes.append(args[0])
        if len(writes) == 1 or not recover:
            raise PermissionError("temporarily unavailable")
        return write_json(*args)

    monkeypatch.setattr(translator, "_save_text_to_file", flaky_json)
    completed = _DummySignal()
    result, = _run_rounds(
        worker, translator, retries=1, overwrite=False, completed=completed,
        config=config, output_format=extension,
    )
    assert writes == [source, source]
    project = Path(get_json_path(source, create_dir=False))
    assert result["success"] is recover
    assert target.is_file() is project.is_file() is recover
    assert len(completed.events) == int(recover)
    if recover:
        assert result["output_path"] == str(target)
        assert completed.events[0][0]["output_path"] == str(target)
        assert completed.events[0][0]["json_path"] == str(project)
        assert next(iter(json.loads(project.read_text(encoding="utf-8")).values()))["last_output_path"] == str(target)


@pytest.mark.parametrize("extension", ["png", "jpg"])
def test_incremental_existing_image_without_project_is_not_retranslated(tmp_path, extension):
    from manga_translator.utils.path_manager import get_json_path

    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    output.mkdir()
    previous = output / f"page.{extension}"
    Image.new("RGB", (32, 32), "blue").save(previous)
    prior = previous.read_bytes()
    (output / "translation_map.json").write_text(json.dumps({str(previous): source}), encoding="utf-8")
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    translator = MangaTranslator(params={"use_gpu": False, "save_text": True})
    result, = _run_rounds(worker, translator, overwrite=False, config=Config(), output_format=None)
    assert result["skipped"] and result["skip_reason"] == "existing_output_without_project"
    assert result["output_path"] == str(previous)
    assert previous.read_bytes() == prior
    assert not Path(get_json_path(source, create_dir=False)).exists()


def test_incremental_retry_does_not_overwrite_a_page_saved_between_rounds(tmp_path):
    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    target = output / "page.png"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    calls = []
    translator = MangaTranslator(params={"use_gpu": False, "save_text": False})
    completed = _DummySignal()
    independent = []

    class Backend:
        async def translate_batch(self, items, save_info, **_):
            calls.append(save_info["overwrite"])
            if len(calls) == 1:
                return [Context(image_name=source, translation_error="temporarily unavailable")]
            output.mkdir(exist_ok=True)
            _create_image(target, (0, 0, 255))
            independent.append(target.read_bytes())
            plan = plan_batch_inputs(translator, items, save_info)
            assert not plan.pending_items
            return plan.skipped_contexts

    result, = _run_rounds(worker, Backend(), overwrite=False, config=Config(), completed=completed)
    assert calls == [False, False]
    assert result["success"] and result["skipped"]
    assert independent == [target.read_bytes()]
    assert completed.events[0][0]["skipped"] is True


def test_retry_uses_round_snapshot_to_distinguish_coarse_timestamps_from_stale_outputs(tmp_path):
    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    target = Path(_create_image(output / "page.png"))
    worker = _make_worker([source], {source: None}, str(output))
    coarse = time.time_ns() - 700_000_000
    os.utime(target, ns=(coarse, coarse))
    calls = []

    class Backend:
        async def translate_batch(self, items, **_):
            calls.append(items)
            if len(calls) == 2:
                staged = Path(_create_image(output / "replacement.png", (20, 40, 60)))
                os.utime(staged, ns=(coarse, coarse))
                os.replace(staged, target)
            return [Context(image_name=source, success=True, output_path=str(target))]

    result, = _run_rounds(worker, Backend(), retries=2)
    assert len(calls) == 2
    assert result["success"] and result["output_path"] == str(target)


def test_retry_keeps_original_offsets_for_incrementally_recovered_context(tmp_path):
    from manga_translator.utils.path_manager import get_json_path

    output = tmp_path / "out"
    pages = [_create_image(tmp_path / f"{n}.png") for n in (2, 5, 7)]
    _create_image(output / "5.png")
    history = {"regions": [{"text": "previous", "translation": "translated"}]}
    Path(get_json_path(pages[1])).write_text(json.dumps({pages[1]: history}), encoding="utf-8")
    translator = MangaTranslator(params={"use_gpu": False, "context_size": 2, "save_text": True})
    config = Config(translator=TranslatorConfig(translator=Translator.openai))
    items = [(p, config) for p in pages]
    info = {"output_folder": str(output), "overwrite": False, "source_positions": (1, 4, 6)}
    plan = plan_batch_inputs(translator, items, info)
    assert plan.pending_orders == (1, 6)
    assert plan.skipped_orders == {4}
    assert plan.resume_pages[0][:2] == (4, pages[1])
    assert plan.resume_order[canonical_path_key(pages[1])] == 4
    assert plan.skipped_contexts[0].batch_input_index == 1
    with pytest.raises(ValueError, match="source_positions"):
        plan_batch_inputs(translator, items[:-1], info)


def test_retry_event_requires_matching_project_metadata(tmp_path):
    source = _create_image(tmp_path / "page.png")
    other = _create_image(tmp_path / "sibling.png")
    project = tmp_path / "project.json"
    output = _create_image(tmp_path / "out" / "page.png")
    entry = {"original_path": source, "json_path": str(project), "output_path": output}
    project.write_text(json.dumps({other: {"regions": []}}), encoding="utf-8")
    assert TranslationWorker._completion_event(entry)["json_path"] is None
    project.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
    assert TranslationWorker._completion_event(entry)["json_path"] == str(project)


@pytest.mark.parametrize("failed_first", [False, True])
def test_absent_original_text_on_retry_cannot_erase_a_previous_failure(tmp_path, failed_first):
    from manga_translator.utils.path_manager import get_original_txt_path

    source = _create_image(tmp_path / "src" / "page.png")
    original = Path(get_original_txt_path(source))
    if failed_first:
        original.write_text("user supplied source", encoding="utf-8")
    worker = _make_worker([source], {source: None}, str(tmp_path / "out"), overwrite=False)
    translator = MangaTranslator(params={"use_gpu": False, "translate_json_only": True})
    completed = _DummySignal()
    calls = []

    class Backend:
        async def translate_batch(self, items, save_info, **_):
            calls.append(len(items))
            plan = plan_batch_inputs(translator, items, save_info)
            if plan.pending_items:
                original.rename(tmp_path / "moved.txt")
                return [Context(image_name=source, translation_error="first round failed")]
            return plan.skipped_contexts

    progress = _base_progress_context()
    result, = _run_rounds(
        worker, Backend(), overwrite=False, config=Config(), completed=completed,
        mode="translate_json_only", progress=progress, retries=3,
    )
    assert not completed.events
    if failed_first:
        assert calls == [1, 1]
        assert not result["success"] and not result.get("skipped")
        assert "first round failed" in result["error"]
        assert progress["failed_count"] == 1 and progress["skipped_count"] == 0
    else:
        assert calls == [1]
        assert result["skipped"] and result["skip_reason"] == "missing_required_original_text"
        assert progress["failed_count"] == 0 and progress["skipped_count"] == 1


@pytest.mark.parametrize("invalid", ["truncated", "other-owner"])
def test_retry_requires_a_valid_output_for_the_same_page(tmp_path, invalid):
    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    output.mkdir()
    target = output / "page.png"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    calls = []
    completed = _DummySignal()

    class Backend:
        async def translate_batch(self, items, **kwargs):
            calls.append(len(items))
            if len(calls) == 1:
                return [Context(image_name=source, translation_error="encoding failed")]
            if invalid == "truncated":
                target.write_bytes(Path(source).read_bytes()[:18])
            else:
                _create_image(target)
                (output / "translation_map.json").write_text(
                    json.dumps({str(target): str(tmp_path / "other.png")}), encoding="utf-8",
                )
            return [Context(image_name=source, success=True, skipped=True, output_path=str(target))]

    result, = _run_rounds(worker, Backend(), retries=1, overwrite=False, completed=completed)
    assert calls == [1, 1]
    assert not result["success"] and not result.get("skipped")
    assert not completed.events
    assert "encoding failed" in result["error"]


@pytest.mark.parametrize("lost_after_audit", [False, True])
@pytest.mark.parametrize("retries", [1, 2])
def test_incremental_retry_rechecks_and_resubmits_a_lost_output(tmp_path, monkeypatch, lost_after_audit, retries):
    source = _create_image(tmp_path / "src" / "page.png")
    output = tmp_path / "out"
    target = output / "page.png"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    completed = _DummySignal()
    calls = []
    audit = worker._audit_folder_round

    def move_after_check(*args):
        results = audit(*args)
        if lost_after_audit and len(calls) == 2:
            assert results[canonical_path_key(source)]["skipped"]
            target.rename(tmp_path / "moved.png")
        return results

    monkeypatch.setattr(worker, "_audit_folder_round", move_after_check)

    class Backend:
        async def translate_batch(self, items, **kwargs):
            calls.append([path for path, _ in items])
            if len(calls) == 1:
                return [Context(image_name=source, translation_error="encoding failed")]
            _create_image(target)
            if len(calls) == 2 and not lost_after_audit:
                target.rename(tmp_path / "moved.png")
            return [Context(image_name=source, success=True, skipped=len(calls) == 2, output_path=str(target))]

    result, = _run_rounds(worker, Backend(), retries=retries, overwrite=False, completed=completed)
    assert calls == [[source]] * (1 + retries)
    if retries == 1:
        assert not completed.events
        assert not result["success"] and "encoding failed" in result["error"]
    else:
        assert result["success"] and not result.get("skipped")
        assert len(completed.events) == 1 and completed.events[0][0]["output_path"] == str(target)


@pytest.mark.parametrize("engine", [Translator.openai, Translator.openai_hq])
@pytest.mark.parametrize("failure, attempts", [
    (FileNotFoundError, 1), (ModuleNotFoundError, 1), (ImportError, 1), (ValueError, 1), (RuntimeError, 1),
    (requests.ConnectionError, 1), (TimeoutError, 3), (requests.ConnectTimeout, 3), (requests.ReadTimeout, 3),
    (httpx.ReadTimeout, 3),
])
def test_preload_only_retries_transient_model_errors(tmp_path, monkeypatch, engine, failure, attempts):
    source = _create_image(tmp_path / "page.png")
    worker = _make_worker([source], {source: None}, str(tmp_path / "out"))
    translator = MangaTranslator(params={"use_gpu": False, "models_ttl": 0})
    calls = []
    failed = []

    async def fail_preparation(detector):
        calls.append(detector)
        raise failure("detector unavailable")

    monkeypatch.setattr(translator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(translator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr("manga_translator.manga_translator.prepare_detection", fail_preparation)
    translator.add_file_failed_hook(lambda ctx: failed.append(ctx.image_name))
    config = Config(translator=TranslatorConfig(translator=engine))
    if attempts > 1:
        result, = _run_rounds(worker, translator, retries=2, config=config)
        assert failed == [source] * attempts
        assert not result["success"] and "detector unavailable" in result["error"]
    else:
        with pytest.raises(FileTranslationFailure, match="detector unavailable") as caught:
            _run_rounds(worker, translator, retries=2, config=config)
        assert not caught.value.retryable and isinstance(caught.value.original_error, failure)
        assert not failed
    assert len(calls) == attempts
    assert not translator._models_loaded and not translator.ignore_errors


def test_model_preparation_preserves_streaming_timeouts_and_cancellation():
    from manga_translator.manga_translator import _prepare_model

    class InterruptedBody:
        def stream(self, *args, **kwargs):
            raise ReadTimeoutError(None, "/weights", "stream timed out")

    async def receive():
        # requests.iter_content wraps urllib3 read timeouts in ConnectionError.
        response = requests.Response()
        response.raw = InterruptedBody()
        next(response.iter_content())

    async def cancel():
        raise asyncio.CancelledError

    with pytest.raises(requests.ConnectionError, match="stream timed out"):
        asyncio.run(_prepare_model(receive))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_prepare_model(cancel))


@pytest.mark.parametrize("replacement, engine", [(False, "openai"), (False, "openai_hq"), (True, "openai")])
@pytest.mark.parametrize("retries", [0, 2])
@pytest.mark.parametrize("problem", ["missing url", "corrupt model"])
def test_model_preload_failure_stops_the_worker_before_other_pages_and_folders(
    tmp_path, monkeypatch, replacement, engine, retries, problem,
):
    from manga_translator.utils.inference import InvalidModelMappingException
    from manga_translator.utils.path_manager import get_translated_images_dir

    sources = [_create_image(tmp_path / relative) for relative in ("A/1.png", "A/2.png", "B/3.png")]
    if replacement:
        for source in sources:
            _create_image(Path(get_translated_images_dir(source)) / Path(source).name)
    worker = _make_worker(
        sources, {path: str(Path(path).parent) for path in sources}, str(tmp_path / "out"), file_retry_count=retries,
    )
    worker.config_dict["cli"].update(replace_translation=replacement, use_gpu=False, models_ttl=0)
    worker.config_dict["translator"] = {"translator": engine}
    language = "zh_CN" if retries else "en_US"
    manager = I18nManager(locale_dir=os.path.join(DESKTOP_UI_ROOT, "locales"), config_language=language)
    monkeypatch.setattr(app_logic_mod, "get_i18n_manager", lambda: manager)
    worker.logger.error = lambda *_: None
    calls, failed, results, errors = [], [], [], []

    async def broken_detector(detector):
        calls.append(detector)
        if problem == "corrupt model":
            raise RuntimeError(problem)
        raise InvalidModelMappingException("detector", "model", problem)

    monkeypatch.setattr(MangaTranslator, "_set_image_context", lambda *_: None)
    monkeypatch.setattr(MangaTranslator, "_save_current_image_context", lambda *_: None)
    monkeypatch.setattr("manga_translator.manga_translator.prepare_detection", broken_detector)
    monkeypatch.setattr("desktop_qt_ui.utils.memory_cleanup.full_memory_cleanup", lambda **_: None)
    worker.file_failed.connect(failed.append)
    worker.finished.connect(results.extend)
    worker.error.connect(errors.append)
    asyncio.run(worker._do_processing())
    assert len(calls) == 1
    assert not failed and not results
    assert len(errors) == 1 and problem in errors[0]


@pytest.mark.parametrize("problem", ["source-moved", "project-missing", "project-pending"])
def test_incremental_skip_cannot_clear_failure_when_input_or_required_project_is_lost(tmp_path, problem):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.utils.path_manager import get_json_path

    source = _create_image(tmp_path / "src" / "page.png")
    output = tmp_path / "out"
    target = output / "page.png"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    translator = MangaTranslator(params={"use_gpu": False, "save_text": problem != "source-moved"})
    calls = []
    completed = _DummySignal()
    progress = _base_progress_context()

    class Backend:
        async def translate_batch(self, items, save_info, **_):
            calls.append(len(items))
            if len(calls) == 1:
                return [Context(image_name=source, translation_error="project write failed")]
            _create_image(target)
            if problem == "source-moved":
                Path(source).rename(tmp_path / "moved.png")
            elif problem == "project-pending":
                project = get_json_path(source)
                Path(project).write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")
                Path(pending_project_path(project)).touch()
            plan = plan_batch_inputs(translator, items, save_info)
            assert len(plan.skipped_contexts) == 1
            return plan.skipped_contexts

    result, = _run_rounds(
        worker, Backend(), retries=3, overwrite=False, config=Config(), completed=completed, progress=progress,
    )
    assert calls == [1, 1]
    assert not result["success"] and not result.get("skipped")
    assert "project write failed" in result["error"]
    assert progress["failed_count"] == 1 and progress["skipped_count"] == 0
    assert target.is_file() and not completed.events


def test_checkpoint_retirement_failure_survives_incremental_retry_and_final_audit(
    tmp_path, monkeypatch, blank_page_translator,
):
    from manga_translator.output_paths import pending_project_path
    from manga_translator.utils.path_manager import find_json_path, get_json_path

    source = _create_image(tmp_path / "page.png")
    output = tmp_path / "out"
    worker = _make_worker([source], {source: None}, str(output), overwrite=False)
    translator, attempts = blank_page_translator
    marker = Path(pending_project_path(get_json_path(source)))
    unlink = os.unlink
    completed = _DummySignal()

    def locked(path, *args, **kwargs):
        if Path(path) == marker:
            raise PermissionError("checkpoint busy")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", locked)
    config = Config(translator=TranslatorConfig(translator=Translator.openai))
    results = _run_rounds(worker, translator, retries=2, overwrite=False, completed=completed, config=config)
    assert attempts == [source] and not completed.events
    assert marker.exists() and find_json_path(source) is None
    with Image.open(output / "page.png") as image:
        image.load()
    audit = build_task_audit_report([source], {source: None}, results, output_folder=str(output))
    assert audit.failed_count == 1 and audit.succeeded_count == audit.skipped_count == 0
    assert "checkpoint busy" in audit.all_issue_entries[0].error


def test_folder_retry_completion_event_reuses_verified_skip_json_without_reread(tmp_path, monkeypatch):
    from manga_translator.utils.path_manager import get_json_path

    source = _create_image(tmp_path / "vol" / "001.png")
    out = tmp_path / "out"
    target = _create_image(out / "vol" / "001.png", (0, 200, 0))
    project = Path(get_json_path(source))
    project.write_text(json.dumps({source: {"regions": []}}), encoding="utf-8")

    # Pre-verified incremental skip entry must not re-read project JSON or call find_json_path again.
    reread_calls = []
    monkeypatch.setattr(
        app_logic_mod,
        "read_project_regions",
        lambda *a, **k: reread_calls.append(("read", a)) or [],
    )
    monkeypatch.setattr(
        app_logic_mod,
        "find_json_path",
        lambda *a, **k: reread_calls.append(("find", a)) or str(project),
    )
    verified_event = TranslationWorker._completion_event(
        {
            "original_path": source,
            "output_path": target,
            "json_path": str(project),
            "json_verified": True,
            "skipped": True,
        }
    )
    assert verified_event["json_path"] == os.path.abspath(str(project))
    assert verified_event["skipped"] is True
    assert reread_calls == []

    # Initial incremental skip without save_text/resume sets skip_project_lookup so thousands of
    # pre-existing JSON sidecars are never opened or parsed during large skips.
    skip_no_project_event = TranslationWorker._completion_event(
        {
            "original_path": source,
            "output_path": target,
            "json_path": None,
            "skipped": True,
            "skip_project_lookup": True,
        }
    )
    assert skip_no_project_event["json_path"] is None
    assert skip_no_project_event["skipped"] is True
    assert reread_calls == []

    # Unverified entries (e.g. retries / silent saves) must still validate via read_project_regions.
    unverified_event = TranslationWorker._completion_event(
        {
            "original_path": source,
            "output_path": target,
            "json_path": str(project),
            "skipped": False,
        }
    )
    assert unverified_event["json_path"] == os.path.abspath(str(project))
    assert [kind for kind, _ in reread_calls] == ["find", "read"]


def test_folder_skip_without_save_text_avoids_project_json_rereads_end_to_end(tmp_path, monkeypatch):
    from manga_translator.utils.path_manager import get_json_path

    vol = tmp_path / "vol"
    out = tmp_path / "out"
    pages = [_create_image(vol / f"{i:03d}.png") for i in range(10)]
    for i, src in enumerate(pages):
        _create_image(out / "vol" / f"{i:03d}.png", (0, 200, 0))
        project = Path(get_json_path(src))
        project.write_text(json.dumps({src: {"regions": []}}), encoding="utf-8")

    reread_calls = []
    monkeypatch.setattr(
        app_logic_mod,
        "read_project_regions",
        lambda *a, **k: reread_calls.append(("read", a)) or [],
    )
    monkeypatch.setattr(
        app_logic_mod,
        "find_json_path",
        lambda *a, **k: reread_calls.append(("find", a)) or None,
    )

    config_dict = {
        "cli": {
            "overwrite": False,
            "save_text": False,
            "load_text": False,
            "batch_size": 4,
            "file_retry_count": 1,
            "use_gpu": False,
        },
        "render": {},
        "upscale": {},
        "translator": {"translator": "none"},
        "detector": {},
        "colorizer": {},
        "inpainter": {},
        "ocr": {},
    }
    worker = TranslationWorker(
        pages,
        config_dict,
        str(out),
        REPO_ROOT,
        file_to_folder_map=dict.fromkeys(pages, str(vol)),
    )
    completed_events = []
    finished_results = []
    errors = []
    worker.file_completed.connect(completed_events.append)
    worker.finished.connect(finished_results.append)
    worker.error.connect(errors.append)

    asyncio.run(worker._do_processing())

    assert not errors
    assert len(finished_results) == 1
    assert len(finished_results[0]) == 10
    assert all(entry.get("skipped") for entry in finished_results[0])
    assert len(completed_events) == 10
    assert all(ev.get("skipped") is True and ev.get("json_path") is None for ev in completed_events)
    assert reread_calls == []
