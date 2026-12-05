import _bootstrap  # noqa: F401, I001

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from PyQt6.QtWidgets import QApplication

ROOT = _bootstrap.ROOT
MANGA_TRANSLATOR_DIR = ROOT / "manga_translator"
DESKTOP_UI_DIR = ROOT / "desktop_qt_ui"

_DESKTOP_INTERNAL_TOP_PACKAGES = frozenset(
    {"app_logic", "core", "editor", "main", "main_window", "services", "ui", "utils", "widgets"}
)
_CORE_FORBIDDEN = frozenset({"app_logic", "editor", "main", "main_window", "services", "ui", "utils", "widgets"})
_UTILS_FORBIDDEN = frozenset({"app_logic", "editor", "main", "main_window", "services", "ui", "widgets"})
_SERVICES_FORBIDDEN = frozenset({"app_logic", "editor", "main", "main_window", "ui", "widgets"})


def _collect_imports(py_file: Path) -> list[tuple[int, str]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            imports.append((node.lineno, f"{prefix}{node.module or ''}"))
    return imports


def _scan_forbidden_imports(base_dir: Path, forbidden_tops: frozenset[str]) -> dict[str, list[str]]:
    violations: dict[str, list[str]] = {}
    for py_file in sorted(base_dir.rglob("*.py")):
        hits = []
        for lineno, module in _collect_imports(py_file):
            if module.startswith("."):
                continue
            top = module.split(".", 1)[0]
            if top in forbidden_tops:
                hits.append(f"L{lineno}: {module}")
        if hits:
            violations[py_file.relative_to(ROOT).as_posix()] = hits
    return violations


def test_engine_has_no_desktop_ui_imports_or_dynamic_loading():
    """`manga_translator` 引擎与服务端不得导入或动态加载 `desktop_qt_ui`。"""
    forbidden = _DESKTOP_INTERNAL_TOP_PACKAGES | {"desktop_qt_ui"}
    import_violations = _scan_forbidden_imports(MANGA_TRANSLATOR_DIR, forbidden)
    assert not import_violations, f"Engine imports desktop UI modules: {import_violations}"

    literal_violations: dict[str, list[str]] = {}
    for py_file in sorted(MANGA_TRANSLATOR_DIR.rglob("*.py")):
        rel = py_file.relative_to(ROOT).as_posix()
        # 仅允许 runtime_paths 作为可选静态目录回退探测，不涉及代码导入
        if rel == "manga_translator/runtime_paths.py":
            continue
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), 1):
            if "desktop_qt_ui" in line:
                literal_violations.setdefault(rel, []).append(f"L{lineno}: {line.strip()}")
    assert not literal_violations, f"Unexpected 'desktop_qt_ui' references: {literal_violations}"


def test_desktop_core_utils_services_layer_boundaries():
    """桌面端严格保持 core <- utils <- services <- editor <- ui 单向依赖。"""
    core_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "core", _CORE_FORBIDDEN)
    utils_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "utils", _UTILS_FORBIDDEN)
    services_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "services", _SERVICES_FORBIDDEN)

    assert not core_violations, f"core layer upward imports: {core_violations}"
    assert not utils_violations, f"utils layer upward imports: {utils_violations}"
    assert not services_violations, f"services layer upward imports: {services_violations}"


