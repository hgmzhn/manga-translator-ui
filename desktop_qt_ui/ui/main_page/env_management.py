import logging
import os
import re
import textwrap
from functools import partial

from manga_translator.api_key_rotation import (
    MAX_ROTATION_SLOTS,
    ROTATION_STRATEGIES,
    APIEndpoint,
    clear_api_status,
    get_api_status,
    get_indexed_env_key,
    get_rotation_slot_count,
    get_strategy_env_key,
    is_endpoint_unavailable,
    iter_api_candidates,
    make_endpoint_status_key,
    normalize_rotation_strategy,
    record_api_failure,
    record_api_success,
)
from manga_translator.image_formats import (
    IMAGE_FILE_DIALOG_FILTER,
    IMAGE_FILE_DIALOG_PATTERNS,
)
from manga_translator.search import (
    get_search_provider_by_env_prefix,
    get_search_provider_env_prefixes,
    get_search_provider_spec,
    list_search_provider_specs,
)
from manga_translator.utils.openai_compat import resolve_openai_compatible_api_key
from PyQt6.QtCore import QByteArray, QMimeData, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QDrag, QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    HorizontalSeparator,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
    ToolButton,
    isDarkTheme,
)
from qfluentwidgets import FluentIcon as FIF
from qfluentwidgets import LineEdit as FluentLineEdit

from ui.fluent_icon import themed_fluent_svg_icon
from ui.widgets.toggle_switch import ToggleSwitch
from ui.widgets.wheel_filter import NoWheelComboBox as QComboBox

API_ROTATION_UI_MAX_SLOTS = min(10, MAX_ROTATION_SLOTS)

logger = logging.getLogger(__name__)

_API_SLOT_MIME_TYPE = "application/x-manga-translator-api-slot"


class _ApiSlotDragHandle(ToolButton):
    drag_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setIcon(FIF.MOVE)
        self.setFixedSize(28, 28)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_start: QPoint | None = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (
            self._drag_start is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and (event.position().toPoint() - self._drag_start).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            self._drag_start = None
            self.drag_requested.emit()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_start = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)


def _resolve_api_slot_drop_target(
    source_index: int,
    hovered_index: int,
    *,
    drop_after: bool,
    slot_count: int,
) -> int:
    """Convert a before/after card drop into the moved slot's final 1-based index."""
    slot_count = max(1, int(slot_count))
    source_row = max(0, min(int(source_index) - 1, slot_count - 1))
    hovered_row = max(0, min(int(hovered_index) - 1, slot_count - 1))
    insertion_row = hovered_row + (1 if drop_after else 0)
    target_row = insertion_row - 1 if source_row < insertion_row else insertion_row
    return max(0, min(target_row, slot_count - 1)) + 1


