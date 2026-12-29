import _bootstrap  # noqa: F401, I001
import builtins
import importlib.util
from types import SimpleNamespace

from desktop_qt_ui.core import git_update_helpers
from services import update_service
from services.update_service import UpdateInfo, compare_versions
from ui.main_page import view as main_view_module
from ui.main_page.pages import about_page

ROOT = _bootstrap.ROOT


def _load_maintenance_launcher():
    path = ROOT / "packaging" / "launch.py"
    spec = importlib.util.spec_from_file_location("maintenance_launch_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


maintenance_launch = _load_maintenance_launcher()



def test_compare_versions_handles_v_prefix_and_missing_patch_parts():
    assert compare_versions("v2.2.11", "2.2.10") == 1
    assert compare_versions("2.2", "v2.2.0") == 0
    assert compare_versions("2.1.99", "2.2") == -1


def test_git_commands_use_no_window_creation_flags_and_disable_prompts(monkeypatch, tmp_path):
    captured = {}

    def fake_run(args, **kwargs):
        captured.update(kwargs)
        return git_update_helpers.subprocess.CompletedProcess(args, 0, "ok\n", "")

    monkeypatch.setattr(git_update_helpers.subprocess, "run", fake_run)
    monkeypatch.setattr(git_update_helpers, "_GIT_CREATION_FLAGS", 0x08000000)

    assert git_update_helpers.git_output(tmp_path, ["status"], executable="git") == "ok"
    assert captured["creationflags"] == 0x08000000
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GCM_INTERACTIVE"] == "Never"


def test_update_info_reports_only_newer_release_as_available():
    newer = UpdateInfo("2.2.10", "2.2.11", "https://example.test", "", "")
    same = UpdateInfo("2.2.10", "2.2.10", "https://example.test", "", "")
    unknown = UpdateInfo("unknown", "unknown", "https://example.test", "", "")
    assert newer.is_update_available
    assert not same.is_update_available
    assert not unknown.is_update_available


def test_update_info_reports_remote_commit_gap_without_version_change():
    info = UpdateInfo(
        "2.2.10",
        "2.2.10",
        "https://example.test/commit/remote",
        "",
        "",
        current_commit="local",
        latest_commit="remote",
        commits_behind=2,
    )
    assert info.is_update_available


def test_fetch_latest_release_reads_matching_remote_changelog(monkeypatch):
    requested_files = []

    def fake_remote_file(_root, _branch, relative_path, **_kwargs):
        requested_files.append(relative_path)
        return {
            "packaging/VERSION": "v2.2.10",
            "doc/CHANGELOG_v2.2.10.md": "# v2.2.10 更新日志\n\n- 修复更新流程",
        }[relative_path]

    monkeypatch.setattr(update_service, "git_executable", lambda _root: "git")
    monkeypatch.setattr(
        update_service, "current_commit", lambda _root, **_kwargs: "local-commit"
    )
    monkeypatch.setattr(update_service, "fetch_origin", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        update_service,
        "remote_commit",
        lambda _root, _branch, **_kwargs: "remote-commit",
    )
    monkeypatch.setattr(update_service, "remote_file", fake_remote_file)
    monkeypatch.setattr(update_service, "commits_behind", lambda *_args, **_kwargs: 1)

    info = update_service.fetch_latest_release("2.2.9", branch="main")

    assert requested_files == [
        "packaging/VERSION",
        "doc/CHANGELOG_v2.2.10.md",
    ]
    assert info.release_notes.startswith("# v2.2.10 更新日志")
    assert info.release_url == (
        "https://github.com/hgmzhn/manga-translator-ui/releases/tag/v2.2.10"
    )


def test_launch_update_maintenance_passes_confirmed_branch_without_environment_flags(
    monkeypatch,
):
    captured = {}

    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(update_service.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(update_service.sys, "platform", "win32")

    assert update_service.launch_update_maintenance("beta")
    assert captured["args"][-3:] == ["--auto-update", "--branch", "beta"]
    assert "env" not in captured["kwargs"]


def test_automatic_full_update_skips_confirmation(monkeypatch):
    dependency_updates = []
    monkeypatch.setattr(
        maintenance_launch,
        "check_all_updates",
        lambda: (False, True, None, None, None, ["example-package"]),
    )
    monkeypatch.setattr(
        maintenance_launch,
        "update_runtime_dependencies",
        lambda args, req_file, missing: dependency_updates.append(missing) or True,
    )
    monkeypatch.setattr(
        builtins,
        "input",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("automatic update prompted for confirmation")
        ),
    )

    args = type("Args", (), {"requirements": "auto"})()
    assert maintenance_launch.run_full_update(args, automatic=True)
    assert dependency_updates == [["example-package"]]


def test_restart_desktop_ui_uses_current_maintenance_interpreter(monkeypatch):
    captured = {}

    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(maintenance_launch.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(maintenance_launch.sys, "platform", "win32")

    assert maintenance_launch.restart_desktop_ui()
    assert captured["args"] == [
        maintenance_launch.sys.executable,
        str(maintenance_launch.PATH_ROOT / "desktop_qt_ui" / "main.py"),
    ]
    assert captured["kwargs"]["cwd"] == maintenance_launch.PATH_ROOT
    assert captured["kwargs"]["creationflags"] & maintenance_launch.subprocess.DETACHED_PROCESS


def test_automatic_maintenance_restarts_after_update(monkeypatch):
    events = []
    monkeypatch.setattr(maintenance_launch, "init_language", lambda: None)
    monkeypatch.setattr(
        maintenance_launch,
        "run_full_update",
        lambda _args, automatic=False: events.append(("update", automatic)) or True,
    )
    monkeypatch.setattr(
        maintenance_launch,
        "restart_desktop_ui",
        lambda: events.append(("restart", True)) or True,
    )

    maintenance_launch.maintenance_menu(automatic=True)

    assert events == [("update", True), ("restart", True)]


def test_git_update_branch_detects_beta_and_falls_back_to_main(monkeypatch, tmp_path):
    monkeypatch.setattr(
        git_update_helpers, "current_branch", lambda _root, **_kwargs: ("beta", False)
    )
    assert git_update_helpers.update_branch(tmp_path, executable="git") == "beta"

    monkeypatch.setattr(
        git_update_helpers, "current_branch", lambda _root, **_kwargs: ("main", False)
    )
    assert git_update_helpers.update_branch(tmp_path, executable="git") == "main"

    monkeypatch.setattr(
        git_update_helpers, "current_branch", lambda _root, **_kwargs: ("v3.0.5", True)
    )
    assert git_update_helpers.update_branch(tmp_path, executable="git") == "main"

    monkeypatch.setattr(
        git_update_helpers,
        "current_branch",
        lambda _root, **_kwargs: ("feat/custom", False),
    )
    assert git_update_helpers.update_branch(tmp_path, executable="git") == "main"


def test_detect_initial_update_branch_uses_git_helper_and_validates(monkeypatch, tmp_path):
    monkeypatch.setattr(about_page, "git_executable", lambda _root: "git")
    monkeypatch.setattr(about_page, "update_branch", lambda _root, **_kwargs: "beta")
    assert about_page.detect_initial_update_branch(tmp_path) == "beta"

    monkeypatch.setattr(
        about_page, "update_branch", lambda _root, **_kwargs: "feat/other"
    )
    assert about_page.detect_initial_update_branch(tmp_path) == "main"


def test_about_branch_combo_defaults_to_detected_branch_and_keeps_manual_choice(
    monkeypatch,
):
    class _FakeCombo:
        def __init__(self):
            self.items = []
            self.current_index = -1
            self.blocked = False

        def blockSignals(self, flag):
            self.blocked = bool(flag)

        def clear(self):
            self.items.clear()

        def addItem(self, text, userData=None):
            self.items.append((text, userData))

        def setCurrentIndex(self, index):
            self.current_index = index

        def currentText(self):
            return self.items[self.current_index][0]

    monkeypatch.setattr(about_page, "detect_initial_update_branch", lambda: "beta")
    status_updates = []
    fake_view = SimpleNamespace(
        _t=lambda key: key,
        about_update_branch_combo=_FakeCombo(),
        _set_about_update_status=lambda key, **kwargs: status_updates.append(
            (key, kwargs)
        ),
    )

    about_page._populate_about_branch_combo(fake_view)
    assert fake_view._update_branch == "beta"
    assert fake_view.about_update_branch_combo.current_index == 1
    assert fake_view.about_update_branch_combo.blocked is False

    # User switches to Main manually; subsequent repopulation (e.g. language refresh)
    # must preserve that choice instead of overwriting it back to beta.
    fake_view.about_update_branch_combo.current_index = 0
    about_page._on_about_branch_changed(fake_view, 0)
    assert fake_view._update_branch == "main"
    assert status_updates[-1] == ("Update Branch Changed", {"name": "Main Branch"})

    about_page._populate_about_branch_combo(fake_view)
    assert fake_view._update_branch == "main"
    assert fake_view.about_update_branch_combo.current_index == 0


def test_main_view_initializes_update_branch_from_detected_branch(monkeypatch):
    class _FakeSignal:
        def connect(self, *_args, **_kwargs):
            pass

    class _FakeChecker:
        def __init__(self, _parent=None):
            self.check_finished = _FakeSignal()
            self.check_failed = _FakeSignal()
            self.checking_changed = _FakeSignal()
            self.checked_branches = []

        def check(self, _version, branch=None):
            self.checked_branches.append(branch)
            return True

    monkeypatch.setattr(main_view_module, "detect_initial_update_branch", lambda: "beta")
    monkeypatch.setattr(main_view_module, "get_config_service", lambda: object())
    monkeypatch.setattr(main_view_module, "get_i18n_manager", lambda: None)
    monkeypatch.setattr(main_view_module, "get_app_version", lambda: "3.0.5")
    monkeypatch.setattr(main_view_module, "UpdateChecker", _FakeChecker)
    monkeypatch.setattr(main_view_module.QTimer, "singleShot", lambda *_args: None)

    for method_name in (
        "_create_translation_page",
        "_create_translation_interface",
        "_create_settings_page",
        "_create_about_page",
        "_create_env_page",
        "_create_prompt_page",
        "_create_replacements_page",
        "_create_rich_text_rules_page",
        "_create_batch_edit_page",
        "_set_about_update_status",
        "_refresh_about_page_texts",
    ):
        monkeypatch.setattr(main_view_module.MainView, method_name, lambda self, *_a: None)

    controller = SimpleNamespace(
        state_manager=SimpleNamespace(
            is_translating_changed=_FakeSignal(),
            current_config_changed=_FakeSignal(),
        )
    )

    view = main_view_module.MainView(controller)
    assert view._update_branch == "beta"

    view.check_for_updates(auto=True)
    assert view.update_checker.checked_branches == ["beta"]


def test_update_info_allows_cross_branch_switch_without_false_positives():
    beta_to_main = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="beta1234",
        latest_commit="main5678",
        commits_behind=0,
        current_branch="beta",
        target_branch="main",
    )
    assert beta_to_main.is_branch_switch is True
    assert beta_to_main.is_update_available is True

    main_to_beta_same_commit = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="same1234",
        latest_commit="same1234",
        commits_behind=0,
        current_branch="main",
        target_branch="beta",
    )
    assert main_to_beta_same_commit.is_branch_switch is True
    assert main_to_beta_same_commit.is_update_available is True

    # Local ahead commits on the same branch must NOT trigger a false update prompt.
    same_branch_ahead = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="local999",
        latest_commit="remote11",
        commits_behind=0,
        current_branch="main",
        target_branch="main",
    )
    assert same_branch_ahead.is_branch_switch is False
    assert same_branch_ahead.is_update_available is False

    # Detached tags or custom dev branches must NOT nag users to overwrite HEAD.
    detached_tag = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="same1234",
        latest_commit="same1234",
        commits_behind=0,
        current_branch="",
        target_branch="main",
    )
    assert detached_tag.is_branch_switch is False
    assert detached_tag.is_update_available is False

    custom_branch = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="dev12345",
        latest_commit="main5678",
        commits_behind=0,
        current_branch="feat/custom",
        target_branch="main",
    )
    assert custom_branch.is_branch_switch is False
    assert custom_branch.is_update_available is False


