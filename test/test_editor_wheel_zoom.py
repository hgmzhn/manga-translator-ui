import _bootstrap  # noqa: F401

import math

from PyQt6.QtCore import QPoint, Qt

from desktop_qt_ui.ui.editor.graphics_view_input import GraphicsViewInputMixin


class _FakeTransform:
    def __init__(self, scale: float):
        self._scale = scale

    def m11(self) -> float:
        return self._scale


class _BaseView:
    def __init__(self):
        self.super_wheel_calls = 0

    def wheelEvent(self, event):
        self.super_wheel_calls += 1


class _HarnessView(GraphicsViewInputMixin, _BaseView):
    def __init__(self, initial_scale: float = 1.0):
        super().__init__()
        self._scale = initial_scale
        self.cursor_updates = 0
        self.state_emits = 0

    def transform(self):
        return _FakeTransform(self._scale)

    def scale(self, sx: float, sy: float):
        assert math.isclose(sx, sy, rel_tol=1e-12)
        self._scale *= sx

    def _update_cursor(self):
        self.cursor_updates += 1

    def _emit_view_state_changed(self):
        self.state_emits += 1


class _FakeWheelEvent:
    def __init__(
        self,
        angle_y: int = 0,
        angle_x: int = 0,
        pixel_y: int = 0,
        pixel_x: int = 0,
        phase: Qt.ScrollPhase = Qt.ScrollPhase.NoScrollPhase,
    ):
        self._angle = QPoint(angle_x, angle_y)
        self._pixel = QPoint(pixel_x, pixel_y)
        self._phase = phase
        self.accepted = False

    def angleDelta(self):
        return self._angle

    def pixelDelta(self):
        return self._pixel

    def phase(self):
        return self._phase

    def accept(self):
        self.accepted = True


def test_standard_notched_mouse_wheel_keeps_exact_1_15_factor():
    view = _HarnessView(initial_scale=1.0)

    ev_in = _FakeWheelEvent(angle_y=120)
    view.wheelEvent(ev_in)
    assert ev_in.accepted is True
    assert math.isclose(view._scale, 1.15, rel_tol=1e-9)

    ev_out = _FakeWheelEvent(angle_y=-120)
    view.wheelEvent(ev_out)
    assert ev_out.accepted is True
    assert math.isclose(view._scale, 1.0, rel_tol=1e-9)
    assert view.super_wheel_calls == 0


def test_high_precision_trackpad_events_scale_proportionally_instead_of_slamming():
    view = _HarnessView(initial_scale=1.0)

    # 20 micro-events of -6 angleDelta sum to -120 (one standard notch),
    # which must zoom out by 1/1.15 (~0.8696) rather than 1.15^-20 (~0.061).
    for _ in range(20):
        ev = _FakeWheelEvent(angle_y=-6, phase=Qt.ScrollPhase.ScrollUpdate)
        view.wheelEvent(ev)
        assert ev.accepted is True

    assert math.isclose(view._scale, 1.0 / 1.15, rel_tol=1e-9)


def test_macos_scroll_momentum_phase_is_ignored_without_zoom_runaway():
    view = _HarnessView(initial_scale=1.0)

    ev = _FakeWheelEvent(angle_y=-60, phase=Qt.ScrollPhase.ScrollMomentum)
    view.wheelEvent(ev)

    assert ev.accepted is True
    assert math.isclose(view._scale, 1.0, rel_tol=1e-12)
    assert view.super_wheel_calls == 0


def test_horizontal_wheel_delegates_to_super_and_vertical_pixel_fallback_works():
    view = _HarnessView(initial_scale=1.0)

    ev_h = _FakeWheelEvent(angle_x=120, angle_y=0)
    view.wheelEvent(ev_h)
    assert view.super_wheel_calls == 1
    assert math.isclose(view._scale, 1.0, rel_tol=1e-12)

    ev_px = _FakeWheelEvent(angle_x=0, angle_y=0, pixel_y=12, pixel_x=0)
    view.wheelEvent(ev_px)
    assert ev_px.accepted is True
    assert view.super_wheel_calls == 1
    assert math.isclose(view._scale, 1.15 ** (12 / 120.0), rel_tol=1e-9)
