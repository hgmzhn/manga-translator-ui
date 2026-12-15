import _bootstrap  # noqa: F401, I001

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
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
_EDITOR_FORBIDDEN = frozenset({"app_logic", "main", "main_window", "ui", "widgets"})

# 历史基线遗留的 editor -> ui 引用，锁定具体条目以阻止新增反向依赖而不破坏现有弹窗测试契约
_EDITOR_BASELINE_ALLOWLIST = frozenset(
    {
        ("desktop_qt_ui/editor/alignment_service.py", "ui.editor.graphics_items"),
        ("desktop_qt_ui/editor/editor_controller.py", "ui.widgets.toast_notification"),
        ("desktop_qt_ui/editor/editor_logic.py", "ui.secondary_pages.folder_dialog"),
    }
)
_ALLOWED_RUNTIME_PATH_DESKTOP_UI_FRAGMENT = 'os.path.join(app_dir, "desktop_qt_ui", "locales")'


def _collect_imports(py_file: Path) -> list[tuple[int, str]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            if node.module:
                imports.append((node.lineno, f"{prefix}{node.module}"))
                if node.module == "desktop_qt_ui":
                    for alias in node.names:
                        if alias.name != "*":
                            imports.append((node.lineno, f"{prefix}{node.module}.{alias.name}"))
            else:
                for alias in node.names:
                    if alias.name != "*":
                        imports.append((node.lineno, f"{prefix}{alias.name}"))
    return imports


def _resolve_import_target(
    py_file: Path,
    module: str,
    *,
    package_root: Path | None = None,
    strip_package_prefix: str | None = None,
) -> str:
    """将相对导入与包限定导入解析为便于层级判定的目标模块路径。"""
    if not module.startswith("."):
        if strip_package_prefix:
            prefix = f"{strip_package_prefix}."
            if module.startswith(prefix):
                return module[len(prefix) :]
        return module

    level = len(module) - len(module.lstrip("."))
    rest = module[level:]
    if package_root is None:
        return module

    rel_parts = py_file.relative_to(package_root).parts
    # 包目录链（去掉文件名）：若为 __init__.py 则自身即包目录最后一段
    pkg_parts = list(rel_parts[:-1])
    up = level - 1
    if up > len(pkg_parts):
        # 超出 package_root 上级：若剥离一层等于仓库根，视作跨根导入（如 ..manga_translator）
        if rest:
            return rest
        return module
    anchor = pkg_parts[: len(pkg_parts) - up]
    if rest:
        anchor.extend(rest.split("."))
    resolved = ".".join(anchor)
    if strip_package_prefix and resolved.startswith(f"{strip_package_prefix}."):
        return resolved[len(strip_package_prefix) + 1 :]
    return resolved


def _scan_forbidden_imports(
    base_dir: Path,
    forbidden_tops: frozenset[str],
    *,
    package_root: Path | None = None,
    strip_package_prefix: str | None = None,
    root_dir: Path = ROOT,
    allowlist: frozenset[tuple[str, str]] = frozenset(),
) -> dict[str, list[str]]:
    violations: dict[str, list[str]] = {}
    for py_file in sorted(base_dir.rglob("*.py")):
        rel = py_file.relative_to(root_dir).as_posix()
        hits = []
        for lineno, raw_module in _collect_imports(py_file):
            resolved = _resolve_import_target(
                py_file,
                raw_module,
                package_root=package_root,
                strip_package_prefix=strip_package_prefix,
            )
            if not resolved or resolved.startswith("."):
                continue
            top = resolved.split(".", 1)[0]
            if top in forbidden_tops and (rel, resolved) not in allowlist:
                hits.append(f"L{lineno}: {raw_module} -> {resolved}")
        if hits:
            violations[rel] = hits
    return violations


def test_engine_has_no_desktop_ui_imports_or_dynamic_loading():
    """`manga_translator` 引擎与服务端不得导入或动态加载 `desktop_qt_ui`。"""
    forbidden = _DESKTOP_INTERNAL_TOP_PACKAGES | {"desktop_qt_ui"}
    import_violations = _scan_forbidden_imports(
        MANGA_TRANSLATOR_DIR,
        forbidden,
        package_root=ROOT,
    )
    assert not import_violations, f"Engine imports desktop UI modules: {import_violations}"

    literal_violations: dict[str, list[str]] = {}
    for py_file in sorted(MANGA_TRANSLATOR_DIR.rglob("*.py")):
        rel = py_file.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), 1):
            if "desktop_qt_ui" not in line:
                continue
            # 仅豁免 runtime_paths.py 中已知的静态 locales 回退目录拼接，其余引用与动态加载均禁止
            if rel == "manga_translator/runtime_paths.py" and _ALLOWED_RUNTIME_PATH_DESKTOP_UI_FRAGMENT in line:
                continue
            literal_violations.setdefault(rel, []).append(f"L{lineno}: {line.strip()}")
    assert not literal_violations, f"Unexpected 'desktop_qt_ui' references: {literal_violations}"