def test_fetch_latest_release_marks_beta_to_main_switch_available(monkeypatch):
    monkeypatch.setattr(update_service, "git_executable", lambda _root: "git")
    monkeypatch.setattr(
        update_service, "current_branch", lambda _root, **_kwargs: ("beta", False)
    )
    monkeypatch.setattr(
        update_service, "current_commit", lambda _root, **_kwargs: "f029e79e1234"
    )
    monkeypatch.setattr(update_service, "fetch_origin", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        update_service,
        "remote_commit",
        lambda _root, _branch, **_kwargs: "8d1f2f815678",
    )
    monkeypatch.setattr(
        update_service,
        "remote_file",
        lambda _root, _branch, path, **_kwargs: (
            "3.0.5" if path == "packaging/VERSION" else ""
        ),
    )
    monkeypatch.setattr(update_service, "commits_behind", lambda *_args, **_kwargs: 0)

    info = update_service.fetch_latest_release("3.0.5", branch="main")
    assert info.current_branch == "beta"
    assert info.target_branch == "main"
    assert info.commits_behind == 0
    assert info.is_branch_switch is True
    assert info.is_update_available is True

    monkeypatch.setattr(
        update_service, "current_branch", lambda _root, **_kwargs: ("v3.0.5", True)
    )
    detached_info = update_service.fetch_latest_release("3.0.5", branch="main")
    assert detached_info.current_branch == ""
    assert detached_info.is_branch_switch is False
    assert detached_info.is_update_available is False


