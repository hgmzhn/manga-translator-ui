"""Small Qt widget cleanup helpers shared by dynamic layouts."""

from PyQt6 import sip
from PyQt6.QtCore import QAbstractAnimation
from PyQt6.QtWidgets import QWidget


def _stop_widget_animations(widget: QWidget) -> None:
    """Stop running Qt/Fluent animations attached to a widget subtree before deletion."""
    # PopUpAniStackedWidget stores parentless QPropertyAnimation objects in
    # `aniInfos` and connects `ani.finished` to `__onAniFinished`. Stop and
    # clear them explicitly so they cannot fire against a deleted widget.
    for candidate in (widget, *widget.findChildren(QWidget)):
        if sip.isdeleted(candidate):
            continue
        ani_infos = getattr(candidate, "aniInfos", None)
        if isinstance(ani_infos, list):
            active_ani = getattr(candidate, "_ani", None)
            if active_ani is not None and not sip.isdeleted(active_ani):
                try:
                    active_ani.finished.disconnect()
                except (RuntimeError, TypeError):
                    pass
                try:
                    active_ani.stop()
                except RuntimeError:
                    pass
                candidate._ani = None
            for info in ani_infos:
                info_ani = getattr(info, "ani", None)
                if info_ani is not None and not sip.isdeleted(info_ani):
                    try:
                        info_ani.finished.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                    try:
                        info_ani.stop()
                    except RuntimeError:
                        pass
            ani_infos.clear()

    for animation in widget.findChildren(QAbstractAnimation):
        if sip.isdeleted(animation):
            continue
        try:
            if animation.state() != QAbstractAnimation.State.Stopped:
                animation.stop()
        except RuntimeError:
            pass


def delete_widget(widget: QWidget | None) -> None:
    """Hide a widget immediately and let Qt destroy it at the event-loop boundary."""
    if widget is None or sip.isdeleted(widget):
        return
    try:
        widget.hide()
    except RuntimeError:
        return

    _stop_widget_animations(widget)

    for candidate in (widget, *widget.findChildren(QWidget)):
        if sip.isdeleted(candidate):
            continue
        hide_popup = getattr(candidate, "hidePopup", None)
        if not callable(hide_popup):
            continue
        try:
            hide_popup()
        except RuntimeError:
            pass

    cleanup_event_filters = getattr(widget, "_cleanup_event_filters", None)
    if callable(cleanup_event_filters):
        cleanup_event_filters()
    widget.deleteLater()


def clear_layout(layout, *, restore_stretch: bool = False) -> None:
    """Recursively clear widgets and child layouts without reparenting widgets."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            delete_widget(widget)
            continue
        child_layout = item.layout()
        if child_layout is not None:
            clear_layout(child_layout)
            child_layout.deleteLater()
    if restore_stretch:
        layout.addStretch(1)
