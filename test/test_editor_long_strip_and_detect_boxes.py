import _bootstrap  # noqa: F401

import json
import math
from pathlib import Path

from PIL import Image
from PyQt6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt
from PyQt6.QtGui import QFocusEvent, QImage, QKeyEvent, QMouseEvent, QPainter
from PyQt6.QtWidgets import QApplication, QGraphicsView, QStyle, QStyleOptionGraphicsItem

from desktop_qt_ui.core.config_models import AppSettings
from desktop_qt_ui.editor.document_state import DocumentSnapshot
from desktop_qt_ui.editor.editor_model import EditorModel
from desktop_qt_ui.ui.editor.graphics_items import RegionTextItem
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
        "text": "",
        "texts": [""],
        "translation": "",
        "translation_raw": "",
        "white_frame_rect_local": [left - cx, top - cy, right - cx, bottom - cy],
        "has_custom_white_frame": True,
    }


def _load_image_into_view(
    model: EditorModel,
    view: GraphicsView,
    *,
    width: int,
    height: int,
    detect_only: bool = False,
    regions: list[dict] | None = None,
) -> None:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    snapshot = DocumentSnapshot(
        source_path=f"fake_{width}x{height}.png",
        image=img,
        regions=regions or [],
        detect_only=detect_only,
    )
    model.apply_document_snapshot(snapshot)
    QApplication.processEvents()


def test_long_strip_mode_fits_width_at_top_and_caps_scene_margin():
    _ensure_qapp()
    model = EditorModel()
    view = GraphicsView(model)
    view.resize(1000, 700)
    view.show()
    QApplication.processEvents()

    try:
        # 1) Normal mode shrinks a tall 800x12000 strip to fit the full height.
        _load_image_into_view(model, view, width=800, height=12000, detect_only=True)
        normal_scale = abs(float(view.transform().m11()))
        assert normal_scale < 0.10

        # Scene vertical margin is capped (400px instead of 25% * 12000 = 3000px).
        scene_rect = view.scene.sceneRect()
        img_rect = view._image_item.sceneBoundingRect()
        assert scene_rect.height() - img_rect.height() <= 900.0

        # 2) Enabling long-strip mode with apply_fit immediately fits width and positions at top.
        view.set_long_strip_mode(True, apply_fit=True)
        QApplication.processEvents()
        strip_scale = abs(float(view.transform().m11()))
        assert 0.85 <= strip_scale <= 1.25

        top_left_scene = view.mapToScene(QPoint(0, 0))
        assert -60.0 <= top_left_scene.y() <= 60.0

        # 3) Switching to another tall strip keeps fit-width-top automatically.
        _load_image_into_view(model, view, width=600, height=10000, detect_only=True)
        next_scale = abs(float(view.transform().m11()))
        assert 1.1 <= next_scale <= 2.0
        next_top = view.mapToScene(QPoint(0, 0))
        assert -60.0 <= next_top.y() <= 60.0
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def test_space_left_drag_pans_even_during_brush_tool_and_cleans_up():
    _ensure_qapp()
    model = EditorModel()
    view = GraphicsView(model)
    view.resize(800, 600)
    view.show()
    QApplication.processEvents()

    try:
        _load_image_into_view(model, view, width=800, height=4000, detect_only=False)
        model.set_active_tool("pen")
        QApplication.processEvents()
        assert view._active_tool == "pen"

        # Hold Space -> enters open-hand pan ready state without drawing.
        space_press = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier
        )
        view.keyPressEvent(space_press)
        assert space_press.isAccepted()
        assert view._space_pan_key_down is True
        assert view.viewport().cursor().shape() == Qt.CursorShape.OpenHandCursor

        # Left-press while Space is held -> enters ScrollHandDrag, NOT brush stroke.
        pos = QPointF(200.0, 200.0)
        left_press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            pos,
            pos,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        view.mousePressEvent(left_press)
        assert view._hand_scroll_active is True
        assert view._hand_scroll_button == Qt.MouseButton.LeftButton
        assert view._is_drawing is False
        assert view.dragMode() == QGraphicsView.DragMode.ScrollHandDrag

        # Releasing Left while still holding Space returns to NoDrag + OpenHandCursor.
        left_release = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            pos,
            pos,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        view.mouseReleaseEvent(left_release)
        assert view._hand_scroll_active is False
        assert view.dragMode() == QGraphicsView.DragMode.NoDrag
        assert view._space_pan_key_down is True
        assert view.viewport().cursor().shape() == Qt.CursorShape.OpenHandCursor

        # Start another Space+Left drag, then release Space before Left -> still ends cleanly.
        view.mousePressEvent(left_press)
        assert view._hand_scroll_active is True
        space_release = QKeyEvent(
            QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier
        )
        view.keyReleaseEvent(space_release)
        assert view._space_pan_key_down is False
        assert view._hand_scroll_active is False
        assert view.dragMode() == QGraphicsView.DragMode.NoDrag

        # Focus loss also clears a held Space state.
        view.keyPressEvent(space_press)
        assert view._space_pan_key_down is True
        view.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        assert view._space_pan_key_down is False
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def _render_item_to_image(item: RegionTextItem, size: int = 120) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.white)
    painter = QPainter(img)
    painter.translate(size / 2.0, size / 2.0)
    option = QStyleOptionGraphicsItem()
    option.state = QStyle.StateFlag.State_None
    item.paint(painter, option)
    painter.end()
    return img