class _ApiRotationSlotCard(SimpleCardWidget):
    reorder_requested = pyqtSignal(int, int)

    def __init__(self, group_key: str, slot_index: int, slot_count: int, parent=None):
        super().__init__(parent)
        self._group_key = str(group_key)
        self._slot_index = int(slot_index)
        self._slot_count = int(slot_count)
        self._drop_after: bool | None = None
        self.setAcceptDrops(True)

    def start_drag(self) -> None:
        mime_data = QMimeData()
        payload = f"{self._group_key}\0{self._slot_index}".encode("utf-8")
        mime_data.setData(_API_SLOT_MIME_TYPE, QByteArray(payload))

        drag = QDrag(self)
        drag.setMimeData(mime_data)
        drag.exec(Qt.DropAction.MoveAction)

    def _drag_source_index(self, mime_data) -> int | None:
        if not mime_data.hasFormat(_API_SLOT_MIME_TYPE):
            return None
        try:
            payload = bytes(mime_data.data(_API_SLOT_MIME_TYPE)).decode("utf-8")
            group_key, index_text = payload.split("\0", 1)
            if group_key != self._group_key:
                return None
            source_index = int(index_text)
        except (UnicodeDecodeError, ValueError):
            return None
        if not 1 <= source_index <= self._slot_count:
            return None
        return source_index

    def _set_drop_position(self, drop_after: bool | None) -> None:
        if self._drop_after == drop_after:
            return
        self._drop_after = drop_after
        self.update()

    def dragEnterEvent(self, event):
        if self._drag_source_index(event.mimeData()) is None:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragMoveEvent(self, event):
        if self._drag_source_index(event.mimeData()) is None:
            self._set_drop_position(None)
            event.ignore()
            return
        self._set_drop_position(event.position().y() >= self.height() / 2)
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragLeaveEvent(self, event):
        self._set_drop_position(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        source_index = self._drag_source_index(event.mimeData())
        if source_index is None:
            self._set_drop_position(None)
            event.ignore()
            return

        target_index = _resolve_api_slot_drop_target(
            source_index,
            self._slot_index,
            drop_after=bool(self._drop_after),
            slot_count=self._slot_count,
        )
        self._set_drop_position(None)
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        if target_index != source_index:
            self.reorder_requested.emit(source_index, target_index)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._drop_after is None:
            return
        painter = QPainter(self)
        pen = QPen(self.palette().highlight().color(), 3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        y = self.height() - 2 if self._drop_after else 2
        painter.drawLine(12, y, max(12, self.width() - 12), y)


def _build_api_rotation_reorder_updates(
    current_values: dict,
    slot_keys: tuple[str, ...],
    source_index: int,
    target_index: int,
    slot_count: int,
) -> dict[str, str]:
    """Build one atomic env update that moves a complete Key/Model/Base slot."""
    slot_count = max(1, int(slot_count))
    source_index = max(1, min(int(source_index), slot_count))
    target_index = max(1, min(int(target_index), slot_count))
    if source_index == target_index:
        return {}

    ordered_values = [
        tuple(
            str(current_values.get(get_indexed_env_key(base_key, index), "") or "")
            for base_key in slot_keys
        )
        for index in range(1, slot_count + 1)
    ]
    moved_values = ordered_values.pop(source_index - 1)
    ordered_values.insert(target_index - 1, moved_values)

    updates: dict[str, str] = {}
    for index, values in enumerate(ordered_values, start=1):
        for base_key, value in zip(slot_keys, values):
            env_key = get_indexed_env_key(base_key, index)
            if env_key:
                updates[env_key] = value
    return updates


# ---------------------------------------------------------------------------
# AsyncService Future lifecycle management
# ---------------------------------------------------------------------------

def _is_managed_thread_running(self, kind: str) -> bool:
    """Compatibility name: return whether an API Future of this kind is active."""
    entry = getattr(self, "_active_api_tasks", {}).get(kind)
    return entry is not None


def _start_managed_api_task(self, kind: str, coro, progress, on_finished) -> bool:
    from services import get_async_service

    async_service = get_async_service()
    if async_service is None:
        coro.close()
        progress.close()
        on_finished(None, RuntimeError("AsyncService is unavailable"))
        return False

    future = async_service.submit_task(coro)
    if future is None:
        progress.close()
        on_finished(None, RuntimeError("AsyncService rejected the task"))
        return False

    tasks = getattr(self, "_active_api_tasks", None)
    if tasks is None:
        tasks = {}
        self._active_api_tasks = tasks
    tasks[kind] = (future, progress, on_finished)
    progress.rejected.connect(future.cancel)

    def notify_gui(done_future, task_kind=kind):
        try:
            self.api_task_finished.emit(task_kind, done_future)
        except RuntimeError:
            pass

    future.add_done_callback(notify_gui)
    return True


def on_api_task_future_finished(self, kind: str, future) -> None:
    tasks = getattr(self, "_active_api_tasks", {})
    entry = tasks.get(kind)
    if entry is None or entry[0] is not future:
        return
    tasks.pop(kind, None)
    _, progress, on_finished = entry
    progress.close()
    if future.cancelled() or progress.wasCanceled():
        return
    try:
        result, error = future.result(), None
    except Exception as exc:
        result, error = None, exc
    try:
        on_finished(result, error)
    except Exception:
        logger.exception("Failed to handle background API task result: %s", kind)


def shutdown_background_threads(self, timeout_ms: int = 3000) -> None:
    """Cancel only this page's API Futures; AsyncService owns the worker thread."""
    _ = timeout_ms  # Retained for closeEvent compatibility.
    tasks = getattr(self, "_active_api_tasks", {})
    entries = list(tasks.values())
    tasks.clear()
    for future, progress, _on_finished in entries:
        future.cancel()
        progress.close()


class QLineEdit(FluentLineEdit):
    """Fluent LineEdit with the PyQt constructor forms used by env editors."""

    def __init__(self, text: str | QWidget | None = "", parent: QWidget | None = None):
        if isinstance(text, QWidget) and parent is None:
            parent = text
            text = ""
        super().__init__(parent)
        if text:
            self.setText(str(text))

    def addAction(self, action, position=FluentLineEdit.ActionPosition.TrailingPosition):
        if isinstance(action, QIcon):
            action = QAction(action, "", self)
        super().addAction(action, position)
        return action


def _get_env_widget_value(widget) -> str:
    if hasattr(widget, "currentData"):
        value = widget.currentData()
        if value is not None:
            return str(value)
        if hasattr(widget, "currentText"):
            return str(widget.currentText())
    if hasattr(widget, "text"):
        return str(widget.text())
    return ""


def _set_env_widget_value(widget, value: str) -> None:
    value = "" if value is None else str(value)
    if hasattr(widget, "findData") and hasattr(widget, "setCurrentIndex"):
        index = widget.findData(value)
        if index < 0 and hasattr(widget, "findText"):
            index = widget.findText(value)
        if index >= 0:
            widget.setCurrentIndex(index)
        return
    if hasattr(widget, "setText"):
        widget.setText(value)


def _display_env_label(self, key: str, index: int | None = None, *, include_index: bool = True) -> str:
    labels_map = self.controller.get_display_mapping("labels") or {}
    display_key = key
    label_text = labels_map.get(key)
    if not label_text:
        for prefix in ["OCR_", "COLOR_", "RENDER_"]:
            if key.startswith(prefix):
                display_key = key[len(prefix):]
                break
        label_text = labels_map.get(display_key, display_key)
    if include_index and index and index > 1:
        return f"{label_text} #{index}"
    return label_text


def _is_secret_env_key(key: str) -> bool:
    normalized_key = str(key or "").upper()
    return "API_KEY" in normalized_key or "AUTH_KEY" in normalized_key or "TOKEN" in normalized_key


def _make_secret_visibility_icon(hidden: bool):
    filename = "eye_off.svg" if hidden else "eye.svg"
    return themed_fluent_svg_icon(filename)


def _create_env_line_edit(self, key: str, value: str):
    widget = QLineEdit(str(value) if value else "")
    widget.setPlaceholderText(self._get_env_default_placeholder(key))
    if not _is_secret_env_key(key):
        return widget, widget

    widget.setEchoMode(QLineEdit.EchoMode.Password)
    show_icon = _make_secret_visibility_icon(hidden=True)
    hide_icon = _make_secret_visibility_icon(hidden=False)
    toggle_action = widget.addAction(show_icon, QLineEdit.ActionPosition.TrailingPosition)
    toggle_action.setToolTip(self._t("Show Secret"))

    def toggle_secret_visibility():
        if widget.echoMode() == QLineEdit.EchoMode.Normal:
            widget.setEchoMode(QLineEdit.EchoMode.Password)
            toggle_action.setIcon(show_icon)
            toggle_action.setToolTip(self._t("Show Secret"))
        else:
            widget.setEchoMode(QLineEdit.EchoMode.Normal)
            toggle_action.setIcon(hide_icon)
            toggle_action.setToolTip(self._t("Hide Secret"))

    toggle_action.triggered.connect(toggle_secret_visibility)
    return widget, widget


def _add_env_action_button(self, layout, row: int, env_key: str, action_key: str) -> None:
    if _is_secret_env_key(action_key):
        test_button = PushButton(self._t("Test"))
        test_button.setFixedWidth(60)
        test_button.clicked.connect(partial(self._on_test_api_clicked, env_key))
        layout.addWidget(test_button, row, 2)
    elif "MODEL" in action_key:
        get_models_button = PushButton(self._t("Get Models"))
        get_models_button.setFixedWidth(100)
        get_models_button.clicked.connect(partial(self._on_get_models_clicked, env_key))
        layout.addWidget(get_models_button, row, 2)


def create_env_widgets(self, keys: list, current_values: dict):
    """为给定的键创建标签和输入框。"""
    from PyQt6.QtWidgets import QGridLayout

    is_grid_layout = isinstance(self.env_layout, QGridLayout)
    row = self.env_layout.rowCount() if is_grid_layout else 0
    for key in keys:
        value = current_values.get(key, "")

        label_text = _display_env_label(self, key)
        label = BodyLabel(f"{label_text}:")
        widget, display_widget = _create_env_line_edit(self, key, value)
        widget.textChanged.connect(partial(self._debounced_save_env_var, key))
        widget.editingFinished.connect(partial(self._flush_env_var_immediately, key))

        if is_grid_layout:
            self.env_layout.addWidget(label, row, 0, Qt.AlignmentFlag.AlignLeft)
            self.env_layout.addWidget(display_widget, row, 1)
            _add_env_action_button(self, self.env_layout, row, key, key)
            row += 1
        else:
            self.env_layout.addRow(label, display_widget)
        self.env_widgets[key] = (label, widget)


def create_api_rotation_widgets(
    self,
    *,
    api_key_env: str,
    model_env: str,
    api_base_env: str,
    current_values: dict,
):
    """Create a provider API rotation editor backed by .env keys."""
    if not hasattr(self, "env_layout"):
        return

    layout = self.env_layout
    slot_keys = (api_key_env, model_env, api_base_env)
    slot_count = get_rotation_slot_count(
        current_values,
        slot_keys,
        default=1,
        maximum=API_ROTATION_UI_MAX_SLOTS,
    )
    strategy_key = get_strategy_env_key(api_key_env)
    row = layout.rowCount()

    if strategy_key:
        strategy_label = BodyLabel(self._t("API rotation strategy:"))
        strategy_combo = QComboBox()
        for value in ROTATION_STRATEGIES:
            strategy_combo.addItem(self._t(f"api_rotation_strategy_{value}"), value)
        current_strategy = normalize_rotation_strategy(current_values.get(strategy_key, ""))
        current_index = strategy_combo.findData(current_strategy)
        if current_index >= 0:
            strategy_combo.setCurrentIndex(current_index)
        strategy_combo.currentIndexChanged.connect(
            lambda _idx, key=strategy_key, combo=strategy_combo: self.env_var_changed.emit(
                key,
                _get_env_widget_value(combo),
            )
        )
        layout.addWidget(strategy_label, row, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(strategy_combo, row, 1)
        self.env_widgets[strategy_key] = (strategy_label, strategy_combo)
        row += 1

    def add_slot(index: int):
        nonlocal row

        slot_card = _ApiRotationSlotCard(api_key_env, index, slot_count)

        slot_card_layout = QVBoxLayout(slot_card)
        slot_card_layout.setContentsMargins(12, 10, 12, 12)
        slot_card_layout.setSpacing(10)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(8)

        drag_handle = _ApiSlotDragHandle(slot_card)
        drag_handle.setToolTip(self._t("Drag to reorder API slots"))
        drag_handle.setAccessibleName(self._t("Drag to reorder API slots"))
        drag_handle.drag_requested.connect(slot_card.start_drag)
        slot_card.reorder_requested.connect(
            lambda source_index, target_index, keys=slot_keys: _reorder_api_rotation_slot(
                self,
                keys,
                source_index,
                target_index,
            )
        )

        slot_badge = CaptionLabel(f"{index:02d}")
        slot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        slot_badge.setFixedSize(28, 22)

        slot_label = StrongBodyLabel(self._t("API slot {index}", index="").strip())
        delete_button = ToolButton()
        delete_button.setIcon(FIF.REMOVE)
        delete_button.setToolTip(self._t("Delete"))
        delete_button.setFixedSize(32, 32)
        delete_button.clicked.connect(
            lambda _checked=False, slot_index=index: _delete_api_rotation_slot(
                self,
                slot_keys,
                slot_index,
            )
        )

        header_layout.addWidget(drag_handle)
        header_layout.addWidget(slot_badge)
        header_layout.addWidget(slot_label)
        header_layout.addWidget(HorizontalSeparator(), 1)
        header_layout.addWidget(delete_button)
        slot_card_layout.addLayout(header_layout)

        slot_grid = QGridLayout()
        slot_grid.setColumnStretch(1, 1)
        slot_grid.setColumnStretch(2, 0)
        slot_grid.setHorizontalSpacing(12)
        slot_grid.setVerticalSpacing(10)
        slot_grid.setContentsMargins(0, 0, 0, 0)
        slot_card_layout.addLayout(slot_grid)

        slot_row = 0

        for base_key in (api_key_env, model_env, api_base_env):
            key = get_indexed_env_key(base_key, index)
            if not key:
                continue
            value = current_values.get(key, "")
            label = BodyLabel(f"{_display_env_label(self, base_key, index, include_index=False)}:")
            widget, display_widget = _create_env_line_edit(self, base_key, value)
            widget.textChanged.connect(partial(self._debounced_save_env_var, key))
            widget.editingFinished.connect(partial(self._flush_env_var_immediately, key))
            slot_grid.addWidget(label, slot_row, 0, Qt.AlignmentFlag.AlignLeft)
            slot_grid.addWidget(display_widget, slot_row, 1)
            _add_env_action_button(self, slot_grid, slot_row, key, base_key)
            self.env_widgets[key] = (label, widget)
            slot_row += 1

        _add_api_slot_status_notice(
            self,
            slot_card_layout,
            _build_slot_status_endpoint(self, api_key_env, index),
        )

        layout.addWidget(slot_card, row, 0, 1, 3)
        row += 1

    for slot_index in range(1, slot_count + 1):
        add_slot(slot_index)

    add_button = PushButton(self._t("+ Add API slot"))

    def add_next_slot():
        next_index = slot_count + 1
        if next_index > API_ROTATION_UI_MAX_SLOTS:
            add_button.hide()
            return

        flush_all_pending_env_vars(self)
        for base_key in slot_keys:
            key = get_indexed_env_key(base_key, next_index)
            if key:
                self.controller.config_service.save_env_var(key, "")

        self._env_api_groups_signature = None
        self._refresh_env_api_groups(force=True)
        self._refresh_api_feature_selectors()

    if slot_count < API_ROTATION_UI_MAX_SLOTS:
        add_button.clicked.connect(add_next_slot)
        layout.addWidget(add_button, row, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
        row += 1


def _reorder_api_rotation_slot(
    self,
    slot_keys: tuple[str, str, str],
    source_index: int,
    target_index: int,
):
    """Persist a dragged card order by reindexing complete API slot values."""
    flush_all_pending_env_vars(self)

    config_service = self.controller.config_service
    current_values = config_service.load_env_vars()
    slot_count = get_rotation_slot_count(
        current_values,
        slot_keys,
        default=1,
        maximum=API_ROTATION_UI_MAX_SLOTS,
    )
    updates = _build_api_rotation_reorder_updates(
        current_values,
        slot_keys,
        source_index,
        target_index,
        slot_count,
    )
    if not updates:
        return
    if not config_service.save_env_vars(updates):
        logger.error(
            "Failed to reorder API slots from %s to %s",
            source_index,
            target_index,
        )
        return

    self._env_api_groups_signature = None
    self._refresh_env_api_groups(force=True)
    self._refresh_api_feature_selectors()


def _delete_api_rotation_slot(self, slot_keys: tuple[str, str, str], slot_index: int):
    """Delete an API slot and compact later slots so cards stay consecutive."""
    flush_all_pending_env_vars(self)

    config_service = self.controller.config_service
    current_values = config_service.load_env_vars()
    slot_count = get_rotation_slot_count(
        current_values,
        slot_keys,
        default=1,
        maximum=API_ROTATION_UI_MAX_SLOTS,
    )
    slot_index = max(1, min(int(slot_index), slot_count))

    for index in range(slot_index, slot_count):
        for base_key in slot_keys:
            target_key = get_indexed_env_key(base_key, index)
            source_key = get_indexed_env_key(base_key, index + 1)
            if not target_key or not source_key:
                continue
            source_value = str(current_values.get(source_key, "") or "")
            if source_value:
                config_service.save_env_var(target_key, source_value)
            else:
                config_service.delete_env_vars([target_key])

    delete_keys = [
        key
        for base_key in slot_keys
        for key in [get_indexed_env_key(base_key, slot_count)]
        if key
    ]
    if delete_keys:
        config_service.delete_env_vars(delete_keys)

    self._env_api_groups_signature = None
    self._refresh_env_api_groups(force=True)
    self._refresh_api_feature_selectors()


def _build_slot_status_endpoint(self, api_key_env: str, slot_index: int) -> APIEndpoint | None:
    env_key = get_indexed_env_key(api_key_env, slot_index)
    if not env_key:
        return None
    translator_key = _get_current_translator_key(self)
    test_target, api_key, api_base, model = _resolve_api_context(self, env_key, translator_key)
    if not _is_test_item_configured(test_target, api_key, api_base):
        return None
    return _build_test_status_endpoint(self, env_key, test_target, api_key, api_base, model)


def _restore_api_slot_status(self, endpoint: APIEndpoint) -> None:
    clear_api_status(endpoint)
    self._env_api_groups_signature = None
    self._refresh_env_api_groups(force=True)


def _refresh_api_groups_after_dialog(self) -> None:
    self._env_api_groups_signature = None
    QTimer.singleShot(0, lambda: self._refresh_env_api_groups(force=True))


def refresh_api_slot_status_styles(self) -> None:
    """主题切换后按各状态条自带的 state 重算样式（_api_slot_status_style 每次取当前主题色）。"""
    alive = []
    for widget in getattr(self, "_api_slot_status_widgets", []):
        try:
            state = str(widget.property("apiSlotState") or "")
            widget.setStyleSheet(_api_slot_status_style(state))
        except RuntimeError:
            continue
        alive.append(widget)
    self._api_slot_status_widgets = alive


def _api_slot_status_style(state: str) -> str:
    dark = isDarkTheme()
    if state == "cooldown":
        bg = "rgba(245, 158, 11, 0.18)" if dark else "rgba(245, 158, 11, 0.12)"
        border = "#f59e0b"
        text = "#fde68a" if dark else "#92400e"
        hover = "rgba(245, 158, 11, 0.28)" if dark else "rgba(245, 158, 11, 0.20)"
    else:
        bg = "rgba(239, 68, 68, 0.18)" if dark else "rgba(239, 68, 68, 0.10)"
        border = "#ef4444"
        text = "#fecaca" if dark else "#991b1b"
        hover = "rgba(239, 68, 68, 0.28)" if dark else "rgba(239, 68, 68, 0.18)"
    return f"""
        #apiSlotStatusNotice {{
            background-color: {bg};
            border: 1px solid {border};
            border-radius: 6px;
        }}
        #apiSlotStatusLabel {{
            color: {text};
            font-weight: 600;
        }}
        #apiSlotRestoreButton {{
            color: {text};
            background-color: transparent;
            border: 1px solid {border};
            border-radius: 6px;
        }}
        #apiSlotRestoreButton:hover {{
            background-color: {hover};
        }}
    """


def _add_api_slot_status_notice(self, slot_card_layout, endpoint: APIEndpoint | None) -> None:
    if endpoint is None or not is_endpoint_unavailable(endpoint):
        return

    status = get_api_status(endpoint) or {}
    state = str(status.get("state") or "").lower()
    marker_key = "API slot cooldown marker" if state == "cooldown" else "API slot unavailable marker"

    status_widget = QWidget()
    status_widget.setObjectName("apiSlotStatusNotice")
    status_widget.setProperty("apiSlotState", state)
    status_widget.setStyleSheet(_api_slot_status_style(state))
    if not hasattr(self, "_api_slot_status_widgets"):
        self._api_slot_status_widgets = []
    self._api_slot_status_widgets.append(status_widget)

    status_layout = QHBoxLayout(status_widget)
    status_layout.setContentsMargins(10, 6, 8, 6)
    status_layout.setSpacing(8)

    status_label = CaptionLabel(self._t(marker_key))
    status_label.setObjectName("apiSlotStatusLabel")
    status_label.setWordWrap(True)
    restore_button = ToolButton()
    restore_button.setObjectName("apiSlotRestoreButton")
    restore_button.setIcon(FIF.SYNC)
    restore_button.setToolTip(self._t("Restore API channel"))
    restore_button.setFixedSize(30, 30)
    restore_button.clicked.connect(
        lambda _checked=False, api_endpoint=endpoint: _restore_api_slot_status(
            self,
            api_endpoint,
        )
    )

    status_layout.addWidget(status_label, 1)
    status_layout.addWidget(restore_button)
    slot_card_layout.insertWidget(1, status_widget)


def get_env_default_placeholder(self, key: str) -> str:
    """返回环境变量输入框应显示的默认占位符。"""
    key_placeholder = self._t("placeholder_paste_key")
    token_placeholder = self._t("placeholder_paste_token")
    normalized_key = key.upper()
    slot_match = re.match(r"^(.+_(?:API_KEY|AUTH_KEY|TOKEN|API_BASE|BASE|MODEL))_\d+$", normalized_key)
    if slot_match:
        normalized_key = slot_match.group(1)

    default_placeholders = {
        "OCR_OPENAI_API_BASE": "https://api.openai.com/v1",
        "OCR_OPENAI_MODEL": "gpt-4o",
        "OCR_GEMINI_API_BASE": "https://generativelanguage.googleapis.com",
        "OCR_GEMINI_MODEL": "gemini-1.5-flash",
        "COLOR_OPENAI_API_BASE": "https://api.openai.com/v1",
        "COLOR_OPENAI_MODEL": "gpt-image-1",
        "COLOR_GEMINI_API_BASE": "https://generativelanguage.googleapis.com",
        "COLOR_GEMINI_MODEL": "gemini-2.0-flash-preview-image-generation",
        "RENDER_OPENAI_API_BASE": "https://api.openai.com/v1",
        "RENDER_OPENAI_MODEL": "gpt-image-1",
        "RENDER_GEMINI_API_BASE": "https://generativelanguage.googleapis.com",
        "RENDER_GEMINI_MODEL": "gemini-2.0-flash-preview-image-generation",
        "OPENAI_API_BASE": "https://api.openai.com/v1",
        "CUSTOM_OPENAI_API_BASE": "https://api.openai.com/v1",
        "GEMINI_API_BASE": "https://generativelanguage.googleapis.com",
        "SAKURA_API_BASE": "http://127.0.0.1:8080/v1",
        "SAKURA_DICT_PATH": "./dict/sakura_dict.txt",
        "OPENAI_MODEL": "gpt-4o",
        "CUSTOM_OPENAI_MODEL": "qwen2.5:7b",
        "GEMINI_MODEL": "gemini-1.5-flash-002",
        "GROQ_MODEL": "mixtral-8x7b-32768",
        "DEEPSEEK_MODEL": "deepseek-chat",
        "OPENAI_API_KEY": key_placeholder,
        "CUSTOM_OPENAI_API_KEY": key_placeholder,
        "GEMINI_API_KEY": key_placeholder,
        "GROQ_API_KEY": key_placeholder,
        "DEEPSEEK_API_KEY": key_placeholder,
        "DEEPL_AUTH_KEY": key_placeholder,
        "CAIYUN_TOKEN": token_placeholder,
    }
    for spec in list_search_provider_specs():
        if spec.api_key_env:
            default_placeholders[spec.api_key_env] = key_placeholder
        if spec.api_base_env:
            placeholder_key = f"placeholder_{spec.name}_api_base"
            translated_placeholder = self._t(placeholder_key)
            if translated_placeholder and translated_placeholder != placeholder_key:
                default_placeholders[spec.api_base_env] = translated_placeholder
            else:
                default_placeholders[spec.api_base_env] = spec.default_api_base
    exact_placeholder = default_placeholders.get(normalized_key)
    if exact_placeholder is not None:
        return exact_placeholder

    for prefix in ("OCR_", "COLOR_", "RENDER_"):
        if normalized_key.startswith(prefix):
            normalized_key = normalized_key[len(prefix):]
            break

    return default_placeholders.get(normalized_key, "")


def debounced_save_env_var(self, key: str, text: str):
    """立即更新内存；ConfigService 统一负责 250ms 合并落盘。"""
    self.env_var_changed.emit(key, text)


def flush_env_var_immediately(self, key: str):
    """兼容既有 editingFinished 接线；值已在 textChanged 时提交内存。"""


def flush_all_pending_env_vars(self, wait: bool = True):
    """先提交当前控件值，再按需等待 ConfigService 原子落盘。"""
    config_service = getattr(self.controller, "config_service", None)
    save_many = getattr(config_service, "save_env_vars", None)
    if callable(save_many):
        visible_values = {
            key: _get_env_widget_value(widget)
            for key, (_label, widget) in getattr(self, "env_widgets", {}).items()
        }
        if visible_values:
            save_many(visible_values)
    flush = getattr(config_service, "flush_pending_writes", None)
    if wait and callable(flush):
        flush()


API_FEATURE_SELECTOR_SPECS = [
    ("env_translation_feature_label", "env_translation_feature_combo", "label_translator", "translator.translator", "translator"),
    ("env_ocr_feature_label", "env_ocr_feature_combo", "label_ocr", "ocr.ocr", "ocr"),
    ("env_color_feature_label", "env_color_feature_combo", "label_colorizer", "colorizer.colorizer", "colorizer"),
    ("env_render_feature_label", "env_render_feature_combo", "label_renderer", "render.renderer", "renderer"),
    ("env_search_feature_label", "env_search_feature_combo", "label_term_search_provider", "translator.term_search_provider", "term_search_provider"),
]
API_FEATURE_SELECTOR_BY_SECTION = {
    "translation": API_FEATURE_SELECTOR_SPECS[0],
    "ocr": API_FEATURE_SELECTOR_SPECS[1],
    "color": API_FEATURE_SELECTOR_SPECS[2],
    "render": API_FEATURE_SELECTOR_SPECS[3],
    "search": API_FEATURE_SELECTOR_SPECS[4],
}


def _normalize_config_value(value) -> str:
    return str(getattr(value, "value", value) or "").strip()


def _resolve_config_value(config, full_key: str):
    current = config
    for part in str(full_key or "").split("."):
        current = getattr(current, part, None)
        if current is None:
            return ""
    return _normalize_config_value(current)


def _populate_api_feature_selector(self, label, combo, label_key: str, setting_key: str, options_key: str):
    config = self.controller.config_service.get_config()
    label.setText(f"{self._t(label_key)}:")
    current_value = _resolve_config_value(config, setting_key)
    options = self.controller.get_options_for_key(options_key) or []
    display_map = self.controller.get_display_mapping(options_key) or {}

    combo.blockSignals(True)
    try:
        combo.clear()
        for option in options:
            combo.addItem(display_map.get(option, option), option)
        index = combo.findData(current_value)
        if index >= 0:
            combo.setCurrentIndex(index)
    finally:
        combo.blockSignals(False)


def _populate_search_enabled_switch(self):
    label = getattr(self, "env_search_enabled_label", None)
    switch = getattr(self, "env_search_enabled_switch", None)
    if label is not None:
        label.setText(f"{self._t('label_term_search_enabled')}:")
    if switch is not None:
        config = self.controller.config_service.get_config()
        enabled = bool(getattr(getattr(config, "translator", None), "term_search_enabled", False))
        switch.setCheckedSilently(enabled)


def on_api_search_enabled_changed(self, checked: bool):
    """Handle term search enable toggle inside API Management search tab."""
    self.setting_changed.emit("translator.term_search_enabled", bool(checked))
    _schedule_api_feature_refresh(self)


def create_api_feature_selector_row(self, section_key: str):
    """Create the feature selector row inside an API Management tab form."""
    spec = API_FEATURE_SELECTOR_BY_SECTION.get(section_key)
    if not spec or not hasattr(self, "env_layout"):
        return
    label_attr, combo_attr, label_key, setting_key, options_key = spec
    row = self.env_layout.rowCount()

    if section_key == "search":
        enabled_label = BodyLabel(f"{self._t('label_term_search_enabled')}:")
        enabled_switch = ToggleSwitch()
        enabled_switch.checkedChanged.connect(
            lambda checked, view=self: on_api_search_enabled_changed(view, bool(checked))
        )
        self.env_search_enabled_label = enabled_label
        self.env_search_enabled_switch = enabled_switch
        self.env_layout.addWidget(enabled_label, row, 0, Qt.AlignmentFlag.AlignLeft)
        self.env_layout.addWidget(enabled_switch, row, 1, Qt.AlignmentFlag.AlignLeft)
        _populate_search_enabled_switch(self)
        row = self.env_layout.rowCount()

    label = BodyLabel(f"{self._t(label_key)}:")
    combo = QComboBox()
    combo.setMinimumWidth(260)
    combo._api_feature_setting_key = setting_key
    combo._api_feature_options_key = options_key
    combo.currentIndexChanged.connect(lambda _idx, widget=combo: self._on_api_feature_combo_changed(widget))

    test_button = PushButton(self._t("Test Current Tab"))
    test_button.clicked.connect(lambda _checked=False, key=section_key: self._on_test_current_api_section_clicked(key))

    setattr(self, label_attr, label)
    setattr(self, combo_attr, combo)
    self.env_layout.addWidget(label, row, 0, Qt.AlignmentFlag.AlignLeft)
    self.env_layout.addWidget(combo, row, 1)
    self.env_layout.addWidget(test_button, row, 2)
    _populate_api_feature_selector(self, label, combo, label_key, setting_key, options_key)


def refresh_api_feature_selectors(self):
    """Refresh API Management page feature selectors from the current config."""
    _populate_search_enabled_switch(self)
    for label_attr, combo_attr, label_key, setting_key, options_key in API_FEATURE_SELECTOR_SPECS:
        label = getattr(self, label_attr, None)
        combo = getattr(self, combo_attr, None)
        if label is None or combo is None:
            continue
        _populate_api_feature_selector(self, label, combo, label_key, setting_key, options_key)


def on_api_feature_combo_changed(self, combo):
    """Handle feature selector changes inside API Management tabs."""
    if combo is None:
        return
    setting_key = getattr(combo, "_api_feature_setting_key", None)
    value = combo.currentData()
    if not setting_key or value is None:
        return
    self.setting_changed.emit(str(setting_key), str(value))
    _schedule_api_feature_refresh(self)


def _schedule_api_feature_refresh(self) -> None:
    """合并 API 分组 + 功能选择器刷新为一个可重启的去抖定时器。"""
    timer = getattr(self, "_api_feature_refresh_timer", None)
    if timer is None:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(120)

        def _do_refresh():
            self._refresh_env_api_groups()
            refresh_api_feature_selectors(self)

        timer.timeout.connect(_do_refresh)
        self._api_feature_refresh_timer = timer
    timer.start()


def _detect_test_target(env_key: str, translator_key: str) -> str:
    scope, provider, _ = _split_env_key(env_key)

    scoped_targets = {
        ("OCR_", "OPENAI"): "openai_ocr",
        ("OCR_", "GEMINI"): "gemini_ocr",
        ("COLOR_", "OPENAI"): "openai_colorizer",
        ("COLOR_", "GEMINI"): "gemini_colorizer",
        ("RENDER_", "OPENAI"): "openai_renderer",
        ("RENDER_", "GEMINI"): "gemini_renderer",
    }
    target = scoped_targets.get((scope, provider))
    if target:
        return target

    provider_targets = {
        "OPENAI": "openai",
        "CUSTOM_OPENAI": "custom_openai",
        "DEEPSEEK": "deepseek",
        "GROQ": "groq",
        "GEMINI": "gemini",
        "SAKURA": "sakura",
    }
    target = provider_targets.get(provider)
    if target:
        return target

    search_spec = get_search_provider_by_env_prefix(provider)
    if search_spec is not None:
        return search_spec.name

    normalized_translator_key = (translator_key or "").strip().lower()
    return normalized_translator_key or "openai"


def _get_api_address_example(api_type: str) -> str:
    normalized = (api_type or "").lower()
    if "gemini" in normalized:
        return "https://generativelanguage.googleapis.com"
    if "deepseek" in normalized:
        return "https://api.deepseek.com"
    if "groq" in normalized:
        return "https://api.groq.com/openai/v1"
    if "sakura" in normalized:
        return "http://127.0.0.1:8080/v1"
    search_spec = get_search_provider_spec(normalized)
    if search_spec is not None and search_spec.default_api_base:
        return search_spec.default_api_base
    for spec in list_search_provider_specs():
        if spec.name in normalized and spec.default_api_base:
            return spec.default_api_base
    return "https://api.openai.com/v1"


def _wrap_error_text(message: str, width: int = 60) -> str:
    wrapped_lines: list[str] = []
    for line in str(message or "").splitlines():
        if not line:
            wrapped_lines.append("")
            continue
        wrapped_lines.extend(
            textwrap.wrap(
                line,
                width=width,
                break_long_words=True,
                break_on_hyphens=False,
            )
            or [""]
        )
    return "\n".join(wrapped_lines)


def _format_test_connection_error(self, api_type: str, message: str) -> str:
    raw_message = str(message or "").strip()
    analysis_message = raw_message
    for prefix in ("api connection failed:", "connection failed:"):
        if analysis_message.lower().startswith(prefix):
            analysis_message = analysis_message[len(prefix):].strip()
            break
    error_lower = analysis_message.lower()

    network_keywords = (
        "connection",
        "connect",
        "failed to connect",
        "could not connect to server",
        "cannot connect to host",
        "connection refused",
        "connection reset",
        "connection timed out",
        "network",
        "timeout",
        "timed out",
        "timed out after",
        "curl: (7)",
        "curl: (28)",
        "dns",
        "host",
        "hostname",
        "getaddrinfo",
        "name or service not known",
        "no address associated with hostname",
        "nodename nor servname provided",
        "failed to resolve",
        "temporary failure in name resolution",
    )

    service_keywords = (
        "502",
        "503",
        "504",
        "service unavailable",
        "server error",
        "bad gateway",
        "gateway timeout",
        "upstream",
        "overloaded",
        "distributor",
        "channel",
        "unavailable",
        "not available",
    )

    is_network_error = any(keyword in error_lower for keyword in network_keywords)
    is_service_error = any(keyword in error_lower for keyword in service_keywords)

    if is_network_error:
        friendly_message = self._t("api_test_error_network")
    elif is_service_error:
        friendly_message = self._t("api_test_error_service")
    else:
        friendly_message = self._t("api_test_error_config")

    friendly_message += "\n\n" + self._t(
        "api_test_error_address_example",
        address=_get_api_address_example(api_type),
    )
    if raw_message:
        friendly_message += "\n\n" + self._t(
            "api_test_error_raw",
            error=_wrap_error_text(raw_message),
        )

    return friendly_message


def _show_api_error_dialog(parent, title: str, heading: str, details: str) -> None:
    from PyQt6.QtWidgets import QMessageBox

    from ui.secondary_pages.themed_message_box import show_error_dialog

    show_error_dialog(parent, title, heading, details, icon=QMessageBox.Icon.Critical)


def _show_api_success_dialog(parent, title: str, heading: str, details: str) -> None:
    from PyQt6.QtWidgets import QMessageBox

    from ui.secondary_pages.themed_message_box import show_error_dialog

    show_error_dialog(parent, title, heading, details, icon=QMessageBox.Icon.Information)


def _split_env_key(env_key: str) -> tuple[str, str, str]:
    normalized_key = (env_key or "").upper()
    scope = ""
    for prefix in ("OCR_", "COLOR_", "RENDER_"):
        if normalized_key.startswith(prefix):
            scope = prefix
            normalized_key = normalized_key[len(prefix):]
            break

    for provider in ("CUSTOM_OPENAI", "OPENAI", "GEMINI", "DEEPSEEK", "GROQ", "SAKURA", *get_search_provider_env_prefixes()):
        provider_prefix = f"{provider}_"
        if normalized_key.startswith(provider_prefix):
            field = normalized_key[len(provider_prefix):]
            return scope, provider, field

    return scope, "", normalized_key


def _build_related_env_key(scope: str, provider: str, field: str) -> str | None:
    if not provider:
        return None
    return f"{scope}{provider}_{field}"


def _split_slot_field(field: str) -> tuple[str, int]:
    match = re.match(r"^(API_KEY|AUTH_KEY|TOKEN|API_BASE|BASE|MODEL)_(\d+)$", field or "")
    if not match:
        return field, 1
    try:
        return match.group(1), int(match.group(2))
    except ValueError:
        return match.group(1), 1


def _build_related_slot_env_key(scope: str, provider: str, field: str, slot_index: int) -> str | None:
    base_key = _build_related_env_key(scope, provider, field)
    return get_indexed_env_key(base_key, slot_index)


def _read_env_widget_value(self, env_key: str | None) -> str | None:
    if not env_key:
        return None
    pair = self.env_widgets.get(env_key)
    if pair:
        return _get_env_widget_value(pair[1]).strip() or None
    try:
        return str(self.controller.config_service.load_env_vars().get(env_key, "") or "").strip() or None
    except Exception:
        return None


def _read_env_candidates(self, *env_keys: str | None) -> str | None:
    for env_key in env_keys:
        value = _read_env_widget_value(self, env_key)
        if value:
            return value
    return None


def _resolve_api_context(self, env_key: str, translator_key: str) -> tuple[str, str | None, str | None, str | None]:
    test_target = _detect_test_target(env_key, translator_key)
    scope, provider, field = _split_env_key(env_key)
    base_field, slot_index = _split_slot_field(field)

    api_key = None
    if base_field in ("API_KEY", "AUTH_KEY", "TOKEN"):
        api_key = _read_env_candidates(
            self,
            env_key,
            _build_related_slot_env_key("", provider, "API_KEY", slot_index) if scope else None,
            _build_related_slot_env_key("", provider, "AUTH_KEY", slot_index) if scope else None,
            _build_related_slot_env_key("", provider, "TOKEN", slot_index) if scope else None,
        )
    else:
        api_key = _read_env_candidates(
            self,
            *[
                _build_related_slot_env_key(scope, provider, candidate_field, slot_index)
                for candidate_field in ("API_KEY", "AUTH_KEY", "TOKEN")
            ],
            *(
                [
                    _build_related_slot_env_key("", provider, candidate_field, slot_index)
                    for candidate_field in ("API_KEY", "AUTH_KEY", "TOKEN")
                ]
                if scope
                else []
            ),
        )

    api_base = _read_env_candidates(
        self,
        *[
            _build_related_slot_env_key(scope, provider, candidate_field, slot_index)
            for candidate_field in ("API_BASE", "BASE")
        ],
        *(
            [
                _build_related_slot_env_key("", provider, candidate_field, slot_index)
                for candidate_field in ("API_BASE", "BASE")
            ]
            if scope
            else []
        ),
    )

    model = _read_env_candidates(
        self,
        _build_related_slot_env_key(scope, provider, "MODEL", slot_index),
        _build_related_slot_env_key("", provider, "MODEL", slot_index) if scope else None,
    )
    return test_target, api_key, api_base, model


def _test_target_status_identity(test_target: str) -> tuple[str, str] | None:
    normalized = (test_target or "").strip().lower()
    target_map = {
        "openai": ("translator", "openai"),
        "openai_hq": ("translator", "openai"),
        "gemini": ("translator", "gemini"),
        "gemini_hq": ("translator", "gemini"),
        "openai_ocr": ("ocr", "openai"),
        "gemini_ocr": ("ocr", "gemini"),
        "openai_colorizer": ("colorizer", "openai"),
        "gemini_colorizer": ("colorizer", "gemini"),
        "openai_renderer": ("renderer", "openai"),
        "gemini_renderer": ("renderer", "gemini"),
    }
    if normalized in target_map:
        return target_map[normalized]
    search_spec = get_search_provider_spec(normalized)
    if search_spec is not None:
        return ("search", search_spec.name)
    return None


def _build_test_status_endpoint(
    self,
    env_key: str,
    test_target: str,
    api_key: str | None,
    api_base: str | None,
    model: str | None,
) -> APIEndpoint | None:
    identity = _test_target_status_identity(test_target)
    if not identity:
        return None

    feature, provider = identity
    _scope, _provider, field = _split_env_key(env_key)
    _base_field, slot_index = _split_slot_field(field)
    base_url = (api_base or _get_api_address_example(test_target)).rstrip("/")
    model_name = (model or "").strip()
    status_api_key = api_key
    if "openai" in (test_target or "").strip().lower():
        status_api_key = resolve_openai_compatible_api_key(api_key, base_url)
    status_key = make_endpoint_status_key(
        feature,
        provider,
        slot_index,
        base_url,
        model_name,
        api_key=status_api_key,
    )
    return APIEndpoint(
        feature=feature,
        provider=provider,
        slot=slot_index,
        api_key=status_api_key,
        base_url=base_url,
        model_name=model_name,
        status_key=status_key,
        label=f"{provider} #{slot_index}",
    )


def _is_test_item_configured(test_target: str, api_key: str | None, api_base: str | None) -> bool:
    if str(api_key or "").strip():
        return True
    normalized = (test_target or "").strip().lower()
    if "sakura" in normalized:
        return bool(str(api_base or "").strip())
    return "openai" in normalized and bool(resolve_openai_compatible_api_key("", api_base or ""))


def _get_current_translator_key(self) -> str:
    combo = getattr(self, "env_translation_feature_combo", None) or getattr(self, "translator_combo", None)
    if combo is not None:
        data = combo.currentData() if hasattr(combo, "currentData") else None
        if data:
            return str(data)
        display_map = self.controller.get_display_mapping("translator") or {}
        reverse_map = {v: k for k, v in display_map.items()}
        current_text = combo.currentText() if hasattr(combo, "currentText") else ""
        return reverse_map.get(current_text, str(current_text or "").lower())
    return _resolve_config_value(self.controller.config_service.get_config(), "translator.translator")


def _collect_api_test_items(self, section_key: str) -> list[dict]:
    section_scopes = {
        "translation": "",
        "ocr": "OCR_",
        "color": "COLOR_",
        "render": "RENDER_",
        "search": "",
    }
    expected_scope = section_scopes.get(section_key)
    translator_key = _get_current_translator_key(self)
    items: list[dict] = []
    seen: set[str] = set()

    if section_key == "translation" and (translator_key or "").strip().lower() == "sakura":
        api_base = _read_env_widget_value(self, "SAKURA_API_BASE")
        if _is_test_item_configured("sakura", None, api_base):
            items.append(
                {
                    "label": _display_env_label(self, "SAKURA_API_BASE"),
                    "test_target": "sakura",
                    "api_key": None,
                    "api_base": api_base,
                    "model": None,
                    "endpoint": None,
                }
            )

    for key in list(self.env_widgets.keys()):
        scope, provider, field = _split_env_key(key)
        base_field, slot_index = _split_slot_field(field)
        if base_field not in ("API_KEY", "AUTH_KEY", "TOKEN"):
            continue
        if scope != expected_scope:
            continue
        is_search_provider = get_search_provider_by_env_prefix(provider) is not None
        if is_search_provider != (section_key == "search"):
            continue

        test_target, api_key, api_base, model = _resolve_api_context(self, key, translator_key)
        if not _is_test_item_configured(test_target, api_key, api_base):
            continue
        status_endpoint = _build_test_status_endpoint(self, key, test_target, api_key, api_base, model)
        if status_endpoint is None:
            continue
        unique_key = f"{status_endpoint.feature}:{status_endpoint.provider}:{status_endpoint.slot}"
        if unique_key in seen:
            continue
        seen.add(unique_key)
        label_key = _build_related_env_key(scope, provider, base_field) or key
        items.append(
            {
                "label": _display_env_label(self, label_key, slot_index),
                "test_target": test_target,
                "api_key": api_key,
                "api_base": api_base,
                "model": model,
                "endpoint": status_endpoint,
            }
        )
    return items


def _collect_required_api_candidate_groups(self, section_key: str) -> dict[tuple[str, str], str]:
    section_scopes = {
        "translation": "",
        "ocr": "OCR_",
        "color": "COLOR_",
        "render": "RENDER_",
    }
    expected_scope = section_scopes.get(section_key)
    translator_key = _get_current_translator_key(self)
    groups: dict[tuple[str, str], str] = {}
    for key in list(self.env_widgets.keys()):
        scope, provider, field = _split_env_key(key)
        base_field, slot_index = _split_slot_field(field)
        if scope != expected_scope or base_field not in ("API_KEY", "AUTH_KEY", "TOKEN"):
            continue
        if get_search_provider_by_env_prefix(provider) is not None:
            continue
        identity = _test_target_status_identity(_detect_test_target(key, translator_key))
        if identity is None:
            continue
        label_key = _build_related_env_key(scope, provider, base_field) or key
        groups[identity] = _display_env_label(self, label_key, include_index=False)
    return groups


def validate_api_candidate_availability(self) -> bool:
    from PyQt6.QtWidgets import QMessageBox

    flush_all_pending_env_vars(self)
    if hasattr(self, "_refresh_env_api_groups"):
        self._refresh_env_api_groups(force=True)

    blocked: list[str] = []
    blocked_groups: list[tuple[str, str]] = []
    for section_key in ("translation", "ocr", "color", "render"):
        required_groups = _collect_required_api_candidate_groups(self, section_key)
        if not required_groups:
            continue

        grouped_endpoints: dict[tuple[str, str], list[APIEndpoint]] = {}
        for item in _collect_api_test_items(self, section_key):
            endpoint = item.get("endpoint")
            if endpoint is None:
                continue
            grouped_endpoints.setdefault((endpoint.feature, endpoint.provider), []).append(endpoint)

        for group_key, label in required_groups.items():
            endpoints = tuple(grouped_endpoints.get(group_key, []))
            if not endpoints or not iter_api_candidates(endpoints, "failover"):
                blocked.append(label)
                blocked_groups.append(group_key)

    if not blocked:
        return True

    details = "\n".join(f"- {label}" for label in dict.fromkeys(blocked))
    log_message = "; ".join(
        f"feature={feature}, provider={provider}"
        for feature, provider in dict.fromkeys(blocked_groups)
    )
    if hasattr(self.controller, "_ui_log"):
        self.controller._ui_log(f"No available API candidates; translation was not started: {log_message}", "WARNING")
    QMessageBox.warning(
        self._dialog_parent(),
        self._t("API candidate availability failed"),
        self._t("API candidate availability failed details", details=details),
    )
    return False


def _format_api_batch_result_text(self, results: list[dict]) -> str:
    lines = []
    for item in results:
        if item.get("success"):
            continue
        state_text = self._t("API test unavailable")
        lines.append(f"[{state_text}] {item.get('label') or item.get('test_target')}")
        message = str(item.get("message") or "").strip()
        if message:
            lines.append(_wrap_error_text(message, width=100))
        lines.append("")
    return "\n".join(lines).rstrip() or self._t("No unavailable API")


def _show_api_batch_test_results(self, results: list[dict]) -> None:
    from PyQt6.QtWidgets import QMessageBox

    from ui.secondary_pages.themed_message_box import show_error_dialog

    available = sum(1 for item in results if item.get("success"))
    unavailable = len(results) - available
    heading = self._t(
        "API batch test summary",
        total=len(results),
        available=available,
        unavailable=unavailable,
    )
    show_error_dialog(
        self._dialog_parent(),
        self._t("API Batch Test Results"),
        heading,
        _format_api_batch_result_text(self, results),
        icon=QMessageBox.Icon.Information if unavailable == 0 else QMessageBox.Icon.Warning,
    )


def _run_api_batch_test(self, items: list[dict]):
    import asyncio

    from ui.secondary_pages.themed_message_box import themed_information
    from ui.secondary_pages.themed_progress_dialog import create_progress_dialog

    if not items:
        themed_information(self._dialog_parent(), self._t("API Batch Test"), self._t("No API channels to test"))
        return

    if _is_managed_thread_running(self, "api_batch_test"):
        return

    concurrency = 3
    progress = create_progress_dialog(
        self._dialog_parent(),
        self._t("API Batch Test"),
        self._t("Testing API channels", count=len(items), concurrency=concurrency),
        self._t("Cancel"),
    )
    progress.show()

    async def run_all_tests():
        semaphore = asyncio.Semaphore(concurrency)

        async def run_one(item: dict) -> dict:
            async with semaphore:
                try:
                    success, message = await self.controller.test_api_connection_async(
                        item["test_target"],
                        item.get("api_key"),
                        item.get("api_base"),
                        item.get("model"),
                    )
                except Exception as exc:
                    success, message = False, str(exc)

                endpoint = item.get("endpoint")
                if endpoint is not None:
                    if success:
                        record_api_success(endpoint)
                    else:
                        record_api_failure(endpoint, Exception(str(message or "")))

                result = dict(item)
                result["success"] = success
                result["message"] = message
                return result

        return await asyncio.gather(*(run_one(item) for item in items))

    def on_finished(results, error):
        if error is not None:
            results = []
            for item in items:
                result = dict(item)
                result["success"] = False
                result["message"] = str(error)
                results.append(result)
        _show_api_batch_test_results(self, results)
        _refresh_api_groups_after_dialog(self)

    _start_managed_api_task(
        self,
        "api_batch_test",
        run_all_tests(),
        progress,
        on_finished,
    )


def on_test_current_api_section_clicked(self, section_key: str):
    flush_all_pending_env_vars(self)
    _run_api_batch_test(self, _collect_api_test_items(self, section_key))


def on_open_custom_api_params_file(self):
    """打开自定义 API 参数编辑器。"""
    from manga_translator.custom_api_params import (
        ensure_custom_api_params_file,
        get_custom_api_params_path,
    )

    try:
        config_path = ensure_custom_api_params_file(get_custom_api_params_path())
    except Exception as e:
        from PyQt6.QtWidgets import QMessageBox

        QMessageBox.warning(self._dialog_parent(), self._t("Error"), f"创建配置文件失败: {e}")
        return

    try:
        from ui.secondary_pages.custom_api_params_editor import (
            CustomApiParamsEditorDialog,
        )

        dialog = CustomApiParamsEditorDialog(config_path, t_func=self._t, parent=self._dialog_parent())
        dialog.exec()
    except Exception as e:
        from PyQt6.QtWidgets import QMessageBox

        QMessageBox.warning(self._dialog_parent(), self._t("Error"), f"打开编辑器失败: {e}")


def on_test_api_clicked(self, key: str):
    """测试API连接。"""
    flush_all_pending_env_vars(self)

    from ui.secondary_pages.themed_progress_dialog import create_progress_dialog

    if key not in self.env_widgets:
        return

    if _is_managed_thread_running(self, "api_test"):
        return

    translator_key = _get_current_translator_key(self)
    test_target, api_key, api_base, model = _resolve_api_context(self, key, translator_key)
    status_endpoint = _build_test_status_endpoint(self, key, test_target, api_key, api_base, model)

    progress = create_progress_dialog(
        self._dialog_parent(),
        self._t("Testing"),
        self._t("Testing API connection, please wait..."),
        self._t("Cancel"),
    )
    progress.show()

    def on_test_finished(result, error):
        if error is not None:
            success, message = False, str(error)
        else:
            success, message = result
        if status_endpoint is not None:
            if success:
                record_api_success(status_endpoint)
            else:
                record_api_failure(status_endpoint, Exception(str(message or "")))
        if success:
            success_details = _wrap_error_text(message) if message else self._t("API connection test successful!")
            _show_api_success_dialog(
                self._dialog_parent(),
                self._t("Success"),
                self._t("API connection test successful!"),
                success_details,
            )
        else:
            friendly_message = _format_test_connection_error(self, test_target, message)
            _show_api_error_dialog(
                self._dialog_parent(),
                self._t("Error"),
                self._t("API connection test failed"),
                friendly_message,
            )
        if status_endpoint is not None:
            _refresh_api_groups_after_dialog(self)

    _start_managed_api_task(
        self,
        "api_test",
        self.controller.test_api_connection_async(test_target, api_key, api_base, model),
        progress,
        on_test_finished,
    )


def on_get_models_clicked(self, key: str):
    """获取可用模型列表。"""
    flush_all_pending_env_vars(self)
    from PyQt6.QtWidgets import QMessageBox

    from ui.secondary_pages.model_selector_dialog import ModelSelectorDialog
    from ui.secondary_pages.themed_progress_dialog import create_progress_dialog

    if _is_managed_thread_running(self, "get_models"):
        return

    translator_key = _get_current_translator_key(self)
    model_api_type, api_key, api_base, _ = _resolve_api_context(self, key, translator_key)

    progress = create_progress_dialog(
        self._dialog_parent(),
        self._t("Get Models"),
        self._t("Fetching models, please wait..."),
        self._t("Cancel"),
    )
    progress.show()

    def on_get_models_finished(result, error):
        if error is not None:
            success, models, message = False, [], str(error)
        else:
            success, models, message = result
        if success:
            if models:
                selected_model, ok = ModelSelectorDialog.get_model(
                    models,
                    self._t("Select Model"),
                    self._t("Available models:"),
                    parent=self._dialog_parent(),
                    t_func=self._t,
                )
                if ok and selected_model and key in self.env_widgets:
                    _, widget = self.env_widgets[key]
                    widget.setText(selected_model)
                    self.env_var_changed.emit(key, selected_model)
            else:
                QMessageBox.warning(self._dialog_parent(), self._t("Warning"), self._t("No models available"))
        else:
            friendly_message = _format_test_connection_error(self, model_api_type, message)
            _show_api_error_dialog(
                self._dialog_parent(),
                self._t("Error"),
                self._t("Failed to get models"),
                friendly_message,
            )

    _start_managed_api_task(
        self,
        "get_models",
        self.controller.get_available_models_async(model_api_type, api_key, api_base),
        progress,
        on_get_models_finished,
    )


def refresh_preset_list(self):
    """刷新预设列表。"""
    if not hasattr(self, "preset_combo"):
        return

    current_text = self.preset_combo.currentText()
    current_index = self.preset_combo.currentIndex()

    pending_preset_change = None
    self.preset_combo.blockSignals(True)
    try:
        self.preset_combo.clear()

        presets = self.controller.get_presets_list()
        if not presets:
            self.controller.save_preset("默认", copy_current=False)
            presets = self.controller.get_presets_list()

        if presets:
            self.preset_combo.addItems(presets)

            if current_text and current_text in presets:
                self.preset_combo.setCurrentText(current_text)
            else:
                new_index = min(current_index, len(presets) - 1)
                self.preset_combo.setCurrentIndex(new_index)
                pending_preset_change = self.preset_combo.currentText()
    finally:
        self.preset_combo.blockSignals(False)
    if hasattr(self, "delete_preset_button"):
        self.delete_preset_button.setEnabled(
            self.preset_combo.currentText() not in ("", "默认")
        )


    if pending_preset_change is not None:
        self._on_preset_changed(pending_preset_change)


def on_add_preset_clicked(self):
    """添加新预设。"""
    from PyQt6.QtWidgets import QMessageBox

    from ui.secondary_pages.themed_text_input_dialog import themed_get_text

    preset_name, ok = themed_get_text(
        self._dialog_parent(),
        title=self._t("Add Preset"),
        label=self._t("Enter preset name:"),
        ok_text=self._t("OK"),
        cancel_text=self._t("Cancel"),
    )

    if ok and preset_name:
        preset_name = preset_name.strip()
        if not preset_name:
            QMessageBox.warning(self._dialog_parent(), self._t("Warning"), self._t("Preset name cannot be empty"))
            return

        existing_presets = self.controller.get_presets_list()
        if preset_name in existing_presets:
            reply = QMessageBox.question(
                self._dialog_parent(),
                self._t("Confirm"),
                self._t("Preset '{name}' already exists. Overwrite?", name=preset_name),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        success = self.controller.save_preset(preset_name, copy_current=False)
        if success:
            self._refresh_preset_list()
            self.preset_combo.setCurrentText(preset_name)
        else:
            QMessageBox.critical(self._dialog_parent(), self._t("Error"), self._t("Failed to create preset"))


def on_delete_preset_clicked(self):
    """删除选中的预设。"""
    from PyQt6.QtWidgets import QMessageBox

    preset_name = self.preset_combo.currentText()
    if not preset_name:
        QMessageBox.warning(self._dialog_parent(), self._t("Warning"), self._t("Please select a preset to delete"))
        return
    if preset_name == "默认":
        return


    reply = QMessageBox.question(
        self._dialog_parent(),
        self._t("Confirm"),
        self._t("Are you sure you want to delete preset '{name}'?", name=preset_name),
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
    )

    if reply == QMessageBox.StandardButton.Yes:
        success = self.controller.delete_preset(preset_name)
        if success:
            self._refresh_preset_list()
            QMessageBox.information(self._dialog_parent(), self._t("Success"), self._t("Preset deleted successfully"))
        else:
            QMessageBox.critical(self._dialog_parent(), self._t("Error"), self._t("Failed to delete preset"))


def on_preset_changed(self, new_preset_name: str):
    """切换预设时加载新预设。"""
    flush_all_pending_env_vars(self)
    if not new_preset_name:
        return

    old_preset_name = getattr(self, "_current_preset_name", "")
    if old_preset_name == new_preset_name:
        return

    if old_preset_name:
        existing_presets = self.controller.get_presets_list()
        if old_preset_name in existing_presets:
            self.controller.save_preset(old_preset_name, copy_current=True)

    success = self.controller.load_preset(new_preset_name)
    if success:
        self._current_preset_name = new_preset_name
        self.controller.config_service.set_current_preset(new_preset_name)

        current_env_values = self.config_service.load_env_vars()
        for key, (label, widget) in self.env_widgets.items():
            new_value = current_env_values.get(key, "")
            widget.blockSignals(True)
            try:
                _set_env_widget_value(widget, str(new_value) if new_value else "")
                if hasattr(widget, "setPlaceholderText"):
                    widget.setPlaceholderText(self._get_env_default_placeholder(key))
            finally:
                widget.blockSignals(False)
        self._refresh_env_api_groups()
        self._refresh_api_feature_selectors()


def update_output_path_display(self, path: str):
    """更新输出目录输入框显示。"""
    self.output_folder_input.setText(path)


def trigger_add_files(self):
    """触发添加文件对话框。"""
    last_dir = self.controller.get_last_open_dir()
    archive_patterns = "*.pdf *.epub *.cbz *.cbr *.zip"
    file_paths, _ = QFileDialog.getOpenFileNames(
        self._dialog_parent(),
        self._t("Add Files"),
        last_dir,
        f"All Supported Files ({IMAGE_FILE_DIALOG_PATTERNS} {archive_patterns});;"
        f"{IMAGE_FILE_DIALOG_FILTER};;"
        "PDF Files (*.pdf);;"
        "EPUB Files (*.epub);;"
        "Comic Book Archives (*.cbz *.cbr *.zip)",
    )
    if file_paths:
        self.controller.add_files(file_paths)
        new_dir = os.path.dirname(file_paths[0])
        self.controller.set_last_open_dir(new_dir)