def test_desktop_core_utils_services_layer_boundaries():
    """桌面端保持 core <- utils <- services <- editor <- ui 单向依赖，并阻止 editor 新增反向依赖。"""
    scan_kwargs = {
        "package_root": DESKTOP_UI_DIR,
        "strip_package_prefix": "desktop_qt_ui",
    }
    core_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "core", _CORE_FORBIDDEN, **scan_kwargs)
    utils_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "utils", _UTILS_FORBIDDEN, **scan_kwargs)
    services_violations = _scan_forbidden_imports(DESKTOP_UI_DIR / "services", _SERVICES_FORBIDDEN, **scan_kwargs)
    editor_violations = _scan_forbidden_imports(
        DESKTOP_UI_DIR / "editor",
        _EDITOR_FORBIDDEN,
        allowlist=_EDITOR_BASELINE_ALLOWLIST,
        **scan_kwargs,
    )

    assert not core_violations, f"core layer upward imports: {core_violations}"
    assert not utils_violations, f"utils layer upward imports: {utils_violations}"
    assert not services_violations, f"services layer upward imports: {services_violations}"
    assert not editor_violations, f"editor layer upward imports: {editor_violations}"


def test_layer_scanner_catches_relative_and_package_qualified_imports(tmp_path):
    """分层扫描器能识别相对导入与 desktop_qt_ui.* 包限定导入，同时放行合法向下依赖。"""
    fake_desktop = tmp_path / "desktop_qt_ui"
    utils_dir = fake_desktop / "utils"
    core_dir = fake_desktop / "core"
    utils_dir.mkdir(parents=True)
    core_dir.mkdir(parents=True)

    (utils_dir / "bad_relative.py").write_text("from ..ui import widgets\n", encoding="utf-8")
    (utils_dir / "bad_relative_pkg.py").write_text("from .. import ui\n", encoding="utf-8")
    (utils_dir / "bad_qualified.py").write_text(
        "from desktop_qt_ui.ui.widgets.font_combo_box import FontComboBox\n",
        encoding="utf-8",
    )
    (utils_dir / "bad_qualified_pkg.py").write_text(
        "from desktop_qt_ui import ui\n",
        encoding="utf-8",
    )
    (utils_dir / "good_relative.py").write_text("from ..core import types\n", encoding="utf-8")
    (utils_dir / "good_qualified.py").write_text(
        "from desktop_qt_ui.core import export_models\n",
        encoding="utf-8",
    )

    violations = _scan_forbidden_imports(
        utils_dir,
        _UTILS_FORBIDDEN,
        package_root=fake_desktop,
        strip_package_prefix="desktop_qt_ui",
        root_dir=tmp_path,
    )
    assert set(violations) == {
        "desktop_qt_ui/utils/bad_relative.py",
        "desktop_qt_ui/utils/bad_relative_pkg.py",
        "desktop_qt_ui/utils/bad_qualified.py",
        "desktop_qt_ui/utils/bad_qualified_pkg.py",
    }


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