def _count_non_white_pixels(img: QImage) -> int:
    count = 0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if c.red() < 250 or c.green() < 250 or c.blue() < 250:
                count += 1
    return count


def test_detect_only_high_visibility_boxes_and_tiny_box_locator():
    _ensure_qapp()
    model = EditorModel()
    view = GraphicsView(model)
    view.resize(800, 600)

    try:
        tiny_region = _make_region(100, 100, 110, 110)  # 10x10 px
        normal_region = _make_region(200, 200, 320, 320)  # 120x120 px

        # 1) Detect-only page enables high-visibility mode automatically.
        _load_image_into_view(
            model,
            view,
            width=500,
            height=500,
            detect_only=True,
            regions=[tiny_region, normal_region],
        )
        view.resetTransform()  # lod == 1.0
        QApplication.processEvents()

        tiny_item = RegionTextItem(tiny_region, 0, geometry_callback=None)
        normal_item = RegionTextItem(normal_region, 1, geometry_callback=None)
        view.scene.addItem(tiny_item)
        view.scene.addItem(normal_item)

        assert tiny_item._is_high_visibility_box_mode() is True
        tiny_poly = tiny_item._white_box_polygon()
        locator = tiny_item._tiny_box_locator_rect(tiny_poly, lod=1.0)
        assert locator is not None
        assert locator.width() >= RegionTextItem.TINY_BOX_MIN_SCREEN_PX
        assert locator.height() >= RegionTextItem.TINY_BOX_MIN_SCREEN_PX
        # boundingRect must fully enclose the expanded tiny-box locator.
        assert tiny_item.boundingRect().contains(locator)

        # Large box at lod=1.0 does NOT trigger the tiny-box locator.
        normal_poly = normal_item._white_box_polygon()
        assert normal_item._tiny_box_locator_rect(normal_poly, lod=1.0) is None

        # High-visibility tiny box paints significantly more non-white pixels (tint + locator)
        # than the subtle unselected box on a translated page.
        detect_img = _render_item_to_image(tiny_item)
        detect_pixels = _count_non_white_pixels(detect_img)

        tiny_item.set_high_visibility_override(False)
        normal_img = _render_item_to_image(tiny_item)
        normal_pixels = _count_non_white_pixels(normal_img)
        assert detect_pixels > normal_pixels * 2

        # 2) Translated page in 'full' mode keeps subtle styling, while 'box_only' enables high-vis.
        tiny_item.set_high_visibility_override(None)
        _load_image_into_view(
            model,
            view,
            width=500,
            height=500,
            detect_only=False,
            regions=[tiny_region],
        )
        translated_item = RegionTextItem(tiny_region, 0, geometry_callback=None)
        view.scene.addItem(translated_item)
        model.set_region_display_mode("full")
        assert translated_item._is_high_visibility_box_mode() is False
        model.set_region_display_mode("box_only")
        assert translated_item._is_high_visibility_box_mode() is True
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def test_long_strip_toolbar_config_and_locales():
    _ensure_qapp()
    assert AppSettings().app.editor_long_strip_mode is False

    toolbar = EditorToolbar(long_strip_mode=False)
    try:
        emitted: list[bool] = []
        toolbar.long_strip_mode_changed.connect(emitted.append)
        assert toolbar.is_long_strip_mode() is False
        assert toolbar.long_strip_mode_action.isChecked() is False
        assert toolbar.long_strip_mode_button.isChecked() is False

        toolbar.long_strip_mode_button.click()
        assert toolbar.is_long_strip_mode() is True
        assert toolbar.long_strip_mode_action.isChecked() is True
        assert toolbar.long_strip_mode_button.isChecked() is True
        assert emitted == [True]

        toolbar.set_long_strip_mode(False, emit=True)
        assert toolbar.is_long_strip_mode() is False
        assert toolbar.long_strip_mode_action.isChecked() is False
        assert toolbar.long_strip_mode_button.isChecked() is False
        assert emitted == [True, False]
    finally:
        toolbar.close()
        toolbar.deleteLater()
        QApplication.processEvents()

    locales_dir = Path(__file__).resolve().parents[1] / "desktop_qt_ui" / "locales"
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 7
    hint_key = (
        "Long-strip image detected. Click the Long-Strip Mode button on the toolbar for fit-width scrolling."
    )
    for locale_path in locale_files:
        data = json.loads(locale_path.read_text(encoding="utf-8"))
        assert data.get("Long-Strip Mode"), f"Missing Long-Strip Mode in {locale_path.name}"
        assert data.get("Fit Width (Long-Strip Mode)"), (
            f"Missing Fit Width (Long-Strip Mode) in {locale_path.name}"
        )
        assert data.get(hint_key), f"Missing long-strip hint key in {locale_path.name}"


