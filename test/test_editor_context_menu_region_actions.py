"""右键菜单里“抹字 / 整框涂抹蒙版”两项的接线测试。"""

import _bootstrap  # noqa: F401, I001

from types import SimpleNamespace

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

from editor.document_state import DocumentSnapshot
from editor.editor_model import EditorModel
from ui.editor import graphics_view_input

_VIEWS = []


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)


class _Action:
    def __init__(self, text, parent=None):
        self.text = text
        self.triggered = _Signal()


class _Menu:
    instances = []

    def __init__(self, parent=None):
        self.entries = []
        _Menu.instances.append(self)

    def addAction(self, action):
        self.entries.append(action)

    def addSeparator(self):
        self.entries.append(None)

    def exec(self, *args, **kwargs):
        return None


class _FakeController:
    def __init__(self):
        self.calls = []

    def erase_text_in_regions(self, indices):
        self.calls.append(("erase", list(indices)))

    def mask_whole_regions(self, indices):
        self.calls.append(("mask_box", list(indices)))

    def ocr_regions(self, indices):
        self.calls.append(("ocr", list(indices)))

    def translate_regions(self, indices):
        self.calls.append(("translate", list(indices)))

    def copy_regions(self, indices):
        self.calls.append(("copy", list(indices)))

    def delete_regions(self, indices):
        self.calls.append(("delete", list(indices)))

    def paste_region_style(self, index):
        self.calls.append(("paste_style", index))


def _region():
    points = [[20.0, 30.0], [80.0, 30.0], [80.0, 90.0], [20.0, 90.0]]
    return {
        "text": "原文",
        "translation": "译文",
        "center": [50.0, 60.0],
        "lines": [points],
        "polygons": [points],
    }


def _make_view(monkeypatch):
    from ui.editor.graphics_view import GraphicsView

    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png",
            image=np.full((200, 200, 3), 255, dtype=np.uint8),
            regions=[_region()],
        )
    )
    controller = _FakeController()
    view = GraphicsView(model=model, controller=controller)
    model.set_selection([0])

    monkeypatch.setattr(graphics_view_input, "RoundMenu", _Menu)
    monkeypatch.setattr(graphics_view_input, "Action", _Action)
    _Menu.instances = []
    _VIEWS.append(view)
    return view, controller


def _open_menu(view):
    event = SimpleNamespace(globalPos=lambda: view.mapToGlobal(view.rect().center()))
    view.contextMenuEvent(event)
    return _Menu.instances[-1]


@pytest.fixture(autouse=True)
def _dispose_views():
    """GraphicsView 是 QGraphicsView 顶层窗口，用完必须关掉并释放。

    否则残留窗口会继续接收事件、影响后续用例（例如画布笔刷尺寸切换）。
    """
    yield
    for view in _VIEWS:
        try:
            view.close()
            view.deleteLater()
        except RuntimeError:
            pass
    _VIEWS.clear()


def test_menu_contains_erase_and_whole_box_actions(app, monkeypatch):
    view, _ = _make_view(monkeypatch)

    menu = _open_menu(view)

    # 菜单用 getattr(editor_view, "_t", lambda key, **kw: key)：测试里的视图没有
    # editor_view，标签恒为翻译 key，因此断言与系统界面语言无关。
    texts = [action.text for action in menu.entries if action is not None]
    assert any("Erase Text in Region" in text for text in texts)
    assert any("Mask Whole Region Box" in text for text in texts)


def test_menu_actions_call_controller_with_selection(app, monkeypatch):
    view, controller = _make_view(monkeypatch)

    menu = _open_menu(view)
    actions = {
        action.text: action for action in menu.entries if action is not None
    }
    erase = next(a for t, a in actions.items() if "Erase Text in Region" in t)
    mask_box = next(a for t, a in actions.items() if "Mask Whole Region Box" in t)

    for slot in erase.triggered.slots:
        slot()
    for slot in mask_box.triggered.slots:
        slot()

    assert ("erase", [0]) in controller.calls
    assert ("mask_box", [0]) in controller.calls


def test_menu_has_no_mask_actions_without_selection(app, monkeypatch):
    view, _ = _make_view(monkeypatch)
    view.model.set_selection([])

    menu = _open_menu(view)

    texts = [action.text for action in menu.entries if action is not None]
    assert not any("Erase Text in Region" in text for text in texts)
