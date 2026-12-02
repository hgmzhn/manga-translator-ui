"""Runtime safety patches for qfluentwidgets on Windows + Qt >= 6.8.

Addresses two native Access Violation (0xC0000005) crash vectors observed when
Fluent widgets (especially PlainTextEdit, TableWidget, SegmentedWidget, and
PopUpAniStackedWidget inside dynamic panels such as PromptPreviewPanel) are
repeatedly destroyed and recreated:

1. ``qfluentwidgets.common.style_sheet.updateDynamicStyle`` calls
   ``widget.setStyle(QStyleFactory.create("windowsvista"))`` on Windows with
   Qt >= 6.8. ``QWidget.setStyle`` does not take ownership of the ``QStyle``,
   so the temporary Python-owned ``QWindowsVistaStyle`` can be freed by GC
   while widgets (pending ``deleteLater`` or wrapped in ``QStyleSheetStyle``)
   still hold raw C++ pointers to it. Reusing a single ``QApplication``-owned
   ``windowsvista`` style instance + ``unpolish``/``polish`` avoids the UAF
   while preserving dynamic QSS updates.

2. ``StyleSheetManager.register`` connects
   ``widget.destroyed.connect(lambda: self.deregister(widget))``, creating a
   strong-reference cycle into a ``WeakKeyDictionary`` key and invoking Python
   code referencing the widget during C++ ``~QObject`` teardown. Removing that
   redundant callback and guarding ``updateStyleSheet`` with ``sip.isdeleted``
   lets ``WeakKeyDictionary`` reclaim widgets cleanly without crashing.

3. ``FluentLabelBase._init`` connects a strong-reference lambda to the global
   ``qconfig.themeChanged`` signal, permanently leaking every destroyed
   ``BodyLabel``/``CaptionLabel``/``TitleLabel`` and keeping them pinned in
   ``styleSheetManager.widgets``. Replacing the lambda with a bound ``QObject``
   method lets Qt auto-disconnect it upon widget destruction.
"""

from __future__ import annotations

import sys

from PyQt6 import sip
from PyQt6.QtWidgets import QApplication, QStyleFactory, QWidget

_PATCHES_INSTALLED = False
_SHARED_WINDOWSVISTA_STYLE = None

_UPDATE_DYNAMIC_STYLE_MODULES = (
    "qfluentwidgets.common.style_sheet",
    "qfluentwidgets.components.widgets.command_bar",
    "qfluentwidgets.components.widgets.line_edit",
    "qfluentwidgets.components.widgets.table_view",
    "qfluentwidgets.components.widgets.tree_view",
)


def _get_shared_windowsvista_style():
    """Return a single QApplication-owned windowsvista QStyle instance."""
    global _SHARED_WINDOWSVISTA_STYLE

    app = QApplication.instance()
    if app is None:
        return None

    style = _SHARED_WINDOWSVISTA_STYLE
    if style is not None and not sip.isdeleted(style):
        try:
            if style.parent() is app:
                return style
        except RuntimeError:
            pass

    style = QStyleFactory.create("windowsvista")
    if style is not None:
        style.setParent(app)
        _SHARED_WINDOWSVISTA_STYLE = style
    return style


def safe_update_dynamic_style(widget: QWidget) -> None:
    """Refresh dynamic QSS properties without leaking/dangling temporary QStyles."""
    if widget is None or sip.isdeleted(widget):
        return

    from qfluentwidgets.common.config import QT_VERSION

    if sys.platform != "win32" or QT_VERSION < (6, 8, 0):
        app_style = QApplication.style()
        if app_style is not None:
            widget.setStyle(app_style)
        return

    shared_style = _get_shared_windowsvista_style()
    if shared_style is not None:
        style_id = id(shared_style)
        if getattr(widget, "_mt_dynamic_style_id", None) != style_id:
            widget.setStyle(shared_style)
            try:
                widget._mt_dynamic_style_id = style_id
            except AttributeError:
                pass
        else:
            current_style = widget.style()
            if current_style is not None:
                current_style.unpolish(widget)
                current_style.polish(widget)
    else:
        app_style = QApplication.style()
        if app_style is not None:
            widget.setStyle(app_style)


