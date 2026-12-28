import _bootstrap  # noqa: F401

import json
from pathlib import Path

from PIL import Image
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtWidgets import QApplication, QStyle, QStyleOptionGraphicsItem

from desktop_qt_ui.editor.document_state import DocumentSnapshot
from desktop_qt_ui.editor.editor_model import EditorModel
from desktop_qt_ui.ui.editor.graphics_view import GraphicsView
from desktop_qt_ui.ui.widgets.editor_toolbar import EditorToolbar


_QT_APP: QApplication | None = None


def _ensure_qapp() -> QApplication:
    global _QT_APP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QT_APP = app
    return app


def _make_region(left: float, top: float, right: float, bottom: float) -> dict:
    cx = (left + right) / 2.0
    cy = (top + bottom) / 2.0
    poly = [[left, top], [right, top], [right, bottom], [left, bottom]]
    return {
        "lines": [poly],
        "polygons": [poly],
        "center": [cx, cy],
        "angle": 0.0,
        "text": "hello",
        "texts": ["hello"],
        "translation": "你好",
        "translation_raw": "你好",
        "white_frame_rect_local": [left - cx, top - cy, right - cx, bottom - cy],
        "has_custom_white_frame": True,
    }


class _DummyMenu:
    def __init__(self):
        self.items: list[tuple[str, object]] = []

    def addAction(self, action):
        self.items.append((action.text(), action))

    def addSeparator(self):
        self.items.append(("---", None))


class _DummyToastManager:
    def __init__(self):
        self.messages: list[tuple[str, int]] = []

    def show_info(self, text: str, duration: int = 2000):
        self.messages.append((text, duration))


class _DummyController:
    def __init__(self):
        self.toast = _DummyToastManager()

    def get_toast_manager(self):
        return self.toast


def _load_two_regions(model: EditorModel, view: GraphicsView) -> None:
    regions = [
        _make_region(60, 60, 220, 140),
        _make_region(280, 200, 460, 300),
    ]
    img = Image.new("RGB", (600, 600), (255, 255, 255))
    snapshot = DocumentSnapshot(
        source_path="fake_perspective.png",
        image=img,
        regions=regions,
        detect_only=False,
    )
    model.apply_document_snapshot(snapshot)
    QApplication.processEvents()
    if not view._region_items:
        view.on_regions_changed(regions)
        QApplication.processEvents()
    view.resize(800, 800)


def test_toolbar_menu_omits_per_box_perspective_actions():
    _ensure_qapp()
    toolbar = EditorToolbar()
    try:
        assert not hasattr(toolbar, "perspective_convert_action")
        assert not hasattr(toolbar, "perspective_reset_action")
    finally:
        toolbar.close()
        toolbar.deleteLater()
        QApplication.processEvents()


def test_context_menu_shows_perspective_actions_dynamically_and_toasts():
    _ensure_qapp()
    model = EditorModel()
    controller = _DummyController()
    view = GraphicsView(model, controller=controller)
    try:
        _load_two_regions(model, view)
        assert len(view._region_items) == 2

        # 无选区：不应出现透视相关菜单项
        menu_empty = _DummyMenu()
        view._populate_context_menu(menu_empty, [])
        labels_empty = [label for label, _ in menu_empty.items]
        assert not any("Perspective" in lbl for lbl in labels_empty)
        assert not any("Rectangle" in lbl for lbl in labels_empty)

        # 选中普通矩形框：只出现「转换为透视」，不出现「重置为矩形」
        view._region_items[0].setSelected(True)
        menu_rect = _DummyMenu()
        view._populate_context_menu(menu_rect, [0])
        labels_rect = [label for label, _ in menu_rect.items]
        assert any("Convert Text Box to Perspective" in lbl for lbl in labels_rect)
        assert not any("Reset Text Box to Rectangle" in lbl for lbl in labels_rect)

        # 触发转换：变为透视框且弹出引导 Toast；重复转换不再重复弹 Toast
        view._convert_selected_to_perspective()
        assert view._region_items[0].is_perspective() is True
        assert len(controller.toast.messages) == 1
        view._convert_selected_to_perspective()
        assert len(controller.toast.messages) == 1

        # 已是透视框：右键只出现「重置为矩形」，不出现「转换为透视」
        menu_persp = _DummyMenu()
        view._populate_context_menu(menu_persp, [0])
        labels_persp = [label for label, _ in menu_persp.items]
        assert not any("Convert Text Box to Perspective" in lbl for lbl in labels_persp)
        assert any("Reset Text Box to Rectangle" in lbl for lbl in labels_persp)

        # 混合多选（1 透视 + 1 矩形）：两项同时出现
        view._region_items[1].setSelected(True)
        menu_mixed = _DummyMenu()
        view._populate_context_menu(menu_mixed, [0, 1])
        labels_mixed = [label for label, _ in menu_mixed.items]
        assert any("Convert Text Box to Perspective" in lbl for lbl in labels_mixed)
        assert any("Reset Text Box to Rectangle" in lbl for lbl in labels_mixed)

        # 重置后恢复矩形
        view._reset_selected_to_rect()
        assert view._region_items[0].is_perspective() is False
        assert view._region_items[1].is_perspective() is False
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def test_perspective_diamond_handles_paint_without_error():
    _ensure_qapp()
    model = EditorModel()
    view = GraphicsView(model)
    try:
        _load_two_regions(model, view)
        item = view._region_items[0]
        item.setSelected(True)
        item.enable_perspective()
        assert item.is_perspective() is True

        canvas = QImage(320, 240, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(0xFFFFFFFF)
        painter = QPainter(canvas)
        try:
            painter.translate(160, 120)
            option = QStyleOptionGraphicsItem()
            option.state = QStyle.StateFlag.State_Selected
            item.paint(painter, option, None)
        finally:
            painter.end()

        # 检查画布上出现了暖橙色菱形手柄像素 (R > 200, G in 90..180, B < 60)
        amber_pixels = 0
        for y in range(canvas.height()):
            for x in range(canvas.width()):
                c = canvas.pixelColor(x, y)
                if c.red() > 200 and 90 <= c.green() <= 180 and c.blue() < 60:
                    amber_pixels += 1
        assert amber_pixels > 20
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def test_perspective_ux_locale_keys_present_in_all_locales():
    locales_dir = Path(__file__).resolve().parents[1] / "desktop_qt_ui" / "locales"
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 7
    required = (
        "Convert Text Box to Perspective",
        "Reset Text Box to Rectangle",
        "Perspective warp active: drag the 4 diamond corners freely; right-click to reset to rectangle",
    )
    for path in locale_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in required:
            assert key in data and isinstance(data[key], str) and data[key].strip(), (
                f"Missing {key!r} in {path.name}"
            )
