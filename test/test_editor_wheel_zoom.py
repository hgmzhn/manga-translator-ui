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


class _FakeScrollBar:
    def __init__(self, value: int = 500):
        self._value = value

    def value(self) -> int:
        return self._value

    def setValue(self, value: int) -> None:
        self._value = int(value)


class _FakeViewport:
    def __init__(self, height: int = 800):
        self._height = height

    def height(self) -> int:
        return self._height


class _HarnessView(GraphicsViewInputMixin, _BaseView):
    def __init__(
        self,
        initial_scale: float = 1.0,
        *,
        long_strip_mode: bool = False,
        with_scrollbar: bool = False,
    ):
        super().__init__()
        self._scale = initial_scale
        self._long_strip_mode = long_strip_mode
        self._vbar = _FakeScrollBar(500) if with_scrollbar else None
        self._viewport = _FakeViewport(800) if with_scrollbar else None
        self.cursor_updates = 0
        self.state_emits = 0

    def verticalScrollBar(self):
        return self._vbar

    def viewport(self):
        return self._viewport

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
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ):
        self._angle = QPoint(angle_x, angle_y)
        self._pixel = QPoint(pixel_x, pixel_y)
        self._phase = phase
        self._modifiers = modifiers
        self.accepted = False

    def angleDelta(self):
        return self._angle

    def pixelDelta(self):
        return self._pixel

    def phase(self):
        return self._phase

    def modifiers(self):
        return self._modifiers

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


def test_long_strip_mode_scrolls_on_plain_wheel_and_zooms_on_alt_wheel():
    view = _HarnessView(initial_scale=1.0, long_strip_mode=True, with_scrollbar=True)

    # Plain wheel down (-120) scrolls down (increases scrollbar value) without zooming.
    ev_scroll = _FakeWheelEvent(angle_y=-120)
    view.wheelEvent(ev_scroll)
    assert ev_scroll.accepted is True
    assert math.isclose(view._scale, 1.0, rel_tol=1e-12)
    assert view._vbar.value() > 500

    # Alt + wheel (including Windows/Qt swapped angle_x) zooms cleanly.
    ev_alt_y = _FakeWheelEvent(angle_y=120, modifiers=Qt.KeyboardModifier.AltModifier)
    view.wheelEvent(ev_alt_y)
    assert ev_alt_y.accepted is True
    assert math.isclose(view._scale, 1.15, rel_tol=1e-9)

    ev_alt_x = _FakeWheelEvent(angle_x=-120, modifiers=Qt.KeyboardModifier.AltModifier)
    view.wheelEvent(ev_alt_x)
    assert ev_alt_x.accepted is True
    assert math.isclose(view._scale, 1.0, rel_tol=1e-9)

    # High-precision trackpad scroll in long-strip mode delegates to native super().wheelEvent
    # (preserving smooth pixel scrolling and momentum).
    ev_trackpad = _FakeWheelEvent(pixel_y=-24, phase=Qt.ScrollPhase.ScrollMomentum)
    view.wheelEvent(ev_trackpad)
    assert view.super_wheel_calls == 1
    assert math.isclose(view._scale, 1.0, rel_tol=1e-12)


def test_normal_mode_alt_wheel_scrolls_vertically_without_zooming():
    view = _HarnessView(initial_scale=1.0, long_strip_mode=False, with_scrollbar=True)

    ev_alt = _FakeWheelEvent(angle_x=-120, modifiers=Qt.KeyboardModifier.AltModifier)
    view.wheelEvent(ev_alt)
    assert ev_alt.accepted is True
    assert math.isclose(view._scale, 1.0, rel_tol=1e-12)
    assert view._vbar.value() > 500