def install_qfluentwidgets_safety_patches() -> None:
    """Install idempotent safety patches onto qfluentwidgets style helpers."""
    global _PATCHES_INSTALLED
    if _PATCHES_INSTALLED:
        return

    import importlib
    import qfluentwidgets.common.style_sheet as ss

    # 1. Patch StyleSheetManager to rely on WeakKeyDictionary + sip.isdeleted
    #    instead of strong-reference widget.destroyed lambdas.
    if all(
        hasattr(ss, attr)
        for attr in (
            "StyleSheetManager",
            "StyleSheetFile",
            "StyleSheetCompose",
            "CustomStyleSheet",
            "CustomStyleSheetWatcher",
            "DirtyStyleSheetWatcher",
            "styleSheetManager",
            "setStyleSheet",
            "qconfig",
        )
    ):
        def _safe_register(self, source, widget: QWidget, reset: bool = True):
            if widget is None or sip.isdeleted(widget):
                return
            if isinstance(source, str):
                source = ss.StyleSheetFile(source)

            if widget not in self.widgets:
                widget.installEventFilter(ss.CustomStyleSheetWatcher(widget))
                widget.installEventFilter(ss.DirtyStyleSheetWatcher(widget))
                self.widgets[widget] = ss.StyleSheetCompose(
                    [source, ss.CustomStyleSheet(widget)]
                )

            if not reset:
                self.source(widget).add(source)
            else:
                self.widgets[widget] = ss.StyleSheetCompose(
                    [source, ss.CustomStyleSheet(widget)]
                )

        def _safe_deregister(self, widget: QWidget):
            if widget is None:
                return
            try:
                self.widgets.pop(widget, None)
            except Exception:
                pass

        def _safe_update_style_sheet(lazy: bool = False):
            removes = []
            for widget, file in list(ss.styleSheetManager.items()):
                if widget is None or sip.isdeleted(widget):
                    removes.append(widget)
                    continue
                try:
                    if not (lazy and widget.visibleRegion().isNull()):
                        ss.setStyleSheet(widget, file, ss.qconfig.theme)
                    else:
                        ss.styleSheetManager.register(file, widget)
                        widget.setProperty("dirty-qss", True)
                except RuntimeError:
                    removes.append(widget)

            for widget in removes:
                ss.styleSheetManager.deregister(widget)

        ss.StyleSheetManager.register = _safe_register
        ss.StyleSheetManager.deregister = _safe_deregister
        ss.updateStyleSheet = _safe_update_style_sheet

    # 2. Patch updateDynamicStyle in style_sheet and every submodule that
    #    imported it by value.
    for mod_name in _UPDATE_DYNAMIC_STYLE_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        if hasattr(mod, "updateDynamicStyle"):
            setattr(mod, "updateDynamicStyle", safe_update_dynamic_style)

    for mod_name, mod in list(sys.modules.items()):
        if mod is not None and mod_name.startswith("qfluentwidgets") and hasattr(mod, "updateDynamicStyle"):
            setattr(mod, "updateDynamicStyle", safe_update_dynamic_style)

    # 3. Patch FluentLabelBase._init to use a Qt-managed bound method instead
    #    of a lambda connected to global qconfig.themeChanged (prevents
    #    permanent BodyLabel/CaptionLabel leaks across dynamic panel rebuilds).
    try:
        from qfluentwidgets.components.widgets.label import FluentLabelBase

        if all(
            hasattr(FluentLabelBase, attr)
            for attr in ("_init", "getFont", "setTextColor", "_onContextMenuRequested")
        ):
            def _mt_on_theme_changed(self, *_args):
                if sip.isdeleted(self):
                    return
                self.setTextColor(self.lightColor, self.darkColor)

            def _safe_label_init(self):
                ss.FluentStyleSheet.LABEL.apply(self)
                self.setFont(self.getFont())
                self.setTextColor()
                ss.qconfig.themeChanged.connect(self._mt_on_theme_changed)
                self.customContextMenuRequested.connect(self._onContextMenuRequested)
                return self

            FluentLabelBase._mt_on_theme_changed = _mt_on_theme_changed
            FluentLabelBase._init = _safe_label_init
    except Exception:
        pass

    _PATCHES_INSTALLED = True