def test_on_update_check_finished_opens_dialog_for_branch_switch():
    statuses = []
    shown = []
    release_btn_visible = []
    fake_view = SimpleNamespace(
        _t=lambda key, **kwargs: (
            {"Main Branch": "Main（稳定版）", "Beta Branch": "Beta（测试版）"}.get(
                key, key
            )
            if not kwargs
            else f"{key}:{kwargs}"
        ),
        _set_about_update_status=lambda key, **kwargs: statuses.append((key, kwargs)),
        _show_update_dialog=lambda info: shown.append(info),
        about_open_release_button=SimpleNamespace(
            setVisible=lambda v: release_btn_visible.append(v)
        ),
    )

    info = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="f029e79e1234",
        latest_commit="8d1f2f815678",
        commits_behind=0,
        current_branch="beta",
        target_branch="main",
    )

    main_view_module.MainView._on_update_check_finished(fake_view, info)

    assert statuses == [
        (
            "Branch Switch Available Status",
            {"branch": "Main（稳定版）", "version": "3.0.5"},
        )
    ]
    assert release_btn_visible == [True]
    assert shown == [info]

    # Even if the combo changes while a check is in flight, maintenance launch must
    # honor the branch shown in the update dialog rather than the stale combo value.
    launched = []
    fake_view._update_branch = "beta"
    fake_view._dialog_parent = lambda: None
    monkeypatch_orig = main_view_module.launch_update_maintenance
    main_view_module.launch_update_maintenance = lambda branch: launched.append(branch) or True
    try:
        assert main_view_module.MainView.start_update_maintenance(fake_view) is True
    finally:
        main_view_module.launch_update_maintenance = monkeypatch_orig
    assert launched == ["main"]


