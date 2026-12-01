"""文件列表 Ctrl+V 粘贴文件/文件夹的测试。"""

import _bootstrap  # noqa: F401, I001

from pathlib import Path

import pytest
from PyQt6.QtCore import QMimeData, QUrl
from PyQt6.QtWidgets import QApplication

from ui.editor.shortcut_manager import EditorShortcutManager
from ui.widgets.file_list_view import FileListView


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _set_clipboard_paths(paths):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    QApplication.clipboard().setMimeData(mime)


def _set_clipboard_text(text):
    mime = QMimeData()
    mime.setText(text)
    QApplication.clipboard().setMimeData(mime)


def _view():
    view = FileListView()
    received = []
    view.files_dropped.connect(received.append)
    return view, received


def test_paste_local_folder_emits_dropped(app, tmp_path):
    folder = tmp_path / "chapters"
    folder.mkdir()
    _set_clipboard_paths([folder])
    view, received = _view()

    assert view.paste_paths_from_clipboard() is True
    assert [Path(path) for path in received[0]] == [folder]


def test_paste_multiple_paths_keeps_order_and_dedupes(app, tmp_path):
    first = tmp_path / "a.png"
    second = tmp_path / "b.png"
    first.write_bytes(b"x")
    second.write_bytes(b"x")
    _set_clipboard_paths([first, second, first])
    view, received = _view()

    assert view.paste_paths_from_clipboard() is True
    assert [Path(path) for path in received[0]] == [first, second]


def test_missing_paths_are_ignored(app, tmp_path):
    _set_clipboard_paths([tmp_path / "not-here.png"])
    view, received = _view()

    assert view.paste_paths_from_clipboard() is False
    assert received == []


def test_text_clipboard_is_not_a_file_paste(app):
    _set_clipboard_text("just some text")
    view, received = _view()

    assert view.paste_paths_from_clipboard() is False
    assert received == []


def test_key_press_ctrl_v_pastes_files(app, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent

    folder = tmp_path / "volume"
    folder.mkdir()
    _set_clipboard_paths([folder])
    view, received = _view()

    event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_V,
        Qt.KeyboardModifier.ControlModifier,
    )
    view.keyPressEvent(event)

    assert [Path(path) for path in received[0]] == [folder]
    assert event.isAccepted()


class _PlainChild:
    """文件列表里的子控件（viewport 等）没有粘贴方法，需要向父链查找。"""

    def __init__(self, parent):
        self._parent = parent

    def parentWidget(self):
        return self._parent


class _Widget:
    def __init__(self, parent=None, handler=None):
        self._parent = parent
        self._handler = handler
        self.calls = 0

    def parentWidget(self):
        return self._parent

    def paste_paths_from_clipboard(self):
        self.calls += 1
        return self._handler


def test_file_paste_handler_walks_up_from_focused_child():
    holder = _Widget(handler=True)
    child = _PlainChild(holder)

    assert EditorShortcutManager._paste_file_paths(child) is True
    assert holder.calls == 1


def test_file_paste_handler_returns_false_outside_file_list():
    assert EditorShortcutManager._paste_file_paths(_Widget(handler=False)) is False
    assert EditorShortcutManager._paste_file_paths(None) is False


def test_clipboard_none_returns_empty(monkeypatch):
    monkeypatch.setattr(QApplication, "clipboard", staticmethod(lambda: None))
    assert FileListView.clipboard_local_paths() == []


def test_file_workspace_card_view_ctrl_v_pastes_files(app, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent

    from ui.widgets.file_workspace import FileWorkspace

    folder = tmp_path / "cards"
    folder.mkdir()
    _set_clipboard_paths([folder])

    workspace = FileWorkspace()
    received = []
    workspace.files_dropped.connect(received.append)

    event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_V,
        Qt.KeyboardModifier.ControlModifier,
    )
    workspace.view.keyPressEvent(event)

    assert [Path(path) for path in received[0]] == [folder]
    assert event.isAccepted()


def test_translation_page_ctrl_v_bubbles_from_button_but_not_line_edit(app, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLineEdit, QPushButton, QVBoxLayout

    from ui.main_page.pages.translation_page import _TranslationPage
    from ui.widgets.file_workspace import FileWorkspace

    folder = tmp_path / "bubble_volume"
    folder.mkdir()
    _set_clipboard_paths([folder])

    page = _TranslationPage()
    layout = QVBoxLayout(page)
    button = QPushButton("Clear List", page)
    line_edit = QLineEdit(page)
    workspace = FileWorkspace(parent=page)
    received = []
    workspace.files_dropped.connect(received.append)
    page.set_paste_handler(workspace.paste_paths_from_clipboard)
    layout.addWidget(button)
    layout.addWidget(line_edit)
    layout.addWidget(workspace)
    page.show()

    line_edit.setFocus()
    app.processEvents()
    QTest.keyClick(line_edit, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert received == []

    button.setFocus()
    app.processEvents()
    QTest.keyClick(button, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert len(received) == 1
    assert [Path(path) for path in received[0]] == [folder]

    page.close()
