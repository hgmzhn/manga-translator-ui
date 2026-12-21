"""批量管理面板 —— 条件匹配 → 预览命中 → 批量写回。

作用范围跟随主页文件列表：``MainWindow`` 把 ``FileCatalogSnapshot`` 推进来，
面板只消费其中的 ``json_by_file``（图片路径 → ``_translations.json`` 路径），
不自己重扫磁盘。

预览是必经步骤，不提供"直接执行"。批量改写用户译文是不可逆操作，除了默认写前
备份，还必须让用户先看到命中列表并能逐条取消勾选。
"""

from __future__ import annotations

import os
from typing import Callable, Optional

from manga_translator.utils.path_manager import find_json_path
from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    PushButton,
    ScrollArea,
    SimpleCardWidget,
    StrongBodyLabel,
    TableView,
)
from qfluentwidgets import (
    FluentIcon as FIF,
)

from services import batch_edit_engine as engine
from services import batch_edit_schemes as scheme_store
from services import get_config_service, get_i18n_manager
from services.batch_edit_service import (
    CHANNEL_APPLY,
    CHANNEL_RESTORE,
    CHANNEL_SCAN,
    BatchEditService,
)
from services.file_list_data_service import FileCatalogSnapshot
from ui.secondary_pages.batch_edit_condition_widgets import (
    ConditionRow,
    ReplaceTextActionCard,
    RichTextActionCard,
    SetFieldsActionCard,
)
from ui.secondary_pages.themed_message_box import (
    show_error_dialog,
    themed_question,
    themed_warning,
)
from ui.secondary_pages.themed_progress_dialog import create_progress_dialog
from ui.secondary_pages.themed_text_input_dialog import themed_get_text
from ui.widgets.wheel_filter import TopLevelComboBox as ComboBox


class BatchMatchTableModel(QAbstractTableModel):
    """按需提供批量预览行，避免为每个单元格创建 Qt 对象。

    文件列表使用同样的 Model/View 边界：命中数据可以完整保留在 Python
    内存中，但只有可视区域会被 Qt 视图绘制。勾选状态采用默认值加例外行，
    因此全选/全不选不会逐行触发数万次 UI 更新。
    """

    COLUMN_COUNT = 6

    def __init__(self, headers: list[str], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._headers = list(headers)
        self._matches: list = []
        self._checked_default = True
        self._checked_exceptions: set[int] = set()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._matches)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else self.COLUMN_COUNT

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ):
        if (
            orientation == Qt.Orientation.Horizontal
            and role == int(Qt.ItemDataRole.DisplayRole)
            and 0 <= section < len(self._headers)
        ):
            return self._headers[section]
        return None

    @staticmethod
    def _values(item) -> tuple[str, ...]:
        return (
            "",
            str(item.image_name),
            str(item.region_index),
            str(item.before_text).replace("\n", "\\n"),
            str(item.after_text).replace("\n", "\\n"),
            str(item.summary),
        )

    def _is_checked(self, row: int) -> bool:
        if self._checked_default:
            return row not in self._checked_exceptions
        return row in self._checked_exceptions

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)):
        if not index.isValid() or not (0 <= index.row() < len(self._matches)):
            return None
        item = self._matches[index.row()]
        column = index.column()
        if column == 0 and role == int(Qt.ItemDataRole.CheckStateRole):
            return (
                Qt.CheckState.Checked
                if self._is_checked(index.row())
                else Qt.CheckState.Unchecked
            )
        if role == int(Qt.ItemDataRole.DisplayRole):
            return self._values(item)[column]
        if role == int(Qt.ItemDataRole.ToolTipRole):
            values = self._values(item)
            return str(item.json_path) if column == 1 else values[column]
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == 0:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(
        self, index: QModelIndex, value, role: int = int(Qt.ItemDataRole.EditRole)
    ) -> bool:
        if (
            not index.isValid()
            or index.column() != 0
            or role != int(Qt.ItemDataRole.CheckStateRole)
        ):
            return False
        checked = value == Qt.CheckState.Checked or value == 2
        row = index.row()
        if checked == self._checked_default:
            self._checked_exceptions.discard(row)
        else:
            self._checked_exceptions.add(row)
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        return True

    def set_headers(self, headers: list[str]) -> None:
        self._headers = list(headers)
        if self.COLUMN_COUNT:
            self.headerDataChanged.emit(
                Qt.Orientation.Horizontal, 0, self.COLUMN_COUNT - 1
            )

    def set_matches(self, matches: list) -> None:
        self.beginResetModel()
        # The scan result already owns a list. Reuse it instead of copying all
        # references a second time when a large preview is delivered.
        self._matches = matches if isinstance(matches, list) else list(matches)
        self._checked_default = True
        self._checked_exceptions.clear()
        self.endResetModel()

    def clear_matches(self) -> None:
        self.set_matches([])

    def set_all_checked(self, checked: bool) -> None:
        checked = bool(checked)
        if checked == self._checked_default and not self._checked_exceptions:
            return
        self._checked_default = checked
        self._checked_exceptions.clear()
        if self._matches:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._matches) - 1, 0),
                [Qt.ItemDataRole.CheckStateRole],
            )

    def selected_matches(self) -> list:
        if self._checked_default:
            return [
                item
                for row, item in enumerate(self._matches)
                if row not in self._checked_exceptions
            ]
        return [
            item
            for row, item in enumerate(self._matches)
            if row in self._checked_exceptions
        ]


