from __future__ import annotations

import _bootstrap  # noqa: F401

from types import SimpleNamespace

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from ui.editor.shortcut_manager import EditorShortcutManager

_APP = QApplication.instance() or QApplication([])


def _make_manager(calls: list[str], *, save_result: bool = True, export_result=object()):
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

        def isVisible(self) -> bool:  # noqa: N802 - Qt API naming
            return True

        def save_editor_state(self) -> bool:
            calls.append("save")
            return save_result

        def export_image(self):
            calls.append("export")
            return export_result

    return EditorShortcutManager(_FakeView())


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
    view.resize(300, 200)
    view.show()
    view.setFocus()
    QApplication.processEvents()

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
