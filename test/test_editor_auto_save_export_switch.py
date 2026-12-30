import _bootstrap  # noqa: F401, I001

from types import SimpleNamespace

import pytest

from editor.controller_document_service import EditorControllerDocumentService


class _ExportState:
    def has_unsaved_changes(self):
        return True


class _Controller:
    def __init__(self, *, auto_save: bool, auto_export: bool, suppress_warning: bool):
        self.export_service = _ExportState()
        self.config_service = SimpleNamespace(
            get_config=lambda: SimpleNamespace(
                app=SimpleNamespace(
                    editor_auto_save_on_switch=auto_save,
                    editor_auto_export_on_switch=auto_export,
                    editor_suppress_unsaved_warning=suppress_warning,
                )
            )
        )
        self.logger = SimpleNamespace(warning=lambda *args, **kwargs: None)
        self.saved = 0
        self.exported = []
        self.committed = 0

    def commit_pending_edits(self):
        self.committed += 1

    def save_editor_state(self):
        self.saved += 1
        return True

    def export_image(self, automatic=False):
        self.exported.append(bool(automatic))
        return object()


@pytest.mark.parametrize(
    (
        "auto_save",
        "auto_export",
        "suppress_warning",
        "expected_saved",
        "expected_exported",
        "expected_prompts",
    ),
    [
        (True, False, False, 1, [], 0),
        (False, True, False, 0, [True], 0),
        (True, True, False, 1, [True], 0),
        (False, False, False, 0, [], 1),
        (False, False, True, 0, [], 0),
    ],
)
def test_image_switch_uses_distinct_auto_save_and_auto_export_modes(
    monkeypatch,
    auto_save,
    auto_export,
    suppress_warning,
    expected_saved,
    expected_exported,
    expected_prompts,
):
    controller = _Controller(
        auto_save=auto_save,
        auto_export=auto_export,
        suppress_warning=suppress_warning,
    )
    service = EditorControllerDocumentService(controller)
    loaded = []
    monkeypatch.setattr(service, "do_load_image", loaded.append)
    prompts = []
    monkeypatch.setattr(
        service,
        "_ask_unsaved_action",
        lambda: prompts.append(True) or "discard",
    )

    service.load_image_and_regions("next.png")

    assert controller.committed == 1
    assert controller.saved == expected_saved
    assert controller.exported == expected_exported
    assert loaded == ["next.png"]
    assert len(prompts) == expected_prompts
    service.shutdown()


def test_switch_runs_auto_save_before_auto_export_and_aborts_on_save_failure(
    monkeypatch,
):
    events = []

    class _OrderedController(_Controller):
        def __init__(self, *, save_ok: bool):
            super().__init__(auto_save=True, auto_export=True, suppress_warning=False)
            self._save_ok = save_ok

        def commit_pending_edits(self):
            events.append("commit")
            super().commit_pending_edits()

        def save_editor_state(self):
            events.append("save")
            super().save_editor_state()
            return self._save_ok

        def export_image(self, automatic=False):
            events.append(("export", bool(automatic)))
            return super().export_image(automatic=automatic)

    ok_controller = _OrderedController(save_ok=True)
    ok_service = EditorControllerDocumentService(ok_controller)
    monkeypatch.setattr(ok_service, "do_load_image", lambda p: events.append(("load", p)))
    ok_service.load_image_and_regions("next.png")
    ok_service.shutdown()
    assert events == ["commit", "save", ("export", True), ("load", "next.png")]

    events.clear()
    fail_controller = _OrderedController(save_ok=False)
    fail_service = EditorControllerDocumentService(fail_controller)
    monkeypatch.setattr(
        fail_service, "do_load_image", lambda p: events.append(("load", p))
    )
    fail_service.load_image_and_regions("next.png")
    fail_service.shutdown()
    assert events == ["commit", "save"]