class BatchEditPanel(CardWidget):
    """批量管理主面板。"""

    data_changed = pyqtSignal()
    _AUTOSAVE_DELAY_MS = 600

    COL_CHECK, COL_IMAGE, COL_REGION, COL_BEFORE, COL_AFTER, COL_SUMMARY = range(6)

    def __init__(self, t_func: Callable = None, parent=None):
        super().__init__(parent)
        self._t = t_func or (lambda value, **kwargs: value)
        self.config_service = get_config_service()
        self.i18n = get_i18n_manager()

        self._schemes: list[dict] = []
        self._current_index = -1
        self._loading = False
        self._json_by_file: dict[str, str] = {}
        self._json_by_file_source: object = None
        self._scope_count_cached: Optional[int] = None
        self._matches: list = []
        self._editor_image_getter: Optional[Callable[[], Optional[str]]] = None
        self._editor_reload: Optional[Callable[[str], None]] = None
        self._editor_has_unsaved: Optional[Callable[[], bool]] = None
        self._editor_edit_token: Optional[Callable[[], object]] = None
        self._editor_mark_conflict: Optional[Callable[[str], None]] = None
        self._editor_invalidate_prefetch: Optional[Callable[[], None]] = None
        self._confirmed_discard_by_run: dict[tuple[str, int], tuple[str, object]] = {}
        self._progress = None

        self._service = BatchEditService(self)
        self._service.scan_ready.connect(
            self._on_scan_ready, Qt.ConnectionType.QueuedConnection
        )
        self._service.apply_ready.connect(
            self._on_apply_ready, Qt.ConnectionType.QueuedConnection
        )
        self._service.restore_ready.connect(
            self._on_restore_ready, Qt.ConnectionType.QueuedConnection
        )
        self._service.cancelled.connect(
            self._on_operation_cancelled, Qt.ConnectionType.QueuedConnection
        )
        self._service.progress.connect(
            self._on_progress, Qt.ConnectionType.QueuedConnection
        )
        self._service.error.connect(self._on_error, Qt.ConnectionType.QueuedConnection)

        self._autosave = QTimer(self)
        self._autosave.setSingleShot(True)
        self._autosave.timeout.connect(self._save_current_scheme)

        self._condition_rows: list[ConditionRow] = []
        self._setup_ui()
        self._load_schemes()

    # ─── 构建 ───

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        scroll = ScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(ScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(10)

        layout.addWidget(self._build_scheme_bar(content))
        layout.addWidget(self._build_conditions_card(content))
        layout.addWidget(self._build_actions_card(content))
        layout.addWidget(self._build_preview_card(content), 1)

        scroll.setWidget(content)
        scroll.enableTransparentBackground()
        root.addWidget(scroll, 1)

        status_card = SimpleCardWidget(self)
        status_layout = QHBoxLayout(status_card)
        status_layout.setContentsMargins(10, 8, 10, 8)
        self.status_label = CaptionLabel("")
        status_layout.addWidget(self.status_label)
        status_layout.addStretch()
        self.scope_label = CaptionLabel("")
        status_layout.addWidget(self.scope_label)
        root.addWidget(status_card)

    def _build_scheme_bar(self, parent: QWidget) -> QWidget:
        card = SimpleCardWidget(parent)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        self.scheme_label = CaptionLabel(self._t("Scheme:"), card)
        self.scheme_combo = ComboBox(card)
        self.scheme_combo.setMinimumWidth(200)
        self.scheme_combo.currentIndexChanged.connect(self._on_scheme_selected)
        self.new_button = PushButton(self._t("New"), card, FIF.ADD)
        self.rename_button = PushButton(self._t("Rename"), card, FIF.EDIT)
        self.duplicate_button = PushButton(self._t("Duplicate"), card, FIF.COPY)
        self.delete_button = PushButton(self._t("Delete"), card, FIF.DELETE)
        self.new_button.clicked.connect(self._on_new_scheme)
        self.rename_button.clicked.connect(self._on_rename_scheme)
        self.duplicate_button.clicked.connect(self._on_duplicate_scheme)
        self.delete_button.clicked.connect(self._on_delete_scheme)

        layout.addWidget(self.scheme_label)
        layout.addWidget(self.scheme_combo)
        layout.addWidget(self.new_button)
        layout.addWidget(self.rename_button)
        layout.addWidget(self.duplicate_button)
        layout.addWidget(self.delete_button)
        layout.addStretch()
        return card

    def _build_conditions_card(self, parent: QWidget) -> QWidget:
        card = SimpleCardWidget(parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QWidget(card)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)
        self.conditions_title = StrongBodyLabel(self._t("Match conditions"), header)
        self.logic_combo = ComboBox(header)
        self.logic_combo.addItem(self._t("Match all"), userData=scheme_store.LOGIC_ALL)
        self.logic_combo.addItem(self._t("Match any"), userData=scheme_store.LOGIC_ANY)
        self.logic_combo.currentIndexChanged.connect(self._mark_dirty)
        self.add_condition_button = PushButton(
            self._t("Add condition"), header, FIF.ADD
        )
        self.add_condition_button.clicked.connect(lambda: self._add_condition_row())
        header_layout.addWidget(self.conditions_title)
        header_layout.addWidget(self.logic_combo)
        header_layout.addStretch()
        header_layout.addWidget(self.add_condition_button)
        layout.addWidget(header)

        self.conditions_hint = CaptionLabel(
            self._t("No conditions means every region in scope is selected."), card
        )
        self.conditions_hint.setWordWrap(True)
        layout.addWidget(self.conditions_hint)

        self._conditions_host = QWidget(card)
        self._conditions_layout = QVBoxLayout(self._conditions_host)
        self._conditions_layout.setContentsMargins(0, 0, 0, 0)
        self._conditions_layout.setSpacing(6)
        layout.addWidget(self._conditions_host)
        return card

    def _build_actions_card(self, parent: QWidget) -> QWidget:
        card = SimpleCardWidget(parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        self.actions_title = StrongBodyLabel(self._t("Batch actions"), card)
        layout.addWidget(self.actions_title)
        self.actions_hint = CaptionLabel(
            self._t(
                "Applied in a fixed order: properties, then text replacement, then rich text. "
                "Changing the text clears styling on the changed range, so styling must come last. "
                "Within a block, entries run top to bottom."
            ),
            card,
        )
        self.actions_hint.setWordWrap(True)
        layout.addWidget(self.actions_hint)

        locale_getter = self.i18n.get_current_locale if self.i18n else None
        self.set_fields_card = SetFieldsActionCard(
            self._t, self.config_service, locale_getter, card
        )
        self.replace_card = ReplaceTextActionCard(self._t, card)
        self.rich_text_card = RichTextActionCard(self._t, card)
        for action_card in (
            self.set_fields_card,
            self.replace_card,
            self.rich_text_card,
        ):
            action_card.changed.connect(self._mark_dirty)
            layout.addWidget(action_card)
        return card

    def _build_preview_card(self, parent: QWidget) -> QWidget:
        card = SimpleCardWidget(parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QWidget(card)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)
        self.preview_button = PushButton(self._t("Preview matches"), header, FIF.SEARCH)
        self.preview_button.clicked.connect(self._on_preview)
        self.select_all_button = PushButton(self._t("Select All"), header, FIF.CHECKBOX)
        self.select_none_button = PushButton(self._t("Select None"), header)
        self.select_all_button.clicked.connect(lambda: self._set_all_checked(True))
        self.select_none_button.clicked.connect(lambda: self._set_all_checked(False))
        self.match_summary = BodyLabel("", header)
        self.backup_box = CheckBox(self._t("Back up each file before writing"), header)
        self.backup_box.setChecked(True)
        self.backup_box.setToolTip(self._t("Writes a .bak next to each modified JSON"))
        header_layout.addWidget(self.preview_button)
        header_layout.addWidget(self.select_all_button)
        header_layout.addWidget(self.select_none_button)
        header_layout.addWidget(self.match_summary, 1)
        header_layout.addWidget(self.backup_box)
        layout.addWidget(header)

        self.table = TableView(card)
        self._table_model = BatchMatchTableModel(self._table_headers(), self.table)
        self.table.setModel(self._table_model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(220)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        header_view = self.table.horizontalHeader()
        header_view.setSectionResizeMode(self.COL_CHECK, QHeaderView.ResizeMode.Fixed)
        header_view.setSectionResizeMode(
            self.COL_IMAGE, QHeaderView.ResizeMode.Interactive
        )
        header_view.setSectionResizeMode(self.COL_REGION, QHeaderView.ResizeMode.Fixed)
        header_view.setSectionResizeMode(
            self.COL_BEFORE, QHeaderView.ResizeMode.Stretch
        )
        header_view.setSectionResizeMode(self.COL_AFTER, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(
            self.COL_SUMMARY, QHeaderView.ResizeMode.Interactive
        )
        self.table.setColumnWidth(self.COL_CHECK, 40)
        self.table.setColumnWidth(self.COL_IMAGE, 180)
        self.table.setColumnWidth(self.COL_REGION, 70)
        self.table.setColumnWidth(self.COL_SUMMARY, 140)
        layout.addWidget(self.table, 1)

        footer = QWidget(card)
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        self.restore_button = PushButton(
            self._t("Restore from backup"), footer, FIF.HISTORY
        )
        self.restore_button.setToolTip(
            self._t("Roll every file in scope back to its .bak, then delete the .bak")
        )
        self.restore_button.clicked.connect(self._on_restore)
        footer_layout.addWidget(self.restore_button)
        footer_layout.addStretch()
        self.apply_button = PushButton(self._t("Apply to selected"), footer, FIF.ACCEPT)
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self._on_apply)
        footer_layout.addWidget(self.apply_button)
        layout.addWidget(footer)
        return card

    def _table_headers(self) -> list[str]:
        return [
            "",
            self._t("Image"),
            self._t("Region"),
            self._t("Before"),
            self._t("After"),
            self._t("Changes"),
        ]

    # ─── 外部注入 ───

    def set_catalog_snapshot(self, snapshot) -> None:
        """由 MainWindow 在主页文件列表快照就绪时推入。"""
        raw_json_by_file = getattr(snapshot, "json_by_file", None)
        is_immutable_snapshot = isinstance(snapshot, FileCatalogSnapshot)
        if (
            is_immutable_snapshot
            and raw_json_by_file is getattr(self, "_json_by_file_source", None)
            and getattr(self, "_scope_count_cached", None) is not None
        ):
            return
        self._json_by_file_source = raw_json_by_file if is_immutable_snapshot else None
        if is_immutable_snapshot and isinstance(raw_json_by_file, dict):
            # FileCatalogSnapshot never mutates json_by_file in place; avoid copying 10k+ items.
            self._json_by_file = raw_json_by_file
            self._scope_count_cached = snapshot.unique_json_count
        else:
            self._json_by_file = dict(raw_json_by_file or {})
            self._scope_count_cached = None
        self._update_scope_label()

    def set_editor_context(
        self,
        current_image_getter: Optional[Callable[[], Optional[str]]] = None,
        reload_callback: Optional[Callable[[str], None]] = None,
        has_unsaved_getter: Optional[Callable[[], bool]] = None,
        edit_token_getter: Optional[Callable[[], object]] = None,
        mark_conflict_callback: Optional[Callable[[str], None]] = None,
        invalidate_prefetch_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        """编辑器当前图与无自动保存重载入口 —— 用来处理内存覆盖盘上修改的风险。"""
        self._editor_image_getter = current_image_getter
        self._editor_reload = reload_callback
        self._editor_has_unsaved = has_unsaved_getter
        self._editor_edit_token = edit_token_getter
        self._editor_mark_conflict = mark_conflict_callback
        self._editor_invalidate_prefetch = invalidate_prefetch_callback

    def _scope_file_count(self) -> int:
        """Fast lexical count for the scope label without per-entry realpath syscalls."""
        cached = getattr(self, "_scope_count_cached", None)
        if cached is not None:
            return cached
        raw_values = {
            path
            for path in (getattr(self, "_json_by_file", None) or {}).values()
            if path
        }
        if not raw_values:
            count = 0
        else:
            count = len({os.path.normcase(os.path.abspath(path)) for path in raw_values})
        if hasattr(self, "_scope_count_cached"):
            self._scope_count_cached = count
        return count

    @staticmethod
    def _fast_realpath(path: str, dir_real_cache: dict[str, str]) -> str:
        """Resolve realpath using a per-directory cache; only stat leaf symlinks or 8.3 names."""
        abs_path = os.path.abspath(path)
        parent, name = os.path.split(abs_path)
        parent_key = os.path.normcase(parent)
        real_parent = dir_real_cache.get(parent_key)
        if real_parent is None:
            real_parent = os.path.realpath(parent)
            dir_real_cache[parent_key] = real_parent
        if not name:
            return real_parent
        candidate = os.path.join(real_parent, name)
        try:
            return (
                os.path.realpath(candidate)
                if ("~" in name or os.path.islink(candidate))
                else candidate
            )
        except OSError:
            return os.path.realpath(abs_path)

    def _json_paths(self) -> list[str]:
        seen: dict[str, str] = {}
        seen_raw: set[str] = set()
        dir_real_cache: dict[str, str] = {}
        for json_path in self._json_by_file.values():
            if not json_path or json_path in seen_raw:
                continue
            seen_raw.add(json_path)
            abs_path = os.path.abspath(json_path)
            resolved = BatchEditPanel._fast_realpath(abs_path, dir_real_cache)
            key = os.path.normcase(resolved)
            seen.setdefault(key, abs_path)
        return list(seen.values())

    def _update_scope_label(self) -> None:
        self.scope_label.setText(
            self._t(
                "Scope: {count} translated files from the main file list",
                count=self._scope_file_count(),
            )
        )

    # ─── 方案 ───

    def _load_schemes(self) -> None:
        self._schemes = scheme_store.load_schemes()
        if not self._schemes:
            self._schemes = [scheme_store.new_scheme(self._t("New scheme"))]
        self._refresh_scheme_combo(0)

    def _refresh_scheme_combo(self, index: int) -> None:
        self._loading = True
        try:
            self.scheme_combo.clear()
            for scheme in self._schemes:
                self.scheme_combo.addItem(scheme["name"])
            index = max(0, min(index, len(self._schemes) - 1))
            self.scheme_combo.setCurrentIndex(index)
        finally:
            self._loading = False
        self._current_index = index
        self._load_scheme_into_ui(self._schemes[index] if self._schemes else None)

    def _on_scheme_selected(self, index: int) -> None:
        if self._loading or index < 0 or index >= len(self._schemes):
            return
        if self._autosave.isActive():
            self._autosave.stop()
            self._save_current_scheme()
        self._current_index = index
        self._load_scheme_into_ui(self._schemes[index])

    def _load_scheme_into_ui(self, scheme: Optional[dict]) -> None:
        self._loading = True
        try:
            scheme = scheme or scheme_store.new_scheme("")
            match = scheme.get("match") or {}
            logic_index = self.logic_combo.findData(
                match.get("logic", scheme_store.LOGIC_ALL)
            )
            self.logic_combo.setCurrentIndex(logic_index if logic_index >= 0 else 0)

            for row in list(self._condition_rows):
                self._remove_condition_row(row, silent=True)
            for condition in match.get("conditions") or []:
                self._add_condition_row(condition, silent=True)

            by_type: dict[str, list[dict]] = {}
            for action in scheme.get("actions") or []:
                by_type.setdefault(action["type"], []).append(action)
            self.set_fields_card.load_actions(
                by_type.get(scheme_store.ACTION_SET_FIELDS) or []
            )
            self.replace_card.load_actions(
                by_type.get(scheme_store.ACTION_REPLACE_TEXT) or []
            )
            self.rich_text_card.load_actions(
                by_type.get(scheme_store.ACTION_RICH_TEXT) or []
            )
        finally:
            self._loading = False
        self._clear_matches()

    def _collect_scheme(self) -> dict:
        name = (
            self._schemes[self._current_index]["name"]
            if 0 <= self._current_index < len(self._schemes)
            else self._t("New scheme")
        )
        actions: list[dict] = []
        for card in (self.set_fields_card, self.replace_card, self.rich_text_card):
            actions.extend(card.to_actions())
        return scheme_store.normalize_scheme(
            {
                "name": name,
                "enabled": True,
                "match": {
                    "logic": self.logic_combo.currentData() or scheme_store.LOGIC_ALL,
                    "conditions": [row.to_dict() for row in self._condition_rows],
                },
                "actions": actions,
            }
        ) or scheme_store.new_scheme(name)

    def _mark_dirty(self, *_args) -> None:
        if self._loading:
            return
        self._autosave.start(self._AUTOSAVE_DELAY_MS)
        # 条件/动作一改，上一次的预览结果就作废了
        self._clear_matches()

    def _save_current_scheme(self) -> None:
        if not (0 <= self._current_index < len(self._schemes)):
            return
        self._schemes[self._current_index] = self._collect_scheme()
        try:
            scheme_store.save_schemes(self._schemes)
        except OSError as exc:
            self._set_status(f"{self._t('Save error')}: {exc}")
            return
        self._set_status(self._t("Saved automatically"))
        self.data_changed.emit()

    def _on_new_scheme(self) -> None:
        name = self._ask_name(self._t("New scheme"), "")
        if not name:
            return
        self._save_current_scheme()
        self._schemes.append(scheme_store.new_scheme(name))
        self._refresh_scheme_combo(len(self._schemes) - 1)
        self._save_current_scheme()

    def _on_duplicate_scheme(self) -> None:
        if not (0 <= self._current_index < len(self._schemes)):
            return
        self._save_current_scheme()
        source = self._schemes[self._current_index]
        name = self._ask_name(self._t("Duplicate"), f"{source['name']} 2")
        if not name:
            return
        clone = scheme_store.normalize_scheme({**source, "name": name})
        if clone is None:
            return
        self._schemes.append(clone)
        self._refresh_scheme_combo(len(self._schemes) - 1)
        self._save_current_scheme()

    def _on_rename_scheme(self) -> None:
        if not (0 <= self._current_index < len(self._schemes)):
            return
        name = self._ask_name(
            self._t("Rename"), self._schemes[self._current_index]["name"]
        )
        if not name:
            return
        self._schemes[self._current_index]["name"] = name
        self._refresh_scheme_combo(self._current_index)
        self._save_current_scheme()

    def _on_delete_scheme(self) -> None:
        if not (0 <= self._current_index < len(self._schemes)):
            return
        name = self._schemes[self._current_index]["name"]
        if (
            themed_question(
                self,
                self._t("Delete"),
                self._t("Delete scheme '{name}'?", name=name),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._autosave.stop()
        del self._schemes[self._current_index]
        if not self._schemes:
            self._schemes = [scheme_store.new_scheme(self._t("New scheme"))]
        self._refresh_scheme_combo(min(self._current_index, len(self._schemes) - 1))
        try:
            scheme_store.save_schemes(self._schemes)
        except OSError as exc:
            self._set_status(f"{self._t('Save error')}: {exc}")

    def _ask_name(self, title: str, default: str) -> str:
        text, ok = themed_get_text(
            self,
            title,
            self._t("Scheme name"),
            default,
            ok_text=self._t("OK"),
            cancel_text=self._t("Cancel"),
        )
        name = str(text or "").strip()
        if not ok or not name:
            return ""
        if any(scheme["name"] == name for scheme in self._schemes):
            themed_warning(
                self,
                title,
                self._t("A scheme named '{name}' already exists.", name=name),
            )
            return ""
        return name

    # ─── 条件行 ───

    def _add_condition_row(
        self, condition: Optional[dict] = None, silent: bool = False
    ) -> ConditionRow:
        locale_getter = self.i18n.get_current_locale if self.i18n else None
        row = ConditionRow(
            self._t, self.config_service, locale_getter, self._conditions_host
        )
        if condition:
            row.load(condition)
        row.changed.connect(self._mark_dirty)
        row.remove_requested.connect(self._remove_condition_row)
        self._conditions_layout.addWidget(row)
        self._condition_rows.append(row)
        if not silent:
            self._mark_dirty()
        return row

    def _remove_condition_row(self, row: ConditionRow, silent: bool = False) -> None:
        if row in self._condition_rows:
            self._condition_rows.remove(row)
        self._conditions_layout.removeWidget(row)
        row.deleteLater()
        if not silent:
            self._mark_dirty()

    # ─── 预览 ───

    def _clear_matches(self) -> None:
        self._matches = []
        self._table_model.clear_matches()
        self.match_summary.setText("")
        self.apply_button.setEnabled(False)

    def _on_preview(self) -> None:
        json_paths = self._json_paths()
        if not json_paths:
            themed_warning(
                self,
                self._t("Preview matches"),
                self._t(
                    "The main file list has no translated files yet. Add files on the "
                    "translation page first."
                ),
            )
            return
        scheme = self._collect_scheme()
        if not scheme.get("actions"):
            themed_warning(
                self,
                self._t("Preview matches"),
                self._t("Enable at least one batch action first."),
            )
            return
        self._clear_matches()
        self._open_progress(
            self._t("Preview matches"),
            self._t("Scanning..."),
            len(json_paths),
            CHANNEL_SCAN,
        )
        self._service.request_scan(json_paths, scheme)

    def _on_scan_ready(self, _generation: int, result) -> None:
        self._close_progress()
        self._matches = (
            result.matches if isinstance(result.matches, list) else list(result.matches)
        )
        self._table_model.set_matches(self._matches)
        self.match_summary.setText(
            self._t(
                "{regions} regions in {files} files",
                regions=len(self._matches),
                files=result.file_count,
            )
        )
        self.apply_button.setEnabled(bool(self._matches))
        detail = self._t(
            "Scanned {regions} regions in {files} files",
            regions=result.scanned_regions,
            files=result.scanned_files,
        )
        if result.skipped_regions:
            detail += " / " + self._t(
                "{count} malformed regions skipped", count=result.skipped_regions
            )
        self._set_status(detail)
        if result.errors:
            show_error_dialog(
                self,
                self._t("Preview matches"),
                self._t("{count} files could not be read", count=len(result.errors)),
                "\n".join(f"{path}\n    {message}" for path, message in result.errors),
            )

    def _set_all_checked(self, checked: bool) -> None:
        self._table_model.set_all_checked(checked)

    def _selected_matches(self) -> list:
        return self._table_model.selected_matches()

    # ─── 执行 ───

    def _conflicting_editor_image(self, target_paths) -> Optional[str]:
        """编辑器正打开的图是否在本次写回范围内。

        编辑器把 region 常驻内存且没有任何文件监听，切图时的自动保存会用内存里
        的旧数据全量覆盖 —— 不提示的话批量修改会被静默抹掉。
        """
        if self._editor_image_getter is None:
            return None
        try:
            current = self._editor_image_getter()
        except Exception:
            return None
        if not current:
            return None
        current_json = (
            self._json_by_file.get(os.path.abspath(current))
            or self._json_by_file.get(current)
            or find_json_path(current)
        )
        if not current_json:
            return None
        dir_real_cache: dict[str, str] = {}
        current_key = os.path.normcase(
            BatchEditPanel._fast_realpath(current_json, dir_real_cache)
        )
        for path in target_paths:
            if (
                path
                and os.path.normcase(
                    BatchEditPanel._fast_realpath(path, dir_real_cache)
                )
                == current_key
            ):
                return current
        return None

    def _translate_fallback(self, key: str, **kwargs) -> str:
        t_func = getattr(self, "_t", None)
        text = t_func(key, **kwargs) if callable(t_func) else key
        if kwargs and text == key:
            try:
                return text.format(**kwargs)
            except Exception:
                return text
        return text

    def _editor_has_unsaved_changes(self) -> bool:
        getter = getattr(self, "_editor_has_unsaved", None)
        if getter is None:
            return False
        try:
            return bool(getter())
        except Exception:
            return False

    def _current_editor_edit_token(self) -> object:
        getter = getattr(self, "_editor_edit_token", None)
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    def _mark_editor_external_conflict(self, conflict: str) -> None:
        marker = getattr(self, "_editor_mark_conflict", None)
        if marker is None:
            return
        try:
            marker(conflict)
        except Exception:
            pass

    def _invalidate_editor_prefetches(self) -> None:
        invalidator = getattr(self, "_editor_invalidate_prefetch", None)
        if invalidator is None:
            return
        try:
            invalidator()
        except Exception:
            pass

    def _confirm_discard_unsaved_reload(self, conflict: str) -> bool:
        return (
            themed_question(
                self,
                self._translate_fallback("Reload from disk"),
                self._translate_fallback(
                    "'{name}' was updated on disk by the batch operation, but the editor has "
                    "unsaved changes. Discard the unsaved editor changes and reload from disk?",
                    name=os.path.basename(conflict),
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _reload_conflicting_editor_if_touched(
        self,
        touched_paths,
        *,
        channel: Optional[str] = None,
        generation: Optional[int] = None,
        after_cancel: bool = False,
    ) -> None:
        confirmed_map = getattr(self, "_confirmed_discard_by_run", None)
        confirmed_entry = (
            confirmed_map.pop((channel, generation), None)
            if confirmed_map is not None and channel is not None and generation is not None
            else None
        )
        if after_cancel:
            confirmed_entry = None
        if not touched_paths:
            return
        # 只要有任意工程落盘（含取消前已写入的邻页），先失效全部邻页预取快照，
        # 避免切到邻页时安装批量写入前的旧内存副本。
        self._invalidate_editor_prefetches()
        if self._editor_reload is None:
            return
        conflict = self._conflicting_editor_image(touched_paths)
        if not conflict:
            return
        if self._editor_has_unsaved_changes():
            conflict_json = (
                self._json_by_file.get(os.path.abspath(conflict))
                or self._json_by_file.get(conflict)
                or find_json_path(conflict)
            )
            conflict_key = (
                os.path.normcase(os.path.realpath(conflict_json)) if conflict_json else None
            )
            current_token = self._current_editor_edit_token()
            preconfirmed = (
                confirmed_entry is not None
                and confirmed_entry[0] == conflict_key
                and confirmed_entry[1] is not None
                and confirmed_entry[1] == current_token
            )
            if not preconfirmed:
                if not self._confirm_discard_unsaved_reload(conflict):
                    self._mark_editor_external_conflict(conflict)
                    return
        try:
            self._editor_reload(conflict)
        except Exception:
            self._mark_editor_external_conflict(conflict)

    def _record_confirmed_discard(
        self,
        channel: str,
        generation: int,
        project_key: Optional[str],
        edit_token: object,
    ) -> None:
        if not project_key or edit_token is None:
            return
        if len(self._confirmed_discard_by_run) >= 8:
            for oldest in list(self._confirmed_discard_by_run)[:4]:
                self._confirmed_discard_by_run.pop(oldest, None)
        self._confirmed_discard_by_run[(channel, generation)] = (project_key, edit_token)

    def _on_apply(self) -> None:
        selected = self._selected_matches()
        if not selected:
            themed_warning(
                self, self._t("Apply to selected"), self._t("Nothing is selected.")
            )
            return

        files = len({item.json_path for item in selected})
        message = self._t(
            "Apply this scheme to {regions} regions in {files} files?",
            regions=len(selected),
            files=files,
        )
        conflict = self._conflicting_editor_image({item.json_path for item in selected})
        confirm_discard_key: Optional[str] = None
        confirm_edit_token: object = None
        if conflict:
            if self._editor_has_unsaved_changes():
                message += "\n\n" + self._translate_fallback(
                    "The editor currently has unsaved changes for '{name}'. Continuing will "
                    "discard those unsaved editor changes and reload the updated project from "
                    "disk. Choose No if you want to save in the editor first.",
                    name=os.path.basename(conflict),
                )
                conflict_json = (
                    self._json_by_file.get(os.path.abspath(conflict))
                    or self._json_by_file.get(conflict)
                    or find_json_path(conflict)
                )
                if conflict_json:
                    confirm_discard_key = os.path.normcase(os.path.realpath(conflict_json))
                    confirm_edit_token = self._current_editor_edit_token()
            else:
                message += "\n\n" + self._t(
                    "The editor currently has '{name}' open. Its in-memory copy will overwrite these "
                    "changes when you switch images. The editor will be reloaded after applying.",
                    name=os.path.basename(conflict),
                )
        if not self.backup_box.isChecked():
            message += "\n\n" + self._t("Backups are disabled. This cannot be undone.")

        if (
            themed_question(
                self,
                self._t("Apply to selected"),
                message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        self._open_progress(
            self._t("Apply to selected"), self._t("Writing..."), files, CHANNEL_APPLY
        )
        generation = self._service.request_apply(
            [item.key for item in selected],
            self._collect_scheme(),
            backup=self.backup_box.isChecked(),
        )
        self._record_confirmed_discard(
            CHANNEL_APPLY, generation, confirm_discard_key, confirm_edit_token
        )

    def _on_apply_ready(self, generation: int, report) -> None:
        self._close_progress()
        self._set_status(
            self._t(
                "Updated {regions} regions in {files} files",
                regions=report.changed_regions,
                files=len(report.written_files),
            )
        )
        self._reload_conflicting_editor_if_touched(
            report.written_files, channel=CHANNEL_APPLY, generation=generation
        )
        if report.errors:
            show_error_dialog(
                self,
                self._t("Apply to selected"),
                self._t("{count} files could not be written", count=len(report.errors)),
                "\n".join(f"{path}\n    {message}" for path, message in report.errors),
            )
        # 盘上已经变了，旧的预览结果不再可信
        self._clear_matches()

    # ─── 恢复 ───

    def _restorable_paths(self) -> list[str]:
        return [path for path in self._json_paths() if engine.has_backup(path)]

    def _on_restore(self) -> None:
        paths = self._restorable_paths()
        if not paths:
            themed_warning(
                self,
                self._t("Restore from backup"),
                self._t("No backup found for the files in scope."),
            )
            return

        message = self._t(
            "Roll {files} files back to their backup? The backup is consumed.",
            files=len(paths),
        )
        # 恢复也是全量覆盖，编辑器内存里的旧副本同样会把它盖回去
        conflict = self._conflicting_editor_image(
            os.path.abspath(path) for path in paths
        )
        confirm_discard_key: Optional[str] = None
        confirm_edit_token: object = None
        if conflict:
            if self._editor_has_unsaved_changes():
                message += "\n\n" + self._translate_fallback(
                    "The editor currently has unsaved changes for '{name}'. Continuing will "
                    "discard those unsaved editor changes and reload the restored project from "
                    "disk. Choose No if you want to keep your editor changes.",
                    name=os.path.basename(conflict),
                )
                conflict_json = (
                    self._json_by_file.get(os.path.abspath(conflict))
                    or self._json_by_file.get(conflict)
                    or find_json_path(conflict)
                )
                if conflict_json:
                    confirm_discard_key = os.path.normcase(os.path.realpath(conflict_json))
                    confirm_edit_token = self._current_editor_edit_token()
            else:
                message += "\n\n" + self._t(
                    "The editor currently has '{name}' open. Its in-memory copy will overwrite these "
                    "changes when you switch images. The editor will be reloaded after applying.",
                    name=os.path.basename(conflict),
                )
        if (
            themed_question(
                self,
                self._t("Restore from backup"),
                message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        self._open_progress(
            self._t("Restore from backup"),
            self._t("Restoring..."),
            len(paths),
            CHANNEL_RESTORE,
        )
        generation = self._service.request_restore(paths)
        self._record_confirmed_discard(
            CHANNEL_RESTORE, generation, confirm_discard_key, confirm_edit_token
        )

    def _on_restore_ready(self, generation: int, report) -> None:
        self._close_progress()
        self._set_status(
            self._t("Restored {files} files", files=len(report.restored_files))
        )
        self._reload_conflicting_editor_if_touched(
            report.restored_files, channel=CHANNEL_RESTORE, generation=generation
        )
        if report.errors:
            show_error_dialog(
                self,
                self._t("Restore from backup"),
                self._t("{count} files could not be written", count=len(report.errors)),
                "\n".join(f"{path}\n    {message}" for path, message in report.errors),
            )
        self._clear_matches()

    # ─── 进度 / 状态 ───

    def _open_progress(self, title: str, label: str, total: int, channel: str) -> None:
        self._close_progress()
        self._progress = create_progress_dialog(self, title, label, self._t("Cancel"))
        self._progress.setRange(0, max(total, 0))
        self._progress.rejected.connect(lambda: self._on_cancelled(channel))
        self._progress.show()

    def _on_cancelled(self, channel: str) -> None:
        """取消后 worker 不再发结果信号，状态得在这里收尾。"""
        self._service.cancel(channel)
        self._confirmed_discard_by_run = {
            key: value
            for key, value in self._confirmed_discard_by_run.items()
            if key[0] != channel
        }
        self._progress = None
        self._set_status(self._t("Cancelled"))

    def _on_operation_cancelled(self, channel: str, generation: int, report) -> None:
        """worker 彻底结束后，若取消前已有工程落盘，仅重载实际被修改的编辑器工程。"""
        if report is None:
            confirmed_map = getattr(self, "_confirmed_discard_by_run", None)
            if confirmed_map is not None:
                confirmed_map.pop((channel, generation), None)
            return
        if channel == CHANNEL_APPLY:
            touched = getattr(report, "written_files", ())
        elif channel == CHANNEL_RESTORE:
            touched = getattr(report, "restored_files", ())
        else:
            return
        self._reload_conflicting_editor_if_touched(
            touched, channel=channel, generation=generation, after_cancel=True
        )
        if touched and self._matches:
            touched_keys = {os.path.normcase(os.path.realpath(path)) for path in touched if path}
            if any(
                os.path.normcase(os.path.realpath(item.json_path)) in touched_keys
                for item in self._matches
            ):
                self._clear_matches()

    def _on_progress(
        self, _channel: str, _generation: int, done: int, total: int
    ) -> None:
        if self._progress is None:
            return
        self._progress.setRange(0, max(total, 0))
        self._progress.setValue(done)

    def _close_progress(self) -> None:
        if self._progress is not None:
            self._progress.close()
            self._progress = None

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _on_error(self, channel: str, generation: int, message: str) -> None:
        self._confirmed_discard_by_run.pop((channel, generation), None)
        self._close_progress()
        self._set_status(f"{self._t('Error')}: {message}")
        themed_warning(
            self,
            self._t("Preview matches")
            if channel == CHANNEL_SCAN
            else self._t("Apply to selected"),
            message,
        )

    # ─── 页面约定 ───

    def refresh(self) -> None:
        if self._autosave.isActive():
            return
        self._load_schemes()
        self._update_scope_label()

    def refresh_ui_texts(self) -> None:
        self.scheme_label.setText(self._t("Scheme:"))
        self.new_button.setText(self._t("New"))
        self.rename_button.setText(self._t("Rename"))
        self.duplicate_button.setText(self._t("Duplicate"))
        self.delete_button.setText(self._t("Delete"))
        self.conditions_title.setText(self._t("Match conditions"))
        self.logic_combo.setItemText(0, self._t("Match all"))
        self.logic_combo.setItemText(1, self._t("Match any"))
        self.add_condition_button.setText(self._t("Add condition"))
        self.conditions_hint.setText(
            self._t("No conditions means every region in scope is selected.")
        )
        self.actions_title.setText(self._t("Batch actions"))
        self.actions_hint.setText(
            self._t(
                "Applied in a fixed order: properties, then text replacement, then rich text. "
                "Changing the text clears styling on the changed range, so styling must come last. "
                "Within a block, entries run top to bottom."
            )
        )
        self.preview_button.setText(self._t("Preview matches"))
        self.select_all_button.setText(self._t("Select All"))
        self.select_none_button.setText(self._t("Select None"))
        self.backup_box.setText(self._t("Back up each file before writing"))
        self.backup_box.setToolTip(self._t("Writes a .bak next to each modified JSON"))
        self.apply_button.setText(self._t("Apply to selected"))
        self.restore_button.setText(self._t("Restore from backup"))
        self.restore_button.setToolTip(
            self._t("Roll every file in scope back to its .bak, then delete the .bak")
        )
        self._table_model.set_headers(self._table_headers())
        for row in self._condition_rows:
            row.refresh_ui_texts()
        for action_card in (
            self.set_fields_card,
            self.replace_card,
            self.rich_text_card,
        ):
            action_card.refresh_ui_texts()
        self._update_scope_label()

    def apply_theme(self) -> None:
        from ui.widgets.color_picker import ColorPickerWidget

        for picker in self.findChildren(ColorPickerWidget):
            picker.refresh_theme()
        self.update()

    def shutdown(self) -> None:
        if self._autosave.isActive():
            self._autosave.stop()
            self._save_current_scheme()
        self._service.shutdown()