_QT_APP = None


def test_update_dialog_renders_branch_switch_copy_without_zero_behind():
    global _QT_APP
    from PyQt6.QtWidgets import QApplication, QLabel, QPushButton

    app = QApplication.instance()
    if app is None:
        _QT_APP = QApplication([])
        app = _QT_APP
    translations = {
        "Switch Update Branch": "切换更新分支",
        "Main Branch": "Main（稳定版）",
        "Beta Branch": "Beta（测试版）",
        "Update Branch Switch Summary": "分支：{current_branch} → {target_branch}（版本：{current} → {latest}）",
        "Update Commit Switch Summary": "提交：{current} → {latest}",
        "Update Commit Summary": "提交：{current} → {latest} · 落后 {count} 个",
        "Update Log": "更新日志",
        "No Release Notes": "无更新日志",
        "Later": "稍后",
        "Switch Now": "立即切换",
        "Open Release Page": "打开发布页",
    }

    def fake_t(key, **kwargs):
        template = translations.get(key, key)
        return template.format(**kwargs) if kwargs else template

    info = UpdateInfo(
        "3.0.5",
        "3.0.5",
        "https://example.test",
        "",
        "",
        current_commit="f029e79e12345678",
        latest_commit="8d1f2f819abcdef0",
        commits_behind=0,
        current_branch="beta",
        target_branch="main",
    )

    dialog = about_page.UpdateDialog(info, fake_t, parent=None, on_update=lambda: True)
    try:
        label_texts = [lbl.text() for lbl in dialog.findChildren(QLabel)]
        button_texts = [btn.text() for btn in dialog.findChildren(QPushButton)]
        assert dialog.windowTitle() == "切换更新分支"
        assert "切换更新分支" in label_texts
        assert (
            "分支：Beta（测试版） → Main（稳定版）（版本：3.0.5 → 3.0.5）"
            in label_texts
        )
        assert "提交：f029e79e1234 → 8d1f2f819abc" in label_texts
        assert not any("落后 0 个" in text for text in label_texts)
        assert "立即切换" in button_texts
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()