def test_switch_retries_pending_auto_export_after_save_succeeded_and_export_failed(
    monkeypatch,
):
    events = []

    class _RetryController:
        def __init__(self):
            self.unsaved = True
            self.allow_export = False
            self.auto_export = True
            self.export_service = SimpleNamespace(
                has_unsaved_changes=lambda: self.unsaved
            )
            self.config_service = SimpleNamespace(
                get_config=lambda: SimpleNamespace(
                    app=SimpleNamespace(
                        editor_auto_save_on_switch=True,
                        editor_auto_export_on_switch=self.auto_export,
                        editor_suppress_unsaved_warning=False,
                    )
                )
            )
            self.logger = SimpleNamespace(warning=lambda *args, **kwargs: None)

        def commit_pending_edits(self):
            events.append("commit")

        def save_editor_state(self):
            events.append("save")
            self.unsaved = False
            return True

        def export_image(self, automatic=False):
            events.append(("export", bool(automatic), self.allow_export))
            return object() if self.allow_export else None

    controller = _RetryController()
    service = EditorControllerDocumentService(controller)
    loaded = []
    monkeypatch.setattr(service, "do_load_image", loaded.append)

    # 1. 保存成功（标记为已保存），但导出目录暂不可访问导致自动导出提交失败 -> 中止切图并保留待导出状态
    service.load_image_and_regions("next.png")
    assert controller.unsaved is False
    assert loaded == []
    assert events == ["commit", "save", ("export", True, False)]

    # 2. 恢复导出目录后再次切图 -> 不重复保存，重试自动导出并在成功后完成切图
    controller.allow_export = True
    service.load_image_and_regions("next.png")
    assert loaded == ["next.png"]
    assert events == [
        "commit",
        "save",
        ("export", True, False),
        "commit",
        ("export", True, True),
    ]

    # 3. 成功后待导出状态已清空，后续无修改切图不会重复触发导出
    service.load_image_and_regions("third.png")
    assert loaded == ["next.png", "third.png"]
    assert events == [
        "commit",
        "save",
        ("export", True, False),
        "commit",
        ("export", True, True),
        "commit",
    ]
    service.shutdown()


def test_pending_auto_export_clears_when_manual_export_or_toggle_off(monkeypatch):
    class _ToggleController:
        def __init__(self):
            self.unsaved = True
            self.auto_export = True
            self.export_calls = 0
            self.export_service = SimpleNamespace(
                has_unsaved_changes=lambda: self.unsaved
            )
            self.config_service = SimpleNamespace(
                get_config=lambda: SimpleNamespace(
                    app=SimpleNamespace(
                        editor_auto_save_on_switch=True,
                        editor_auto_export_on_switch=self.auto_export,
                        editor_suppress_unsaved_warning=False,
                    )
                )
            )
            self.logger = SimpleNamespace(warning=lambda *args, **kwargs: None)

        def commit_pending_edits(self):
            pass

        def save_editor_state(self):
            self.unsaved = False
            return True

        def export_image(self, automatic=False):
            self.export_calls += 1
            return None

    controller = _ToggleController()
    service = EditorControllerDocumentService(controller)
    loaded = []
    prompts = []
    monkeypatch.setattr(service, "do_load_image", loaded.append)
    monkeypatch.setattr(
        service, "_ask_unsaved_action", lambda: prompts.append(True) or "discard"
    )

    service.load_image_and_regions("next.png")
    assert loaded == []
    assert controller.export_calls == 1

    # 手动导出成功后显式清除待导出状态，再次切图不再重复导出也不弹未保存提示
    service.clear_pending_auto_export()
    service.load_image_and_regions("next.png")
    assert loaded == ["next.png"]
    assert controller.export_calls == 1
    assert prompts == []

    # 再次制造失败的待导出状态后关闭自动导出开关 -> 直接切图且不弹未保存提示
    controller.unsaved = True
    service.load_image_and_regions("third.png")
    assert loaded == ["next.png"]
    assert controller.export_calls == 2

    controller.auto_export = False
    service.load_image_and_regions("third.png")
    assert loaded == ["next.png", "third.png"]
    assert controller.export_calls == 2
    assert prompts == []
    service.shutdown()