def test_local_config_service_loads_validates_and_preserves_app_output_path(tmp_path, monkeypatch):
    """无 Qt LocalConfigService 能隔离目录加载、回写规范化类型、校验 app 字段并保留 CLI 原有默认值。"""
    from manga_translator.utils import local_config
    from manga_translator.utils.dotenv_utils import APP_DOTENV_PATH_ENV
    from manga_translator.utils.local_config import LocalConfigService

    monkeypatch.setattr(local_config, "ensure_default_prompt_and_param_files", lambda **_kwargs: None)
    monkeypatch.setenv(APP_DOTENV_PATH_ENV, str(tmp_path / ".env"))

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    user_cfg = cfg_dir / "config.json"
    user_cfg.write_text(
        json.dumps(
            {
                "app": {"last_output_path": str(tmp_path / "out")},
                "translator": {"translator": "invalid_translator_value"},
                "cli": {"batch_size": "4", "load_text": "false"},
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
    # 部分配置缺失字段时必须保留 CLI 原先来自 AppSettings 的默认值
    assert dumped["translator"]["target_lang"] == "CHS"
    assert dumped["translator"]["high_quality_prompt_path"] == "dict/prompt_example.yaml"
    assert dumped["cli"]["save_text"] is True
    assert dumped["cli"]["overwrite"] is True
    assert dumped["cli"]["format"] == "不指定"
    assert dumped["mask_dilation_offset"] == 70
    assert dumped["inpainter"]["inpainter"] == "lama_mpe"
    assert dumped["ocr"]["use_hybrid_ocr"] is True
    # 校验后的规范化类型必须写回快照，避免字符串传入 direct 模式
    assert dumped["cli"]["batch_size"] == 4
    assert isinstance(dumped["cli"]["batch_size"], int)
    assert dumped["cli"]["load_text"] is False
    assert snap.cli.batch_size == 4
    assert snap.cli.load_text is False

    # app=null 或 app.last_output_path 非字符串时按键回退，不得破坏读取
    bad_app_cfg = tmp_path / "bad_app.json"
    bad_app_cfg.write_text(
        json.dumps({"app": None, "cli": {"batch_size": 2}}),
        encoding="utf-8",
    )
    assert service.load_config_file(str(bad_app_cfg)) is True
    assert isinstance(service.get_config().model_dump()["app"], dict)
    assert service.get_config().app.last_output_path == ""
    assert service.get_config().cli.batch_size == 2

    bad_out_cfg = tmp_path / "bad_out.json"
    bad_out_cfg.write_text(
        json.dumps({"app": {"last_output_path": 123}}),
        encoding="utf-8",
    )
    assert service.load_config_file(str(bad_out_cfg)) is True
    assert service.get_config().app.last_output_path == ""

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


def test_text_workflow_large_json_preserves_decimals_and_keeps_original_on_replace_failure(
    tmp_path, monkeypatch
):
    """大文件 ijson 写回不得截断小数，且替换失败时原 JSON 文件必须保持完整。"""
    from manga_translator.utils import text_workflow

    template_path = tmp_path / "tpl.txt"
    template_path.write_text("<original>\t<translated>", encoding="utf-8")
    txt_path = tmp_path / "trans.txt"
    txt_path.write_text("hello\t世界", encoding="utf-8")
    json_path = tmp_path / "proj.json"
    original_payload = {
        "page1.png": {
            "regions": [{"text": "hello", "translation": "old", "font_size_offset": 1.5}],
            "paste_overlays": [{"id": "p1", "opacity": 0.5}],
        }
    }
    json_path.write_text(json.dumps(original_payload), encoding="utf-8")

    # 强制走 >50MB 的 _load_large_json_optimized 分支
    orig_getsize = text_workflow.os.path.getsize
    monkeypatch.setattr(
        text_workflow.os.path,
        "getsize",
        lambda p: 60 * 1024 * 1024 if str(p) == str(json_path) else orig_getsize(p),
    )

    msg = text_workflow.safe_update_large_json_from_text(
        str(txt_path), str(json_path), str(template_path)
    )
    assert msg.startswith("成功更新 1 条翻译")
    updated = json.loads(json_path.read_text(encoding="utf-8"))
    assert updated["page1.png"]["regions"][0]["translation"] == "世界"
    assert updated["page1.png"]["regions"][0]["font_size_offset"] == 1.5
    assert updated["page1.png"]["paste_overlays"][0]["opacity"] == 0.5

    # 当 os.replace 失败时，原 JSON 不能被提前删除，临时文件应被清理
    txt_path.write_text("hello\t新世界", encoding="utf-8")
    monkeypatch.setattr(
        text_workflow.os,
        "replace",
        lambda _src, _dst: (_ for _ in ()).throw(PermissionError("locked")),
    )
    err_msg = text_workflow.safe_update_large_json_from_text(
        str(txt_path), str(json_path), str(template_path)
    )
    assert err_msg.startswith("错误：")
    assert json.loads(json_path.read_text(encoding="utf-8"))["page1.png"]["regions"][0]["translation"] == "世界"
    assert not list(tmp_path.glob("*.tmp"))


def test_async_job_manager_rejects_submissions_during_shutdown():
    """关闭开始后提交的新协程应返回 None，不会滞留未完成的孤儿 Future。"""
    from core.async_job_manager import AsyncJobManager

    manager = AsyncJobManager()
    try:
        async def _noop():
            return 1

        with manager._lock:
            manager._stopping = True

        coro = _noop()
        try:
            assert manager.submit_coroutine(coro) is None
        finally:
            coro.close()
    finally:
        with manager._lock:
            manager._stopping = False
        manager.shutdown(wait=True)


def test_export_job_copies_ndarray_source_and_accepts_alias_export_base(tmp_path):
    """ExportJob 应对 ndarray 源图独立拷贝，且同款模块双导入路径产生的 ExportBase 身份一致。"""
    import core.export_models as core_export
    import desktop_qt_ui.core.export_models as pkg_export
    from services.export_service import ExportJob

    assert pkg_export.ExportBase is core_export.ExportBase
    assert pkg_export.InpaintKey is core_export.InpaintKey

    src_arr = np.full((4, 4, 3), 10, dtype=np.uint8)
    base = pkg_export.ExportBase("source", src_arr, src_arr, None)
    job = ExportJob(
        automatic=False,
        source_path=str(tmp_path / "src.png"),
        output_path=str(tmp_path / "out.png"),
        export_base=base,
        regions=[],
        config={},
    )
    try:
        src_arr[:] = 250
        assert np.asarray(job.export_base.source_image)[0, 0, 0] == 10
    finally:
        job.release_resources()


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
    import ui.widgets.font_combo_box as ui_font_combo
    import utils.font_list as utils_font_list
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
    assert utils_font_list.FontComboBox is ui_font_combo.FontComboBox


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