def test_long_strip_one_time_hint_detection_and_no_auto_toggle():
    from types import SimpleNamespace

    from desktop_qt_ui.ui.editor.view import EditorView

    # 普通单页、四格与小尺寸竖条图不应触发提示
    assert EditorView._is_long_strip_image(Image.new("RGB", (1600, 2300))) is False
    assert EditorView._is_long_strip_image(Image.new("RGB", (1000, 2100))) is False
    assert EditorView._is_long_strip_image(Image.new("RGB", (300, 1200))) is False
    # 典型韩漫/长条图应命中
    assert EditorView._is_long_strip_image(Image.new("RGB", (800, 4000))) is True

    toasts: list[tuple[str, int]] = []

    class _Toast:
        def show_info(self, text: str, duration: int = 2000):
            toasts.append((text, duration))

    stub = SimpleNamespace(
        _long_strip_mode=False,
        _long_strip_hint_shown=False,
        controller=SimpleNamespace(get_toast_manager=lambda: _Toast()),
        _t=lambda key, **kw: key,
        _is_long_strip_image=EditorView._is_long_strip_image,
    )

    # 1) 普通单页不弹提示
    normal_layers = SimpleNamespace(source_image=Image.new("RGB", (1600, 2300)))
    assert EditorView._maybe_show_long_strip_hint(stub, normal_layers) is False
    assert toasts == []

    # 2) 首次打开条漫弹出一次轻提示，且不自动改动 _long_strip_mode
    strip_layers = SimpleNamespace(source_image=Image.new("RGB", (800, 4000)))
    assert EditorView._maybe_show_long_strip_hint(stub, strip_layers) is True
    assert len(toasts) == 1
    assert stub._long_strip_mode is False
    assert stub._long_strip_hint_shown is True

    # 3) 同一会话再次打开另一张条漫不再重复提示
    assert EditorView._maybe_show_long_strip_hint(stub, strip_layers) is False
    assert len(toasts) == 1

    # 4) 已开启长条模式时不弹提示
    stub_enabled = SimpleNamespace(
        _long_strip_mode=True,
        _long_strip_hint_shown=False,
        controller=SimpleNamespace(get_toast_manager=lambda: _Toast()),
        _t=lambda key, **kw: key,
        _is_long_strip_image=EditorView._is_long_strip_image,
    )
    assert EditorView._maybe_show_long_strip_hint(stub_enabled, strip_layers) is False
    assert len(toasts) == 1
