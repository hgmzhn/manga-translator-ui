from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "desktop_qt_ui"):
    entry = str(path)
    if entry not in sys.path:
        sys.path.insert(0, entry)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402

try:
    import torch  # noqa: F401
except ImportError:
    pass

from PyQt6.QtCore import QPointF  # noqa: E402
from PyQt6.QtGui import QColor, QPixmap  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
)

from desktop_qt_ui.ui.editor.graphics_items import RegionTextItem  # noqa: E402

PAGE_W, PAGE_H = 600, 400

APP = QApplication.instance() or QApplication([])
SCENE = QGraphicsScene()
VIEW = QGraphicsView(SCENE)
PAGE_ITEM = QGraphicsPixmapItem(QPixmap(PAGE_W, PAGE_H))
PAGE_ITEM.setPos(0, 0)
SCENE.addItem(PAGE_ITEM)
VIEW._image_item = PAGE_ITEM


def _make_item(angle: float = 0.0) -> RegionTextItem:
    region_data = {
        "lines": [[[200.0, 200.0], [400.0, 200.0], [400.0, 260.0], [200.0, 260.0]]],
        "center": [300.0, 230.0],
        "angle": angle,
        "text": "source",
    }
    item = RegionTextItem(region_data, 0, lambda *a: None)
    SCENE.addItem(item)
    item.set_image_item(PAGE_ITEM)
    return item


def _visible_pixmap_scene_corners(item: RegionTextItem) -> np.ndarray:
    pix = item.text_item.pixmap()
    corners = [(0, 0), (pix.width(), 0), (pix.width(), pix.height()), (0, pix.height())]
    pts = [item.text_item.mapToScene(QPointF(x, y)) for x, y in corners]
    return np.array([[p.x(), p.y()] for p in pts], dtype=np.float32)


def _scene_bbox(item: RegionTextItem):
    pix = item.text_item.pixmap()
    corners = [(0, 0), (pix.width(), 0), (pix.width(), pix.height()), (0, pix.height())]
    pts = [
        item.mapToScene(item.text_item.pos() + QPointF(x, y)) for x, y in corners
    ]
    xs = [p.x() for p in pts]
    ys = [p.y() for p in pts]
    return min(xs), min(ys), max(xs), max(ys), pix.width(), pix.height()


def test_oversized_unrotated_pixmap_fits_page() -> None:
    item = _make_item()
    pix = QPixmap(2000, 300)
    pix.fill(QColor(255, 0, 0))

    item.update_text_pixmap(
        pix, QPointF(0, 0), rotation=0.0, render_center=(300.0, 200.0)
    )

    x1, y1, x2, y2, w, h = _scene_bbox(item)
    assert w <= PAGE_W
    assert h <= PAGE_H
    assert x1 >= -0.51
    assert y1 >= -0.51
    assert x2 <= PAGE_W + 0.51
    assert y2 <= PAGE_H + 0.51


def test_oversized_rotated_pixmap_fits_page() -> None:
    item = _make_item(angle=35.0)
    pix = QPixmap(1500, 500)
    pix.fill(QColor(0, 255, 0))

    item.update_text_pixmap(
        pix, QPointF(0, 0), rotation=0.0, render_center=(300.0, 230.0)
    )

    x1, y1, x2, y2, _w, _h = _scene_bbox(item)
    assert x1 >= -0.51
    assert y1 >= -0.51
    assert x2 <= PAGE_W + 0.51
    assert y2 <= PAGE_H + 0.51


def test_fitting_pixmap_is_not_resized() -> None:
    item = _make_item()
    pix = QPixmap(300, 100)
    pix.fill(QColor(0, 0, 255))

    item.update_text_pixmap(
        pix, QPointF(0, 0), rotation=0.0, render_center=(300.0, 230.0)
    )

    x1, y1, x2, y2, w, h = _scene_bbox(item)
    assert (w, h) == (300, 100)
    assert x1 >= -0.51
    assert y1 >= -0.51
    assert x2 <= PAGE_W + 0.51
    assert y2 <= PAGE_H + 0.51


def test_update_text_pixmap_returns_fitted_quad_matching_geometry() -> None:
    for angle in (0.0, 35.0):
        item = _make_item(angle=angle)
        pix = QPixmap(1500, 500)
        pix.fill(QColor(255, 0, 0))
        returned = item.update_text_pixmap(
            pix, QPointF(0, 0), rotation=0.0, render_center=(300.0, 230.0)
        )
        assert returned is not None
        assert returned.shape == (1, 4, 2)
        visible = _visible_pixmap_scene_corners(item)
        assert np.allclose(returned.reshape(4, 2), visible, atol=1e-3)

        item.set_dst_points(returned)
        fitted = item.text_item.pixmap()
        local_pos = item.text_item.pos()
        expected_box = [
            local_pos.x(),
            local_pos.y(),
            local_pos.x() + fitted.width(),
            local_pos.y() + fitted.height(),
        ]
        assert item.geo.render_box_quad_local is None
        assert np.allclose(item.geo.render_box_local, expected_box, atol=1e-3)
        assert fitted.width() <= PAGE_W and fitted.height() <= PAGE_H


def main() -> int:
    test_oversized_unrotated_pixmap_fits_page()
    test_oversized_rotated_pixmap_fits_page()
    test_fitting_pixmap_is_not_resized()
    test_update_text_pixmap_returns_fitted_quad_matching_geometry()
    print("editor text fit: 4 passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
