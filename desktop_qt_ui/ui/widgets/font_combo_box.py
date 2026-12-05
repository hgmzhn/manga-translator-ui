"""Fluent searchable font selector widget."""

from __future__ import annotations

import weakref
from collections.abc import Callable

from PyQt6.QtCore import (
    QAbstractListModel,
    QEasingCurve,
    QEvent,
    QLocale,
    QModelIndex,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QSignalBlocker,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import QFont, QGuiApplication, QRegion, QWheelEvent
from PyQt6.QtWidgets import QListView, QVBoxLayout, QWidget
from qfluentwidgets import LineEdit, MenuAnimationType
from qfluentwidgets.components.widgets.combo_box import ComboBoxMenu
from qfluentwidgets.components.widgets.menu import (
    IndicatorMenuItemDelegate,
    MenuAnimationManager,
)
from qfluentwidgets.components.widgets.scroll_bar import SmoothScrollDelegate

from ui.widgets.wheel_filter import TopLevelComboBox, _stop_popup_animation
from utils.font_list import (
    _cached_qfont_for_value,
    _clear_font_catalog_caches,
    _resolve_catalog_value,
    _search_key,
    font_value,
    is_system_fonts_enabled,
    localized_font_family,
    populate_font_combo,
    qfont_for_value,
    register_font_catalog_listener,
    split_font_value,
)

_FONT_SEARCH_PLACEHOLDERS = {
    "zh_CN": "搜索字体…",
    "zh_TW": "搜尋字型…",
    "ja_JP": "フォントを検索…",
    "ko_KR": "글꼴 검색…",
    "es_ES": "Buscar fuentes…",
    "en_US": "Search fonts…",
}

_FONT_COMBO_INSTANCES: weakref.WeakSet = weakref.WeakSet()


def _on_system_fonts_policy_changed(enabled: bool) -> None:
    for combo in list(_FONT_COMBO_INSTANCES):
        try:
            combo.set_include_system_fonts(enabled)
        except RuntimeError:
            continue


register_font_catalog_listener(_on_system_fonts_policy_changed)


class _FontMenuModel(QAbstractListModel):
    """Full font catalog model with precomputed searchable metadata."""

    SearchRole = int(Qt.ItemDataRole.UserRole) + 1

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self._entries = tuple(entries)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._entries)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._entries):
            return None
        display, value, search_terms = self._entries[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return display
        if role == Qt.ItemDataRole.UserRole:
            return value
        if role == self.SearchRole:
            return search_terms
        if role == Qt.ItemDataRole.SizeHintRole:
            width = (
                self.parent().fontMetrics().horizontalAdvance(display)
                if self.parent()
                else len(display) * 8
            )
            return QSize(40 + width, 33)
        return None


class _FontFilterProxyModel(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._query = ""

    def set_filter(self, text: str):
        query = _search_key(text.strip())
        if query == self._query:
            return
        self._query = query
        self.invalidateRowsFilter()

    def filterAcceptsRow(self, source_row, source_parent):
        if not self._query:
            return True
        model = self.sourceModel()
        index = model.index(source_row, 0, source_parent)
        return self._query in str(model.data(index, _FontMenuModel.SearchRole) or "")


class _FontMenuDelegate(IndicatorMenuItemDelegate):
    """Resolve and paint preview fonts only for rows requested by the viewport."""

    def paint(self, painter, option, index):
        value = index.model().data(index, Qt.ItemDataRole.UserRole)
        option.font = _cached_qfont_for_value(str(value or ""))
        super().paint(painter, option, index)

    def sizeHint(self, option, index):
        hint = index.model().data(index, Qt.ItemDataRole.SizeHintRole)
        return QSize(max(hint.width(), 1), 33)


class _FontMenuScrollDelegate(SmoothScrollDelegate):
    """Preserve Fluent mouse-wheel scrolling and add native touchpad deltas."""

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.Wheel:
            return super().eventFilter(obj, event)

        pixel_y = event.pixelDelta().y()
        if pixel_y:
            bar = self.parent().verticalScrollBar()
            target = max(bar.minimum(), min(bar.maximum(), bar.value() - pixel_y))
            if target == bar.value():
                return False
            bar.setValue(target)
            event.accept()
            return True

        if event.angleDelta().isNull():
            return False
        return super().eventFilter(obj, event)


class _FontMenuListView(QListView):
    """QListView replacement retaining MenuActionListWidget sizing semantics."""

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self._itemHeight = 33
        self._maxVisibleItems = -1
        self._font_model = _FontMenuModel(entries, self)
        self._filter_model = _FontFilterProxyModel(self)
        self._filter_model.setSourceModel(self._font_model)
        self.setModel(self._filter_model)
        self.setObjectName("comboListWidget")
        self.setViewportMargins(0, 2, 0, 6)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setDragEnabled(False)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(self.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setItemDelegate(_FontMenuDelegate(self))
        self.scrollDelegate = _FontMenuScrollDelegate(self)
        self._natural_width = 1

    def recalculateNaturalWidth(self):
        self._natural_width = max(
            (
                40 + self.fontMetrics().horizontalAdvance(entry[0])
                for entry in self._font_model._entries
            ),
            default=1,
        )

    def setItemHeight(self, height: int):
        self._itemHeight = int(height)
        self.adjustSize()

    def setMaxVisibleItems(self, num: int):
        self._maxVisibleItems = int(num)
        self.adjustSize()

    def maxVisibleItems(self):
        return self._maxVisibleItems

    def itemsHeight(self):
        rows = self._filter_model.rowCount()
        if self._maxVisibleItems > 0:
            rows = min(rows, self._maxVisibleItems)
        margins = self.viewportMargins()
        return rows * self._itemHeight + margins.top() + margins.bottom()

    def heightForAnimation(self, pos, aniType):
        manager = MenuAnimationManager.make(self, aniType)
        _width, available_height = manager.availableViewSize(pos)
        return min(self.itemsHeight(), available_height)

    def adjustSize(self, pos=None, aniType=MenuAnimationType.NONE):
        manager = MenuAnimationManager.make(self, aniType)
        available_width, available_height = manager.availableViewSize(pos)
        margins = self.viewportMargins()
        width = max(
            min(
                available_width,
                self._natural_width + margins.left() + margins.right() + 2,
            ),
            self.minimumWidth(),
        )
        height = min(available_height, self.itemsHeight() + 3)
        if self._maxVisibleItems > 0:
            height = min(
                height,
                self._maxVisibleItems * self._itemHeight
                + margins.top()
                + margins.bottom()
                + 3,
            )
        self.setFixedSize(max(width, 1), max(height, 1))

    def setCurrentRow(self, source_row: int):
        source_index = self._font_model.index(source_row, 0)
        index = self._filter_model.mapFromSource(source_index)
        if not index.isValid():
            self.clearSelection()
            self.setCurrentIndex(QModelIndex())
            return
        self.setCurrentIndex(index)
        self.selectionModel().select(
            index, self.selectionModel().SelectionFlag.ClearAndSelect
        )

    def set_filter(self, text: str):
        self._filter_model.set_filter(text)

    def source_row(self, index: QModelIndex) -> int:
        if not index.isValid():
            return -1
        return self._filter_model.mapToSource(index).row()


class _FontMenuRevealAnimation(QObject):
    """Fluent-duration reveal that keeps the search field anchored."""

    def __init__(self, menu):
        super().__init__(menu)
        self.ani = QPropertyAnimation(menu, b"revealProgress", menu)
        self.ani.setDuration(250)
        self.ani.setEasingCurve(QEasingCurve.Type.OutQuad)


class _FontComboBoxMenu(ComboBoxMenu):
    """Fluent searchable menu backed by a full model and virtualized view."""

    _WINDOW_FLAGS = (
        Qt.WindowType.Tool
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.NoDropShadowWindowHint
    )

    fontHovered = pyqtSignal(str)
    fontSelected = pyqtSignal(int)

    def __init__(self, font_entries, placeholder, parent=None):
        self._font_entries = tuple(font_entries)
        self._was_activated = False
        self._anchor = None
        self._anchor_watchers = ()
        self._opens_upward: bool | None = None
        self._content_opens_upward: bool | None = None
        self._application_filter_installed = False
        self._reveal_progress = 1.0
        super().__init__(parent)
        old_view = self.view
        self.hBoxLayout.removeWidget(old_view)
        old_view.hide()
        old_view.deleteLater()
        self.view = _FontMenuListView(self._font_entries, self)
        self.view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setShadowEffect()
        self._container = QWidget(self)
        self._content_layout = QVBoxLayout(self._container)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(6)
        self.search_edit = LineEdit(self._container)
        self.search_edit.setPlaceholderText(placeholder)
        self.search_edit.setClearButtonEnabled(True)
        self._content_layout.addWidget(self.search_edit)
        self._content_layout.addWidget(self.view)
        self.hBoxLayout.addWidget(self._container, 1)
        self.search_edit.textChanged.connect(self._filter_items)
        self.view.entered.connect(self._on_index_entered)
        self.view.clicked.connect(self._on_index_clicked)
        self._apply_view_style()

    def _apply_view_style(self):
        self.view.setStyleSheet(
            self.styleSheet().replace("MenuActionListWidget", "_FontMenuListView")
        )
        self.view.recalculateNaturalWidth()
        self.view.adjustSize()

    def bind_to_anchor(self, anchor) -> None:
        """Keep this independent tool window attached to its combo box."""
        self._anchor = anchor
        watchers = []
        widget = anchor
        while widget is not None:
            if widget not in watchers:
                watchers.append(widget)
                widget.installEventFilter(self)
            widget = widget.parentWidget()
        self._anchor_watchers = tuple(watchers)
        application = QGuiApplication.instance()
        if application is not None:
            application.installEventFilter(self)
            self._application_filter_installed = True
        self._layout_for_anchor()

    def _layout_for_anchor(self) -> None:
        """Size and place the list around the input instead of below the menu."""
        anchor = self._anchor
        if anchor is None:
            return
        try:
            anchor_top_left = anchor.mapToGlobal(QPoint())
            anchor_center = anchor.mapToGlobal(anchor.rect().center())
            anchor_width = anchor.width()
            anchor_height = anchor.height()
        except RuntimeError:
            return

        screen = (
            QGuiApplication.screenAt(anchor_center) or QGuiApplication.primaryScreen()
        )
        if screen is None:
            return
        available = screen.availableGeometry()
        margins = self.layout().contentsMargins()
        spacing = self._content_layout.spacing()
        desired_view_height = self.view.itemsHeight() + 3
        available_below = max(
            1,
            available.bottom()
            + 1
            - anchor_top_left.y()
            - anchor_height
            - spacing
            - margins.bottom(),
        )
        available_above = max(
            1,
            anchor_top_left.y() - available.top() - spacing - margins.top(),
        )
        if self._opens_upward is None:
            below_height = min(desired_view_height, available_below)
            above_height = min(desired_view_height, available_above)
            self._opens_upward = above_height > below_height
        maximum_view_height = available_above if self._opens_upward else available_below
        view_height = max(1, min(desired_view_height, maximum_view_height))

        if self._content_opens_upward != self._opens_upward:
            self._content_layout.removeWidget(self.search_edit)
            self._content_layout.removeWidget(self.view)
            if self._opens_upward:
                self._content_layout.addWidget(self.view)
                self._content_layout.addWidget(self.search_edit)
            else:
                self._content_layout.addWidget(self.search_edit)
                self._content_layout.addWidget(self.view)
            self._content_opens_upward = self._opens_upward

        self.search_edit.setFixedSize(anchor_width, anchor_height)
        self.view.setFixedSize(anchor_width, view_height)
        self._content_layout.activate()
        self.layout().activate()
        self.adjustSize()

        x = anchor_top_left.x() - margins.left()
        if self._opens_upward:
            y = anchor_top_left.y() - margins.top() - self.view.height() - spacing
        else:
            y = anchor_top_left.y() - margins.top()
        x = max(available.left(), min(x, available.right() - self.width() + 1))
        self.move(x, y)

    def _follow_anchor(self) -> None:
        if self._anchor is None or not self.isVisible():
            return
        _stop_popup_animation(self)
        self.clearMask()
        self._layout_for_anchor()

    def _detach_anchor(self) -> None:
        if self._application_filter_installed:
            application = QGuiApplication.instance()
            if application is not None:
                application.removeEventFilter(self)
            self._application_filter_installed = False
        for widget in self._anchor_watchers:
            try:
                widget.removeEventFilter(self)
            except RuntimeError:
                pass
        self._anchor_watchers = ()
        self._anchor = None
        self._opens_upward = None
        self._content_opens_upward = None

    def _on_index_entered(self, index):
        row = self.view.source_row(index)
        if 0 <= row < len(self._font_entries):
            self.fontHovered.emit(self._font_entries[row][1])
        else:
            self.fontHovered.emit("")

    def _on_index_clicked(self, index):
        row = self.view.source_row(index)
        if not 0 <= row < len(self._font_entries):
            return
        self.fontSelected.emit(row)
        self._hideMenu(False)

    def leaveEvent(self, event):
        self.fontHovered.emit("")
        super().leaveEvent(event)

    def _filter_items(self, text: str) -> None:
        self.view.set_filter(text)
        self.view.scrollToTop()

    def adjustSize(self):
        if not hasattr(self, "_container"):
            return super().adjustSize()
        margins = self.layout().contentsMargins()
        hint = self._container.sizeHint()
        self.setFixedSize(
            hint.width() + margins.left() + margins.right(),
            hint.height() + margins.top() + margins.bottom(),
        )

    def _set_reveal_progress(self, progress: float) -> None:
        self._reveal_progress = max(0.0, min(1.0, float(progress)))
        if self._reveal_progress >= 1.0:
            self.clearMask()
            return
        search_top = self.search_edit.mapTo(self, QPoint()).y()
        search_bottom = search_top + self.search_edit.height()
        if self._opens_upward:
            start_top = max(0, search_top - self.layout().contentsMargins().top())
            top = round(start_top * (1.0 - self._reveal_progress))
            visible = QRect(0, top, self.width(), self.height() - top)
        else:
            margins = self.layout().contentsMargins()
            start_bottom = min(
                self.height(),
                search_bottom + self._content_layout.spacing() + margins.top(),
            )
            bottom = round(
                start_bottom + (self.height() - start_bottom) * self._reveal_progress
            )
            visible = QRect(0, 0, self.width(), bottom)
        self.setMask(QRegion(visible))

    def _get_reveal_progress(self) -> float:
        return self._reveal_progress

    revealProgress = pyqtProperty(
        float, fget=_get_reveal_progress, fset=_set_reveal_progress
    )

    def show_for_anchor(self) -> None:
        self.aniManager = _FontMenuRevealAnimation(self)
        animation = self.aniManager.ani
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.finished.connect(self.clearMask)
        self._set_reveal_progress(0.0)
        self.show()
        self.raise_()
        self.activateWindow()
        animation.start()
        QTimer.singleShot(0, self.search_edit.setFocus)

    @staticmethod
    def _belongs_to(obj, root) -> bool:
        while obj is not None:
            if obj is root:
                return True
            try:
                obj = obj.parent()
            except RuntimeError:
                return False
        return False

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonPress and self.isVisible():
            global_position = getattr(event, "globalPosition", lambda: None)()
            point = global_position.toPoint() if global_position is not None else None
            inside_menu = point is not None and self.frameGeometry().contains(point)
            inside_anchor = False
            if point is not None and self._anchor is not None:
                try:
                    anchor_rect = self._anchor.rect()
                    anchor_rect.moveTopLeft(self._anchor.mapToGlobal(QPoint()))
                    inside_anchor = anchor_rect.contains(point)
                except RuntimeError:
                    pass
            if (
                not inside_menu
                and not inside_anchor
                and not self._belongs_to(watched, self)
                and not self._belongs_to(watched, self._anchor)
            ):
                self._hideMenu(True)
        if watched in self._anchor_watchers and event.type() in {
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.Show,
        }:
            self._follow_anchor()
        return super().eventFilter(watched, event)

    def event(self, e):
        result = super().event(e)
        if e.type() == QEvent.Type.WindowActivate:
            self._was_activated = True
        elif e.type() == QEvent.Type.WindowDeactivate and self._was_activated:
            self._hideMenu(True)
        return result

    def mousePressEvent(self, e):
        pass

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self._hideMenu(True)
            return
        super().keyPressEvent(e)

    def closeEvent(self, event):
        self._detach_anchor()
        _stop_popup_animation(self)
        super().closeEvent(event)


class FontComboBox(TopLevelComboBox):
    """QFontComboBox-compatible selector backed by Fluent ComboBox styling."""

    currentFontChanged = pyqtSignal(QFont)
    fontPreviewChanged = pyqtSignal(str)

    def __init__(self, parent=None, locale_getter: Callable[[], str] | None = None):
        self._locale_getter = locale_getter
        self._cached_locale_code: str | None = None
        self._include_system_fonts = is_system_fonts_enabled()
        self._font_search_terms: dict[str, str] = {}
        super().__init__(parent)
        _FONT_COMBO_INSTANCES.add(self)
        self.currentIndexChanged.connect(self._emit_current_font_changed)
        self.refresh(QFont().family())

    def _createComboMenu(self):
        locale_code = self._locale_code()
        entries = [
            (
                item.text,
                str(item.userData or item.text),
                self._font_search_terms.get(str(item.userData), _search_key(item.text)),
            )
            for item in self.items
        ]
        menu = _FontComboBoxMenu(
            entries,
            _FONT_SEARCH_PLACEHOLDERS.get(
                locale_code, _FONT_SEARCH_PLACEHOLDERS["en_US"]
            ),
            self._popup_parent(),
        )
        menu.fontHovered.connect(self.fontPreviewChanged)
        menu.fontSelected.connect(self._on_menu_font_selected)
        menu.closedSignal.connect(lambda: self.fontPreviewChanged.emit(""))
        menu.adjustSize()
        return menu

    def _showComboMenu(self):
        self.refresh()
        if not self.items:
            return
        menu = self._createComboMenu()
        menu.setMaxVisibleItems(self.maxVisibleItems())
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.closedSignal.connect(self._onDropMenuClosed)
        self.dropMenu = menu
        menu.view.setCurrentRow(self.currentIndex())
        menu.bind_to_anchor(self)
        menu.show_for_anchor()

    def _on_menu_font_selected(self, row: int):
        if 0 <= row < self.count():
            self._onItemClicked(row)

    def refresh(self, current_family: str | None = None, force: bool = False) -> None:
        if force:
            _clear_font_catalog_caches()
        family = (
            self.currentFamily()
            if current_family is None
            else str(current_family or "")
        )
        blocker = QSignalBlocker(self)
        try:
            populate_font_combo(self, family or None, self._locale_code())
            if not family:
                self.setCurrentIndex(-1)
        finally:
            del blocker

    def refresh_ui_texts(self) -> None:
        self._cached_locale_code = None
        self.refresh()

    def set_include_system_fonts(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._include_system_fonts == enabled:
            return
        current = self.currentFamily()
        self._include_system_fonts = enabled
        self.refresh(current)

    def wheelEvent(self, event: QWheelEvent) -> None:
        """Font selection is explicit: scrolling never changes the family."""
        event.ignore()

    def _locale_code(self) -> str:
        if self._cached_locale_code is not None:
            return self._cached_locale_code
        locale_code = ""
        if self._locale_getter is not None:
            try:
                locale_code = str(self._locale_getter() or "")
            except RuntimeError:
                pass
        self._cached_locale_code = locale_code or QLocale.system().name()
        return self._cached_locale_code

    def currentFamily(self) -> str:
        return str(self.currentData() or self.currentText() or "")

    def setCurrentFamily(self, family: str) -> None:
        value = str(family or "")
        if not value:
            self.setCurrentIndex(-1)
            return
        value = _resolve_catalog_value(value, self._locale_code(), self._include_system_fonts)
        index = self.findData(value)
        if index < 0:
            family_name, style = split_font_value(value)
            display, aliases = localized_font_family(family_name, self._locale_code())
            if style:
                display = f"{display} - {style}"
            self.addItem(display, userData=value)
            self._font_search_terms[value] = _search_key(
                " ".join((display, *aliases, style))
            )
            index = self.count() - 1
        self.setCurrentIndex(index)

    def currentFont(self) -> QFont:
        return qfont_for_value(self.currentFamily())

    def setCurrentFont(self, font: QFont) -> None:
        self.setCurrentFamily(font_value(font.family(), font.styleName()))

    def _emit_current_font_changed(self, _index: int) -> None:
        self.currentFontChanged.emit(self.currentFont())


__all__ = ["FontComboBox"]
