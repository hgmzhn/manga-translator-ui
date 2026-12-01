from __future__ import annotations

import _bootstrap  # noqa: F401

import os
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from ui.editor import shortcut_manager as shortcut_module
from ui.editor.shortcut_manager import EditorShortcutManager

_APP = QApplication.instance() or QApplication([])

_WINDOWS: list[QWidget] = []


@pytest.fixture(autouse=True)
def _cleanup_windows():
    """窗口必须显式关闭。

    ApplicationShortcut 挂在顶层窗口上，窗口不关就会继续响应后续用例的按键，
    而且窗口与管理器互相引用，不能指望函数返回后被回收。
    """
    yield
    for window in _WINDOWS:
        try:
            window.close()
            window.deleteLater()
        except RuntimeError:
            pass
    _WINDOWS.clear()


def _make_manager(
    calls: list[str],
    *,
    save_result: bool = True,
    export_result=object(),
    visible: bool = True,
):
    class _FakeFileList:
        def select_prev_image(self) -> None:
            calls.append("prev")

        def select_next_image(self) -> None:
            calls.append("next")

    class _FakeView(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.controller = None
            self.property_panel = SimpleNamespace(
                activate_image_edit_tool=lambda _index: None,
                activate_image_edit_tab=lambda _index: None,
            )
            self._viewport = QWidget(self)
            self.graphics_view = SimpleNamespace(viewport=lambda: self._viewport)
            self.file_list = _FakeFileList()

        def save_editor_state(self) -> bool:
            calls.append("save")
            return save_result

        def export_image(self):
            calls.append("export")
            return export_result

    window = _FakeView()
    _WINDOWS.append(window)
    manager = EditorShortcutManager(window)
    # 用真实可见状态驱动门控，而不是让 isVisible() 恒真
    if visible:
        window.resize(320, 200)
        window.show()
        window.setFocus()
        QApplication.processEvents()
    return manager


def test_f2_is_registered_and_runs_save_export_next():
    calls: list[str] = []
    manager = _make_manager(calls)

    shortcut = manager.get_shortcut("save_export_next")
    assert shortcut is not None
    assert shortcut.key().toString() == "F2"
    assert shortcut.context() == Qt.ShortcutContext.ApplicationShortcut

    manager._handle_save_export_next(None)
    assert calls == ["save", "export", "next"]


def test_f2_key_event_invokes_the_shortcut():
    calls: list[str] = []
    manager = _make_manager(calls)
    view = manager.parent_widget

    QTest.keyClick(view, Qt.Key.Key_F2)
    QApplication.processEvents()

    assert calls == ["save", "export", "next"]


def test_f2_aborts_when_save_fails():
    calls: list[str] = []
    manager = _make_manager(calls, save_result=False)

    manager._handle_save_export_next(None)
    assert calls == ["save"]


def test_f2_aborts_when_export_is_rejected():
    calls: list[str] = []
    manager = _make_manager(calls, export_result=None)

    manager._handle_save_export_next(None)
    assert calls == ["save", "export"]


def test_f2_does_nothing_when_editor_view_is_hidden():
    calls: list[str] = []
    manager = _make_manager(calls, visible=False)

    manager._handle_save_export_next(None)

    assert calls == []


def test_f2_does_nothing_while_a_modal_dialog_is_open(monkeypatch):
    calls: list[str] = []
    manager = _make_manager(calls)
    monkeypatch.setattr(
        shortcut_module.QApplication, "activeModalWidget", staticmethod(lambda: object())
    )

    manager._handle_save_export_next(None)

    assert calls == []


def test_f2_still_works_from_a_floating_tool_window():
    """ApplicationShortcut：焦点在浮动富文本窗口时 F2 仍然生效。"""
    calls: list[str] = []
    manager = _make_manager(calls)

    floating = QWidget(None, Qt.WindowType.Tool)
    _WINDOWS.append(floating)
    floating.resize(160, 120)
    floating.show()
    floating.setFocus()
    QApplication.processEvents()

    QTest.keyClick(floating, Qt.Key.Key_F2)
    QApplication.processEvents()

    assert calls == ["save", "export", "next"]


def test_output_dir_problem_detects_blocked_directory(tmp_path):
    from editor.controller_export_service import _output_dir_problem

    assert _output_dir_problem(str(tmp_path / "out.png")) is None
    assert not any(name.startswith(".mtui-export-probe-") for name in os.listdir(tmp_path))

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    assert _output_dir_problem(str(blocker / "out.png")) is not None