def test_confirm_close_unsaved_changes_auto_saves_prompts_and_guards_cancel(monkeypatch):
    class _CloseController:
        def __init__(self, *, auto_save=True, suppress=False, save_ok=True, source_path="page1.png"):
            self.unsaved = True
            self.auto_save = auto_save
            self.suppress = suppress
            self.save_ok = save_ok
            self.committed = 0
            self.save_calls = 0
            self.model = SimpleNamespace(get_source_image_path=lambda: source_path)
            self.export_service = SimpleNamespace(has_unsaved_changes=lambda: self.unsaved)
            self.config_service = SimpleNamespace(
                get_config=lambda: SimpleNamespace(
                    app=SimpleNamespace(
                        editor_auto_save_on_switch=self.auto_save,
                        editor_auto_export_on_switch=False,
                        editor_suppress_unsaved_warning=self.suppress,
                    )
                )
            )
            self.logger = SimpleNamespace(warning=lambda *args, **kwargs: None)

        def commit_pending_edits(self):
            self.committed += 1

        def save_editor_state(self):
            self.save_calls += 1
            if self.save_ok:
                self.unsaved = False
            return self.save_ok

    # 1. Auto-save enabled -> saves automatically and allows close without prompting
    c1 = _CloseController(auto_save=True)
    s1 = EditorControllerDocumentService(c1)
    prompts1 = []
    monkeypatch.setattr(s1, "_ask_unsaved_action", lambda **kw: prompts1.append(kw) or "cancel")
    assert s1.confirm_close_unsaved_changes() is True
    assert c1.committed == 1
    assert c1.save_calls == 1
    assert prompts1 == []
    s1.shutdown()

    # 2. Auto-save enabled but save fails -> blocks close to prevent data loss
    c2 = _CloseController(auto_save=True, save_ok=False)
    s2 = EditorControllerDocumentService(c2)
    assert s2.confirm_close_unsaved_changes() is False
    assert c2.save_calls == 1
    s2.shutdown()

    # 3. Auto-save disabled -> prompts; cancel blocks, save saves, discard allows without saving
    c3 = _CloseController(auto_save=False)
    s3 = EditorControllerDocumentService(c3)
    seen_messages = []
    monkeypatch.setattr(
        s3,
        "_ask_unsaved_action",
        lambda message=None, dialog_parent=None: seen_messages.append(message) or "cancel",
    )
    assert s3.confirm_close_unsaved_changes() is False
    assert c3.save_calls == 0
    assert seen_messages and "退出" in seen_messages[0]

    monkeypatch.setattr(
        s3, "_ask_unsaved_action", lambda message=None, dialog_parent=None: "save"
    )
    assert s3.confirm_close_unsaved_changes() is True
    assert c3.save_calls == 1

    c3.unsaved = True
    monkeypatch.setattr(
        s3, "_ask_unsaved_action", lambda message=None, dialog_parent=None: "discard"
    )
    assert s3.confirm_close_unsaved_changes() is True
    assert c3.save_calls == 1
    s3.shutdown()

    # 4. Suppress warning enabled with auto-save off -> closes without prompt
    c4 = _CloseController(auto_save=False, suppress=True)
    s4 = EditorControllerDocumentService(c4)
    prompts4 = []
    monkeypatch.setattr(s4, "_ask_unsaved_action", lambda **kw: prompts4.append(kw) or "cancel")
    assert s4.confirm_close_unsaved_changes() is True
    assert prompts4 == []
    s4.shutdown()

    # 5. No active source image -> allows close cleanly even if dirty flag is set
    c5 = _CloseController(auto_save=True, source_path="")
    s5 = EditorControllerDocumentService(c5)
    assert s5.confirm_close_unsaved_changes() is True
    assert c5.save_calls == 0
    s5.shutdown()


def test_main_window_close_event_ignores_when_editor_unsaved_check_blocks():
    from ui.main_window import MainWindow

    ignored = []
    stopped = []

    class _FakeEvent:
        def ignore(self):
            ignored.append(True)

        def accept(self):
            ignored.append(False)

    fake_window = SimpleNamespace(
        editor_controller=SimpleNamespace(
            document_service=SimpleNamespace(
                confirm_close_unsaved_changes=lambda dialog_parent=None: False
            ),
            export_service=SimpleNamespace(unfinished_count=lambda: 0),
        ),
        main_view=SimpleNamespace(
            update_checker=SimpleNamespace(stop=lambda: stopped.append(True))
        ),
    )
    MainWindow.closeEvent(fake_window, _FakeEvent())
    assert ignored == [True]
    assert stopped == []
