"""Keep Qt teardown local to widgets created by the current test."""
import _bootstrap  # noqa: F401, I001

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent


def managed_widget(request, widget):
    def dispose():
        if not sip.isdeleted(widget) and widget.close() and not sip.isdeleted(widget):
            widget.deleteLater()
            # processEvents() runs unrelated timers and can leave DeferredDelete queued.
            QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)

    request.addfinalizer(dispose)
    return widget