def test_engine_local_mode_and_shared_helpers_import_without_qt_or_desktop_ui():
    """在拦截 PyQt6 与 desktop_qt_ui 的纯净子进程中验证引擎关键模块可独立运行。"""
    probe = """
import sys

class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top in {"desktop_qt_ui", "PyQt6", "qfluentwidgets"}:
            raise ImportError(f"Blocked forbidden dependency: {fullname}")
        return None

sys.meta_path.insert(0, _Blocker())

import manga_translator.mode.local as local_mode
import manga_translator.mode.subprocess_manager as subprocess_manager
import manga_translator.utils.file_discovery as file_discovery
import manga_translator.utils.local_config as local_config
import manga_translator.utils.paste_overlay_state as paste_overlay_state
import manga_translator.utils.text_workflow as text_workflow

assert callable(local_mode.run_local_mode)
assert callable(subprocess_manager.translate_with_subprocess)
assert callable(file_discovery.collect_image_files)
assert callable(local_config.LocalConfigService)
assert callable(paste_overlay_state.compose_paste_overlays)
assert callable(text_workflow.safe_update_large_json_from_text)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_local_config_service_loads_validates_and_preserves_app_output_path(tmp_path):
    """无 Qt LocalConfigService 能逐键验证配置、保留 app.last_output_path 并加载 .env。"""
    from manga_translator.utils.local_config import LocalConfigService

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    user_cfg = cfg_dir / "config.json"
    user_cfg.write_text(
        json.dumps(
            {
                "app": {"last_output_path": str(tmp_path / "out")},
                "translator": {"translator": "invalid_translator_value", "target_lang": "ENG"},
                "cli": {"batch_size": 4, "load_text": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = LocalConfigService(str(tmp_path), config_dir=str(cfg_dir))
    snap = service.get_config()
    dumped = snap.model_dump()

    assert snap.app.last_output_path == str(tmp_path / "out")
    assert dumped["translator"]["translator"] == "openai_hq"
    assert dumped["translator"]["target_lang"] == "ENG"
    assert dumped["cli"]["batch_size"] == 4
    assert dumped["cli"]["load_text"] is True
    assert service.load_config_file(str(tmp_path / "missing.json")) is False


def test_file_discovery_natural_sort_and_folder_collection(tmp_path):
    from manga_translator.utils.file_discovery import (
        collect_image_files,
        natural_sort_key,
    )

    names = ["page10.png", "page2.png", "page1.png"]
    assert sorted(names, key=natural_sort_key) == ["page1.png", "page2.png", "page10.png"]

    ch2 = tmp_path / "ch2"
    ch10 = tmp_path / "ch10"
    work = ch2 / "manga_translator_work"
    ch2.mkdir()
    ch10.mkdir()
    work.mkdir()
    (ch2 / "10.png").write_bytes(b"")
    (ch2 / "2.png").write_bytes(b"")
    (ch10 / "1.png").write_bytes(b"")
    (work / "ignored.png").write_bytes(b"")

    collected = collect_image_files([str(ch10), str(ch2)], recursive=True)
    assert [Path(p).relative_to(tmp_path).as_posix() for p in collected] == [
        "ch2/2.png",
        "ch2/10.png",
        "ch10/1.png",
    ]


def test_runtime_paths_get_locales_dir_resolution(tmp_path, monkeypatch):
    from manga_translator.runtime_paths import LOCALES_DIR_ENV, get_locales_dir

    custom_locales = tmp_path / "custom_locales"
    custom_locales.mkdir()
    monkeypatch.setenv(LOCALES_DIR_ENV, str(custom_locales))
    assert get_locales_dir() == str(custom_locales.resolve())

    monkeypatch.delenv(LOCALES_DIR_ENV, raising=False)
    default_locales = get_locales_dir()
    assert default_locales is not None
    assert Path(default_locales).is_dir()


def test_backward_compatibility_reexports_preserve_object_identity():
    """旧路径的兼容重导出必须指向唯一真实对象，避免双类 isinstance 失效。"""
    import core.async_job_manager as core_async
    import core.export_models as core_export
    import core.resource_manager as core_res
    import core.rich_text_editing as core_rte
    import core.rich_text_presets as core_rtp
    import core.types as core_types
    import desktop_qt_ui.editor.paste_overlay_state as ui_paste
    import desktop_qt_ui.services.workflow_service as ui_workflow
    import editor.controller_export_service as editor_export
    import editor.core as editor_core
    import editor.document_state as editor_doc
    import editor.image_utils as editor_img
    import editor.inpaint_state as editor_inpaint
    import editor.rich_text_editing as editor_rte
    import editor.rich_text_presets as editor_rtp
    import manga_translator.utils.paste_overlay_state as engine_paste
    import manga_translator.utils.text_workflow as engine_workflow
    import services.export_service as svc_export
    import utils.image_conversion as utils_img

    assert ui_workflow.safe_update_large_json_from_text is engine_workflow.safe_update_large_json_from_text
    assert ui_workflow.generate_translated_text is engine_workflow.generate_translated_text
    assert ui_paste.compose_paste_overlays is engine_paste.compose_paste_overlays
    assert ui_paste.parse_page_paste_overlays is engine_paste.parse_page_paste_overlays

    assert editor_core.AsyncJobManager is core_async.AsyncJobManager
    assert editor_core.ResourceManager is core_res.ResourceManager
    assert editor_core.MaskType is core_types.MaskType
    assert editor_doc.ExportBase is core_export.ExportBase
    assert editor_inpaint.InpaintKey is core_export.InpaintKey
    assert editor_export.ExportJob is svc_export.ExportJob
    assert editor_img.image_like_to_pil is utils_img.image_like_to_pil
    assert editor_rte.apply_style_to_range is core_rte.apply_style_to_range
    assert editor_rtp.RichTextPresetStore is core_rtp.RichTextPresetStore


def test_font_combo_updates_via_catalog_listener_without_ui_dependency_in_utils():
    from ui.widgets.font_combo_box import FontComboBox
    from utils.font_list import is_system_fonts_enabled, set_system_fonts_enabled

    app = QApplication.instance() or QApplication([])
    assert app is not None

    initial = is_system_fonts_enabled()
    combo = FontComboBox()
    try:
        set_system_fonts_enabled(False)
        assert combo._include_system_fonts is False
        set_system_fonts_enabled(True)
        assert combo._include_system_fonts is True
    finally:
        set_system_fonts_enabled(initial)
        combo.deleteLater()
