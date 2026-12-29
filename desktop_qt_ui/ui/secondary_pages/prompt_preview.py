"""
提示词预览 & 编辑组件
Prompt preview & editor components for the Prompt Management page.
"""
import json
import logging
import os
import weakref
from typing import Any, Callable, Dict, List, Optional

from PyQt6 import sip
from PyQt6.QtCore import QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    FluentIcon as FIF,
    HorizontalSeparator,
    IconWidget,
    PopUpAniStackedWidget,
    PrimaryPushButton,
    RoundMenu,
    SegmentedWidget,
    SimpleCardWidget,
    TitleLabel,
    ToolButton,
)
from ui.widgets.wheel_filter import TopLevelComboBox as QComboBox
from qfluentwidgets import (
    LineEdit as QLineEdit,
)
from qfluentwidgets import (
    PlainTextEdit as QPlainTextEdit,
)
from qfluentwidgets import (
    PushButton as QPushButton,
)
from ui.widgets.widget_cleanup import clear_layout, delete_widget
from qfluentwidgets import (
    ScrollArea as QScrollArea,
)
from qfluentwidgets import (
    TableWidget as QTableWidget,
)

from ui.qfluentwidgets_patches import install_qfluentwidgets_safety_patches
from ui.secondary_pages.fluent_dialog import DialogCode, FluentSecondaryDialog

install_qfluentwidgets_safety_patches()
from ui.secondary_pages.glossary_entry_model import (
    alias_rows,
    alias_summary,
    aliases_from_rows,
    normalize_glossary_entry,
    serialize_glossary_entry,
)
from ui.fluent_icon import themed_fluent_svg_icon
from ui.widgets.hover_hint import install_hover_hint

logger = logging.getLogger("manga_translator")

_PROMPT_ICON_FILES = {
    "system_prompt": "ic_fluent_bot_24_regular.svg",
    "project_title": "ic_fluent_book_information_24_regular.svg",
    "terminology": "ic_fluent_text_bullet_list_square_24_regular.svg",
    "style_guide": "ic_fluent_color_24_regular.svg",
    "translation_rules": "ic_fluent_ruler_24_regular.svg",
    "glossary": "ic_fluent_book_open_24_regular.svg",
    "template_edit": "ic_fluent_document_edit_24_regular.svg",
    "raw_edit": "ic_fluent_document_text_24_regular.svg",
    "prompt_text": "ic_fluent_document_text_24_regular.svg",
    "colorization_rules": "ic_fluent_color_24_regular.svg",
    "reference_images": "ic_fluent_image_24_regular.svg",
}
_DEFAULT_PROMPT_ICON_FILE = "ic_fluent_pin_24_regular.svg"
_GLOSSARY_CATEGORIES = ["Person", "Location", "Org", "Item", "Skill", "Creature"]
_GLOSSARY_CATEGORY_ICON_FILES = {
    "Person": "ic_fluent_person_24_regular.svg",
    "Location": "ic_fluent_location_24_regular.svg",
    "Org": "ic_fluent_building_24_regular.svg",
    "Item": "ic_fluent_box_24_regular.svg",
    "Skill": "ic_fluent_flash_24_regular.svg",
    "Creature": "ic_fluent_animal_paw_print_24_regular.svg",
}


def _prompt_icon(key: str):
    return themed_fluent_svg_icon(_PROMPT_ICON_FILES.get(key, _DEFAULT_PROMPT_ICON_FILE))


def _glossary_category_icon(category: str):
    return themed_fluent_svg_icon(
        _GLOSSARY_CATEGORY_ICON_FILES.get(category, _DEFAULT_PROMPT_ICON_FILE)
    )


# 模块级翻译函数（由 Panel / Dialog 初始化时设置）
def _current_t(text):
    return text


def _section_label(text: str, icon=None) -> QWidget:
    """带主题自适应 Fluent 图标的小标题。"""
    container = QWidget()
    layout = QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)

    if icon is not None:
        icon_widget = IconWidget(icon, container)
        icon_widget.setFixedSize(18, 18)
        layout.addWidget(icon_widget)

    layout.addWidget(BodyLabel(text, container))
    layout.addStretch()
    return container


def _dim_label(text: str) -> CaptionLabel:
    lbl = CaptionLabel(text)
    lbl.setWordWrap(True)
    return lbl


def _body_label(text: str) -> BodyLabel:
    lbl = BodyLabel(text)
    lbl.setWordWrap(True)
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl


def _divider() -> HorizontalSeparator:
    return HorizontalSeparator()


def _auto_size_table_height(table: QTableWidget, rows: int, cap: int, row_h: int = 28) -> None:
    """按内容行数约束只读表格高度。

    以前用 horizontalHeader().height() 计算——控件未 polish 时该值不可信；
    改用表头 sizeHint（不依赖 polish/显示时机），并用 min/max 高度交给布局
    在区间内分配，替代 setFixedHeight。
    """
    table.verticalHeader().setDefaultSectionSize(row_h)
    header_h = max(table.horizontalHeader().sizeHint().height(), 24)
    desired = header_h + row_h * rows + 4
    table.setMinimumHeight(min(desired, 120))
    table.setMaximumHeight(min(desired, cap))


def _make_glossary_table(entries: List[Dict[str, str]]) -> QTableWidget:
    """生成一个只读的 original → translation 表。"""
    table = QTableWidget()
    table.setUpdatesEnabled(False)
    try:
        blocker = QSignalBlocker(table)
        try:
            table.setBorderVisible(True)
            table.setBorderRadius(8)
            table.setRowCount(len(entries))
            table.setColumnCount(2)
            table.setHorizontalHeaderLabels([_current_t("Original"), _current_t("Translation")])
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            table.setAlternatingRowColors(True)

            for row, entry in enumerate(entries):
                table.setItem(row, 0, QTableWidgetItem(entry.get("original", "")))
                table.setItem(row, 1, QTableWidgetItem(entry.get("translation", "")))

            header = table.horizontalHeader()
            header.setStretchLastSection(True)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)

            # auto-size height: header + rows (capped at 300px)
            _auto_size_table_height(table, max(len(entries), 1), 300)
        finally:
            del blocker
    finally:
        table.setUpdatesEnabled(True)
    return table


def _set_glossary_entry_row(
    table: QTableWidget,
    row: int,
    entry: Dict[str, Any],
):
    normalized = normalize_glossary_entry(entry)
    description_preview = normalized["description"].replace("\r\n", "\n").replace("\n", " / ")
    allow_changes = normalized.get("_has_overwrite") and normalized.get("overwrite") is True
    values = [
        normalized["original"],
        alias_summary(normalized),
        description_preview,
        _current_t("Yes") if allow_changes else _current_t("No"),
    ]

    for col, value in enumerate(values):
        item = QTableWidgetItem(value)
        item.setData(Qt.ItemDataRole.UserRole, normalized)
        table.setItem(row, col, item)


def _get_glossary_entry_row(table: QTableWidget, row: int) -> Dict[str, Any]:
    if row < 0 or row >= table.rowCount():
        return normalize_glossary_entry({"aliases": []})
    item = table.item(row, 0)
    if item is not None:
        payload = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(payload, dict):
            return payload
    return normalize_glossary_entry({"original": item.text() if item is not None else "", "aliases": []})


def _make_glossary_entry_table(
    entries: List[Dict[str, Any]],
    *,
    editable: bool = False,
) -> QTableWidget:
    table = QTableWidget()
    table.setUpdatesEnabled(False)
    try:
        blocker = QSignalBlocker(table)
        try:
            table.setBorderVisible(True)
            table.setBorderRadius(8)
            table.setRowCount(len(entries))
            table.setColumnCount(4)
            table.setHorizontalHeaderLabels([
                _current_t("Original"),
                _current_t("Aliases"),
                _current_t("Description"),
                _current_t("AI Additions"),
            ])
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            table.setAlternatingRowColors(True)

            for row, entry in enumerate(entries):
                _set_glossary_entry_row(table, row, entry)

            header = table.horizontalHeader()
            header.setStretchLastSection(True)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

            if editable:
                table.verticalHeader().setDefaultSectionSize(28)
            else:
                _auto_size_table_height(table, max(len(entries), 1), 300)
        finally:
            del blocker
    finally:
        table.setUpdatesEnabled(True)
    return table

def _normalize_reference_images(raw_items: Any) -> List[Dict[str, str]]:
    entries: List[Dict[str, str]] = []
    if not isinstance(raw_items, list):
        return entries

    for item in raw_items:
        if isinstance(item, str):
            path = item.strip()
            if path:
                entries.append({"path": path, "description": ""})
            continue
        if not isinstance(item, dict):
            continue
        path = str(
            item.get("path")
            or item.get("image_path")
            or item.get("file")
            or item.get("value")
            or ""
        ).strip()
        description = str(
            item.get("description")
            or item.get("note")
            or item.get("label")
            or item.get("purpose")
            or ""
        ).strip()
        if path or description:
            entries.append({"path": path, "description": description})
    return entries


def _make_reference_images_table(entries: List[Dict[str, str]], editable: bool = False) -> QTableWidget:
    table = QTableWidget()
    table.setBorderVisible(True)
    table.setBorderRadius(8)
    table.setRowCount(len(entries))
    table.setColumnCount(2)
    table.setHorizontalHeaderLabels([_current_t("Path"), _current_t("Description")])
    table.horizontalHeader().setStretchLastSection(True)
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    if not editable:
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

    for row, entry in enumerate(entries):
        table.setItem(row, 0, QTableWidgetItem(entry.get("path", "")))
        table.setItem(row, 1, QTableWidgetItem(entry.get("description", "")))

    _auto_size_table_height(table, max(len(entries), 1), 260)
    return table


def _is_colorizer_structured(data: Any) -> bool:
    return isinstance(data, dict) and any(
        key in data
        for key in ("ai_colorizer_prompt", "colorization_rules", "reference_images")
    )


# ─────────────────────────────────────────────────────────
# PromptPreviewPanel  (右侧结构化预览)
# ─────────────────────────────────────────────────────────
class PromptPreviewPanel(CardWidget):
    """
    右侧预览面板。
    - 如果 prompt 文件符合已知格式（有 glossary / project_data），展示结构化预览
    - 否则展示原始文本内容
    """
    edit_requested = pyqtSignal(str)  # file_path

    def __init__(self, t_func: Callable = None, parent=None):
        super().__init__(parent)
        self._t = t_func or (lambda x: x)
        global _current_t
        _current_t = self._t
        self._current_path: Optional[str] = None
        self._pending_load_path: Optional[str] = None
        self._load_timer = QTimer(self)
        self._load_timer.setSingleShot(True)
        self._load_timer.timeout.connect(self._flush_pending_load)
        self._setup_ui()

    # ─── UI 搭建 ───────────────────────────────────────
    def _setup_ui(self):
        card_layout = QVBoxLayout(self)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        # Title row
        title_row = QHBoxLayout()
        self._title_label = TitleLabel(self._t("Prompt Preview"))
        title_row.addWidget(self._title_label, 1)

        self._edit_btn = QPushButton(self._t("Edit"))
        self._edit_btn.setIcon(FIF.EDIT)
        self._edit_btn.setMinimumWidth(88)
        self._edit_btn.clicked.connect(self._on_edit_clicked)
        self._edit_btn.setEnabled(False)
        title_row.addWidget(self._edit_btn)
        card_layout.addLayout(title_row)

        card_layout.addWidget(_divider())

        # 文件名
        self._filename_label = _dim_label(self._t("Select a prompt file to preview"))
        card_layout.addWidget(self._filename_label)

        # Scroll area for content
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._content_widget = QWidget(scroll)
        self._content_layout = QVBoxLayout(self._content_widget)
        self._content_layout.setContentsMargins(0, 4, 0, 4)
        self._content_layout.setSpacing(8)
        scroll.setWidget(self._content_widget)
        scroll.enableTransparentBackground()
        card_layout.addWidget(scroll, 1)

    def apply_theme(self):
        """主题切换后重建本面板的局部样式。"""
        target_path = self._pending_load_path or self._current_path
        if target_path:
            self.load_file(target_path)

    def refresh_ui_texts(self):
        """语言切换后刷新固定文案，并按当前文件重绘内容。"""
        global _current_t
        _current_t = self._t
        self._title_label.setText(self._t("Prompt Preview"))
        self._edit_btn.setText(self._t("Edit"))
        target_path = self._pending_load_path or self._current_path
        if target_path:
            self.load_file(target_path)
        else:
            self.clear()

    # ─── 清空 ──────────────────────────────────────────
    def _clear_content(self):
        clear_layout(self._content_layout)

    def _cancel_pending_load(self):
        self._pending_load_path = None
        if self._load_timer.isActive():
            self._load_timer.stop()

    def _flush_pending_load(self):
        if sip.isdeleted(self):
            return
        path = self._pending_load_path
        self._pending_load_path = None
        if path:
            self.load_file(path)

    def schedule_load_file(self, file_path: str, delay_ms: int = 35):
        """防抖加载提示词预览，合并快速连点或长按方向键时的中间切换。"""
        if not file_path:
            self.clear()
            return
        if delay_ms <= 0:
            self.load_file(file_path)
            return
        self._pending_load_path = file_path
        self._filename_label.setText(os.path.basename(file_path))
        self._edit_btn.setEnabled(os.path.isfile(file_path))
        self._load_timer.start(delay_ms)

    # ─── 外部调用：加载文件 ─────────────────────────────
    def load_file(self, file_path: str):
        """加载 prompt 文件并展示预览。"""
        self._cancel_pending_load()
        self._current_path = file_path
        self._content_widget.setUpdatesEnabled(False)
        try:
            self._clear_content()
            self._edit_btn.setEnabled(bool(file_path))

            if not file_path or not os.path.isfile(file_path):
                self._edit_btn.setEnabled(False)
                self._filename_label.setText(self._t("File not found"))
                return

            self._filename_label.setText(os.path.basename(file_path))

            # 尝试解析
            data = self._try_load(file_path)
            if data is not None and self._is_structured(data):
                self._render_structured(data)
            else:
                self._render_raw(file_path)
        finally:
            self._content_widget.setUpdatesEnabled(True)

    def clear(self):
        self._cancel_pending_load()
        self._current_path = None
        self._content_widget.setUpdatesEnabled(False)
        try:
            self._clear_content()
            self._edit_btn.setEnabled(False)
            self._filename_label.setText(self._t("Select a prompt file to preview"))
        finally:
            self._content_widget.setUpdatesEnabled(True)

    # ─── 解析 ──────────────────────────────────────────
    @staticmethod
    def _try_load(path: str) -> Optional[dict]:
        ext = os.path.splitext(path)[1].lower()
        try:
            with open(path, "r", encoding="utf-8") as f:
                if ext in (".yaml", ".yml"):
                    try:
                        import yaml
                        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
                        return yaml.load(f, Loader=loader)
                    except ImportError:
                        return None
                else:
                    return json.load(f)
        except Exception:
            return None

    @staticmethod
    def _is_structured(data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        if _is_colorizer_structured(data):
            return True
        # 只要存在以下任一关键字段就认为是结构化的。
        return any(
            key in data
            for key in (
                "system_prompt",
                "glossary",
                "project_data",
                "style_guide",
                "translation_rules",
            )
        )

    # ─── 结构化渲染 ────────────────────────────────────
    def _render_structured(self, data: dict):
        layout = self._content_layout

        if _is_colorizer_structured(data):
            self._render_colorizer_structured(data)
            return

        # 1. System prompt
        system_prompt = data.get("system_prompt")
        if isinstance(system_prompt, str) and system_prompt.strip():
            layout.addWidget(_section_label(self._t("System Prompt"), _prompt_icon("system_prompt")))
            layout.addWidget(_body_label(system_prompt.strip()))
            layout.addWidget(_divider())

        # 2. Project data
        project = data.get("project_data")
        if isinstance(project, dict):
            title = project.get("title")
            term = project.get("terminology")
            has_project_content = bool(title) or (isinstance(term, dict) and term)
            if has_project_content:
                if title:
                    project_text = self._t("Project") + f": {title}"
                else:
                    project_text = self._t("Project Data")
                layout.addWidget(_section_label(project_text, _prompt_icon("project_title")))

            if isinstance(term, dict) and term:
                layout.addWidget(_dim_label(self._t("Terminology") + f" ({len(term)})"))
                entries = [{"original": k, "translation": v} for k, v in term.items()]
                layout.addWidget(_make_glossary_table(entries))

            if has_project_content:
                layout.addWidget(_divider())

        # 3. Style Guide
        sg = data.get("style_guide")
        if isinstance(sg, list) and sg:
            layout.addWidget(_section_label(self._t("Style Guide"), _prompt_icon("style_guide")))
            for item in sg:
                layout.addWidget(_body_label("• " + str(item)))
            layout.addWidget(_divider())

        # 4. Translation Rules
        tr = data.get("translation_rules")
        if isinstance(tr, list) and tr:
            layout.addWidget(
                _section_label(self._t("Translation Rules"), _prompt_icon("translation_rules"))
            )
            for item in tr:
                layout.addWidget(_body_label("• " + str(item)))
            layout.addWidget(_divider())

        # 5. Glossary (auto-extracted)
        glossary = data.get("glossary")
        if isinstance(glossary, dict) and glossary:
            total = sum(len(v) for v in glossary.values() if isinstance(v, list))
            layout.addWidget(
                _section_label(self._t("Glossary") + f" ({total})", _prompt_icon("glossary"))
            )

            if total <= 0:
                layout.addWidget(_dim_label(self._t("No glossary entries")))
                layout.addWidget(_divider())
            else:
                glossary_tab_container = CardWidget(self._content_widget)
                glossary_tab_layout = QVBoxLayout(glossary_tab_container)
                glossary_tab_layout.setContentsMargins(10, 10, 10, 10)
                glossary_tab_layout.setSpacing(8)
                glossary_segmented = SegmentedWidget(glossary_tab_container)
                glossary_stack = PopUpAniStackedWidget(glossary_tab_container)
                glossary_tab_layout.addWidget(glossary_segmented)
                glossary_tab_layout.addWidget(glossary_stack, 1)

                ordered_categories: list[tuple[str, str, list]] = []
                for cat_key in _GLOSSARY_CATEGORIES:
                    entries = glossary.get(cat_key, [])
                    if isinstance(entries, list) and entries:
                        ordered_categories.append((cat_key, self._t(cat_key), entries))

                standard_keys = set(_GLOSSARY_CATEGORIES)
                for cat_key, entries in glossary.items():
                    if cat_key in standard_keys:
                        continue
                    if isinstance(entries, list) and entries:
                        ordered_categories.append((cat_key, str(cat_key), entries))

                stack_ref = weakref.ref(glossary_stack)
                seg_ref = weakref.ref(glossary_segmented)
                lazy_builders: dict[int, tuple[weakref.ReferenceType, list]] = {}

                def _ensure_tab_populated(index: int):
                    pending = lazy_builders.pop(index, None)
                    if pending is None:
                        return
                    page_ref, pending_entries = pending
                    page = page_ref()
                    if page is None or sip.isdeleted(page):
                        return
                    page_layout = page.layout()
                    if page_layout is not None and page_layout.count() == 0:
                        page_layout.addWidget(_make_glossary_entry_table(pending_entries))

                def _activate_glossary_tab(checked=False, key="", index=0):
                    del checked
                    stack = stack_ref()
                    seg = seg_ref()
                    if stack is None or sip.isdeleted(stack):
                        return
                    _ensure_tab_populated(index)
                    stack.setCurrentIndex(index)
                    if seg is not None and not sip.isdeleted(seg):
                        seg.setCurrentItem(key)

                for cat_key, display_name, entries in ordered_categories:
                    tab_page = SimpleCardWidget(glossary_stack)
                    tab_lay = QVBoxLayout(tab_page)
                    tab_lay.setContentsMargins(4, 4, 4, 4)
                    route_key = f"glossary_{cat_key}"
                    page_index = glossary_stack.count()
                    if page_index == 0:
                        tab_lay.addWidget(_make_glossary_entry_table(entries))
                    else:
                        lazy_builders[page_index] = (weakref.ref(tab_page), entries)
                    glossary_stack.addWidget(tab_page)
                    glossary_segmented.addItem(
                        route_key,
                        f"{display_name} ({len(entries)})",
                        onClick=lambda checked=False, key=route_key, index=page_index: _activate_glossary_tab(
                            checked, key, index
                        ),
                        icon=_glossary_category_icon(cat_key),
                    )
                    if page_index == 0:
                        glossary_stack.setCurrentIndex(page_index)
                        glossary_segmented.setCurrentItem(route_key)

                glossary_tab_container.setMinimumHeight(200)
                layout.addWidget(glossary_tab_container)
                layout.addWidget(_divider())

        layout.addStretch()

    # ─── 原始文本渲染 ──────────────────────────────────
    def _render_raw(self, file_path: str):
        layout = self._content_layout
        raw_card = SimpleCardWidget(self._content_widget)
        raw_layout = QVBoxLayout(raw_card)
        raw_layout.setContentsMargins(12, 10, 12, 12)
        raw_layout.setSpacing(8)
        raw_layout.addWidget(_dim_label(self._t("Unrecognized format – showing raw content")))
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                raw = f.read()
        except Exception as e:
            raw = self._t("Error reading file: {error}", error=e)

        text_edit = _styled_text_edit(raw, read_only=True)
        raw_layout.addWidget(text_edit, 1)
        layout.addWidget(raw_card, 1)

    # ─── 编辑按钮 ──────────────────────────────────────
    def _on_edit_clicked(self):
        target_path = self._pending_load_path or self._current_path
        if target_path:
            self.edit_requested.emit(target_path)

    def _render_colorizer_structured(self, data: dict):
        layout = self._content_layout

        prompt_text = data.get("ai_colorizer_prompt")
        if prompt_text:
            layout.addWidget(_section_label(self._t("Prompt Text"), _prompt_icon("prompt_text")))
            layout.addWidget(_body_label(str(prompt_text)))
            layout.addWidget(_divider())

        rules = data.get("colorization_rules")
        if isinstance(rules, list) and rules:
            layout.addWidget(
                _section_label(self._t("Colorization Rules"), _prompt_icon("colorization_rules"))
            )
            for item in rules:
                layout.addWidget(_body_label("• " + str(item)))
            layout.addWidget(_divider())

        reference_images = _normalize_reference_images(data.get("reference_images"))
        if reference_images:
            layout.addWidget(
                _section_label(
                    self._t("Reference Images") + f" ({len(reference_images)})",
                    _prompt_icon("reference_images"),
                )
            )
            layout.addWidget(_make_reference_images_table(reference_images, editable=False))

        layout.addStretch()


# ─────────────────────────────────────────────────────────
# 可编辑 glossary 表格（支持增删行）
# ─────────────────────────────────────────────────────────
def _make_editable_glossary_table(entries: List[Dict[str, str]]) -> QTableWidget:
    """生成一个可编辑的 original → translation 表。"""
    table = QTableWidget()
    table.setBorderVisible(True)
    table.setBorderRadius(8)
    table.setRowCount(len(entries))
    table.setColumnCount(2)
    table.setHorizontalHeaderLabels([_current_t("Original"), _current_t("Translation")])
    table.horizontalHeader().setStretchLastSection(True)
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)

    for row, entry in enumerate(entries):
        table.setItem(row, 0, QTableWidgetItem(entry.get("original", "")))
        table.setItem(row, 1, QTableWidgetItem(entry.get("translation", "")))

    row_h = 28
    table.verticalHeader().setDefaultSectionSize(row_h)
    return table


def _set_basic_glossary_row(table: QTableWidget, row: int, entry: Dict[str, Any]):
    normalized = {
        "original": str(entry.get("original", "")).strip(),
        "translation": str(entry.get("translation", "")).strip(),
    }
    table.setItem(row, 0, QTableWidgetItem(normalized["original"]))
    table.setItem(row, 1, QTableWidgetItem(normalized["translation"]))


def _get_basic_glossary_row(table: QTableWidget, row: int) -> Dict[str, str]:
    if row < 0 or row >= table.rowCount():
        return {"original": "", "translation": ""}
    return {
        "original": (table.item(row, 0) or QTableWidgetItem("")).text().strip(),
        "translation": (table.item(row, 1) or QTableWidgetItem("")).text().strip(),
    }


def _styled_text_edit(text: str = "", read_only: bool = False) -> QPlainTextEdit:
    """统一风格的文本编辑框。"""
    te = QPlainTextEdit()
    te.setPlainText(text)
    te.setReadOnly(read_only)
    te.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    te.setTabStopDistance(28)
    te.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    return te

class GlossaryEntryDialog(FluentSecondaryDialog):
    def __init__(
        self,
        entry: Optional[Dict[str, Any]] = None,
        category: str = "Person",
        available_categories: Optional[List[str]] = None,
        t_func: Callable = None,
        parent=None,
    ):
        super().__init__(parent)
        self._t = t_func or (lambda x: x)
        self._is_new_entry = entry is None
        self._entry = normalize_glossary_entry(entry or {"aliases": []})
        self._last_auto_alias_original = ""
        self._category = category if category else "Person"
        category_options = available_categories or list(_GLOSSARY_CATEGORIES)
        self._available_categories = list(dict.fromkeys([*category_options, self._category]))
        self._setup_ui()

    def _setup_ui(self):
        self.setMinimumSize(620, 560)
        self.resize(700, 720)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        self._title_label = TitleLabel("")
        root.addWidget(self._title_label)
        root.addWidget(_divider())

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget(scroll)
        form = QVBoxLayout(content)
        form.setContentsMargins(2, 2, 8, 2)
        form.setSpacing(10)

        form.addWidget(_dim_label(self._t("Category")))
        self._category_combo = QComboBox()
        for item in self._available_categories:
            self._category_combo.addItem(self._t(item), userData=item)
        combo_index = self._category_combo.findData(self._category)
        if combo_index >= 0:
            self._category_combo.setCurrentIndex(combo_index)
        self._category_combo.currentIndexChanged.connect(self._sync_category_ui)
        form.addWidget(self._category_combo)

        form.addWidget(_dim_label(self._t("Original")))
        self._original_edit = QLineEdit()
        self._original_edit.setText(self._entry.get("original", ""))
        form.addWidget(self._original_edit)

        form.addWidget(_dim_label(self._t("Aliases")))
        rows = alias_rows(self._entry)
        if self._is_new_entry and not rows:
            rows = [{"original": "", "text": "", "condition": ""}]
        self._aliases_table = self._make_alias_table(rows)
        self._aliases_table.setMinimumHeight(190)
        form.addWidget(self._aliases_table)
        form.addLayout(
            self._table_buttons(
                self._aliases_table,
                add_text=self._t("Add Alias"),
                delete_text=self._t("Delete Alias"),
                duplicate_text=self._t("Add Translation"),
            )
        )
        self._original_edit.textChanged.connect(self._sync_new_alias_original)
        self._sync_new_alias_original(self._original_edit.text())

        self._overwrite_box = CheckBox(self._t("Allow AI additions"), content)
        self._overwrite_box.setChecked(self._entry.get("overwrite") is True)
        install_hover_hint(
            self._overwrite_box,
            self._t("AI may append extracted aliases to this term"),
        )
        form.addWidget(self._overwrite_box)

        form.addWidget(_divider())
        form.addWidget(_dim_label(self._t("Description")))
        self._description_edit = _styled_text_edit(self._entry.get("description", ""))
        self._description_edit.setMinimumHeight(110)
        form.addWidget(self._description_edit)
        form.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton(self._t("Cancel"))
        cancel_btn.setIcon(FIF.CANCEL)
        cancel_btn.setFixedWidth(100)
        cancel_btn.clicked.connect(self.reject)

        save_btn = PrimaryPushButton(self._t("Save"))
        save_btn.setIcon(FIF.SAVE)
        save_btn.setFixedWidth(100)
        save_btn.clicked.connect(self.accept)

        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        root.addLayout(btn_row)
        self._sync_category_ui()

    @staticmethod
    def _make_alias_table(values: List[Dict[str, Any]]) -> QTableWidget:
        table = QTableWidget()
        table.setBorderVisible(True)
        table.setBorderRadius(8)
        table.setColumnCount(3)
        table.setHorizontalHeaderLabels(
            [_current_t("Alias Original"), _current_t("Translation"), _current_t("Condition")]
        )
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.setRowCount(len(values))
        for row, value in enumerate(values):
            table.setItem(row, 0, QTableWidgetItem(str(value.get("original", ""))))
            table.setItem(row, 1, QTableWidgetItem(str(value.get("text", ""))))
            table.setItem(row, 2, QTableWidgetItem(str(value.get("condition", ""))))
        return table

    def _table_buttons(
        self,
        table: QTableWidget,
        *,
        add_text: str,
        delete_text: str,
        duplicate_text: Optional[str] = None,
    ) -> QHBoxLayout:
        row = QHBoxLayout()
        add_btn = QPushButton(add_text)
        add_btn.setIcon(FIF.ADD)
        add_btn.clicked.connect(lambda checked=False, t=table: self._add_pair_row(t))
        row.addWidget(add_btn)
        if duplicate_text:
            duplicate_btn = QPushButton(duplicate_text)
            duplicate_btn.setIcon(FIF.ADD)
            duplicate_btn.clicked.connect(
                lambda checked=False, t=table: self._add_alias_translation_row(t)
            )
            row.addWidget(duplicate_btn)
        up_btn = ToolButton(FIF.UP)
        up_btn.setToolTip(self._t("Move Up"))
        up_btn.clicked.connect(lambda checked=False, t=table: self._move_pair_row(t, -1))
        row.addWidget(up_btn)
        down_btn = ToolButton(FIF.DOWN)
        down_btn.setToolTip(self._t("Move Down"))
        down_btn.clicked.connect(lambda checked=False, t=table: self._move_pair_row(t, 1))
        row.addWidget(down_btn)
        delete_btn = QPushButton(delete_text)
        delete_btn.setIcon(FIF.DELETE)
        delete_btn.clicked.connect(lambda checked=False, t=table: self._delete_pair_row(t))
        row.addWidget(delete_btn)
        row.addStretch()
        return row

    @staticmethod
    def _add_pair_row(table: QTableWidget):
        row = table.rowCount()
        table.insertRow(row)
        for column in range(table.columnCount()):
            table.setItem(row, column, QTableWidgetItem(""))
        table.setCurrentCell(row, 0)
        table.editItem(table.item(row, 0))

    @staticmethod
    def _add_alias_translation_row(table: QTableWidget):
        source_row = table.currentRow()
        if source_row < 0:
            source_row = table.rowCount() - 1
        alias_original = ""
        if source_row >= 0:
            alias_original = (
                table.item(source_row, 0) or QTableWidgetItem("")
            ).text().strip()
        row = source_row + 1
        table.insertRow(row)
        table.setItem(row, 0, QTableWidgetItem(alias_original))
        table.setItem(row, 1, QTableWidgetItem(""))
        table.setItem(row, 2, QTableWidgetItem(""))
        table.setCurrentCell(row, 1)
        table.editItem(table.item(row, 1))

    @staticmethod
    def _delete_pair_row(table: QTableWidget):
        row = table.currentRow()
        if row >= 0:
            table.removeRow(row)

    @staticmethod
    def _move_pair_row(table: QTableWidget, direction: int):
        row = table.currentRow()
        target = row + direction
        if row < 0 or target < 0 or target >= table.rowCount():
            return
        values = []
        for col in range(table.columnCount()):
            values.append((table.item(row, col) or QTableWidgetItem("")).text())
        target_values = []
        for col in range(table.columnCount()):
            target_values.append((table.item(target, col) or QTableWidgetItem("")).text())
        for col, value in enumerate(target_values):
            table.setItem(row, col, QTableWidgetItem(value))
        for col, value in enumerate(values):
            table.setItem(target, col, QTableWidgetItem(value))
        table.selectRow(target)

    @staticmethod
    def _collect_alias_rows(table: QTableWidget) -> List[Dict[str, str]]:
        values = []
        for row in range(table.rowCount()):
            original = (table.item(row, 0) or QTableWidgetItem("")).text().strip()
            translation = (table.item(row, 1) or QTableWidgetItem("")).text().strip()
            condition = (table.item(row, 2) or QTableWidgetItem("")).text().strip()
            if original or translation or condition:
                values.append(
                    {"original": original, "text": translation, "condition": condition}
                )
        return values

    def _sync_new_alias_original(self, original: str):
        if not self._is_new_entry or self._aliases_table.rowCount() <= 0:
            return
        item = self._aliases_table.item(0, 0)
        if item is None:
            item = QTableWidgetItem("")
            self._aliases_table.setItem(0, 0, item)
        if item.text().strip() not in ("", self._last_auto_alias_original):
            return
        self._last_auto_alias_original = original.strip()
        item.setText(self._last_auto_alias_original)

    def _current_category(self) -> str:
        category = self._category_combo.currentData()
        if not isinstance(category, str) or not category:
            return self._category
        return category

    def _sync_category_ui(self):
        title_text = self._t(self._current_category()) + " · " + self._t("Edit")
        self.setWindowTitle(title_text)
        self._title_label.setText(title_text)

    def get_entry(self) -> Dict[str, Any]:
        entry = dict(self._entry)
        original = self._original_edit.text().strip()
        entry.update({
            "original": original,
            "aliases": aliases_from_rows(
                self._collect_alias_rows(self._aliases_table),
                original,
            ),
            "overwrite": self._overwrite_box.isChecked(),
            "description": self._description_edit.toPlainText().strip(),
            "_has_overwrite": True,
            "_description_key": "description",
        })
        return entry

    def get_category(self) -> str:
        return self._current_category()


class PromptEditorDialog(FluentSecondaryDialog):
    """
    弹窗式编辑器，支持两种模式：
    - 模板编辑 (Tab 1): 结构化表单编辑各字段
    - 自由编辑 (Tab 2): 直接编辑原始文本
    不符合格式的文件只显示自由编辑 Tab。
    """

    def __init__(self, file_path: str, t_func: Callable = None, parent=None):
        super().__init__(parent)
        self._t = t_func or (lambda x: x)
        global _current_t
        _current_t = self._t
        self._file_path = file_path
        self._original_content = ""
        self._data: Optional[dict] = None  # 解析后的结构化数据
        self._is_structured = False
        self._template_dirty = False  # 模板 tab 是否有修改
        self._free_dirty = False  # 自由 tab 是否有修改
        self._was_saved = False

        # 模板编辑的控件引用
        self._system_prompt_edit: Optional[QPlainTextEdit] = None
        self._style_guide_edit: Optional[QPlainTextEdit] = None
        self._rules_edit: Optional[QPlainTextEdit] = None
        self._term_table: Optional[QTableWidget] = None
        self._title_edit = None
        self._glossary_tables: Dict[str, QTableWidget] = {}
        self._glossary_tab_segmented: Optional[SegmentedWidget] = None
        self._glossary_tab_stack: Optional[PopUpAniStackedWidget] = None
        self._glossary_tab_pages: Dict[str, QWidget] = {}

        self._setup_ui()
        self._load_file()

    # ─── UI ────────────────────────────────────────────
    def _setup_ui(self):
        self.setWindowTitle(self._t("Edit Prompt") + f" – {os.path.basename(self._file_path)}")
        self.setMinimumSize(680, 480)
        self.resize(1000, 700)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header_card = CardWidget(self)
        hdr = QHBoxLayout(header_card)
        hdr.setContentsMargins(16, 12, 16, 12)
        hdr.setSpacing(10)
        title = TitleLabel(self._t("Edit Prompt"), header_card)
        hdr.addWidget(title, 1)
        file_label = _dim_label(os.path.basename(self._file_path))
        file_label.setParent(header_card)
        hdr.addWidget(file_label)
        root.addWidget(header_card)

        # Tabs
        self._tab_segmented = SegmentedWidget(self)
        self._tab_stack = PopUpAniStackedWidget(self)
        root.addWidget(self._tab_segmented)
        root.addWidget(self._tab_stack, 1)

        # Status
        self._status = _dim_label("")
        root.addWidget(self._status)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._cancel_btn = QPushButton(self._t("Cancel"))
        self._cancel_btn.setIcon(FIF.CANCEL)
        self._cancel_btn.setFixedWidth(100)
        self._cancel_btn.clicked.connect(self.reject)

        self._save_btn = PrimaryPushButton(self._t("Save"))
        self._save_btn.setIcon(FIF.SAVE)
        self._save_btn.setFixedWidth(100)
        self._save_btn.clicked.connect(self._save)

        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._save_btn)
        root.addLayout(btn_row)

    # ─── 加载 ──────────────────────────────────────────
    def _load_file(self):
        try:
            with open(self._file_path, "r", encoding="utf-8") as f:
                self._original_content = f.read()
        except Exception as e:
            self._original_content = ""
            self._status.setText(self._t("Error: {error}", error=e))

        # 尝试解析
        self._data = PromptPreviewPanel._try_load(self._file_path)
        self._is_structured = (
            self._data is not None and PromptPreviewPanel._is_structured(self._data)
        )

        if self._is_structured:
            self._build_template_tab()

        self._build_free_tab()
        self._status.setText(self._t("Loaded successfully"))

    # ─── 模板编辑 Tab ──────────────────────────────────
    def _build_template_tab(self):
        page = QScrollArea(self._tab_stack)
        page.setWidgetResizable(True)
        page.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget(page)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # 保存 layout 引用，供动态添加字段用
        self._template_layout = layout
        self._template_sections_layout = QVBoxLayout()
        self._template_sections_layout.setContentsMargins(0, 0, 0, 0)
        self._template_sections_layout.setSpacing(10)
        # 带 stretch：对话框放大时多余空间进入各字段区（编辑框跟着长）
        layout.addLayout(self._template_sections_layout, 1)
        # 有序容器列表 [(key, container_widget), ...]
        self._section_containers: list = []

        data = self._data

        # System prompt
        if isinstance(data, dict) and "system_prompt" in data:
            self._insert_section("system_prompt", text=str(data.get("system_prompt") or ""))

        # Project title
        project = data.get("project_data")
        if isinstance(project, dict):
            title = str(project.get("title", "")).strip()
            if title:
                self._insert_section("project_title", title=title)

            # Terminology
            term = project.get("terminology")
            if isinstance(term, dict):
                self._insert_section("terminology", term=term)

        # Style Guide
        sg = data.get("style_guide")
        if isinstance(sg, list):
            self._insert_section("style_guide", rules=sg)

        # Translation Rules
        tr = data.get("translation_rules")
        if isinstance(tr, list):
            self._insert_section("translation_rules", rules=tr)

        # Glossary
        glossary = data.get("glossary")
        if isinstance(glossary, dict):
            self._insert_section("glossary", glossary=glossary)

        # ── "+ 添加字段" 按钮 ──
        self._add_section_btn = QPushButton(self._t("Add Section"))
        self._add_section_btn.setIcon(FIF.ADD)
        self._add_section_btn.clicked.connect(self._show_add_section_menu)
        layout.addWidget(self._add_section_btn)

        layout.addStretch()
        page.setWidget(content)
        page.enableTransparentBackground()
        route_key = "template_edit"
        page_index = self._tab_stack.count()
        self._tab_stack.addWidget(page)
        self._tab_segmented.addItem(
            route_key,
            self._t("Template Edit"),
            onClick=lambda checked=False: (
                self._tab_stack.setCurrentIndex(page_index),
                self._tab_segmented.setCurrentItem(route_key),
            ),
            icon=_prompt_icon("template_edit"),
        )
        self._tab_stack.setCurrentIndex(page_index)
        self._tab_segmented.setCurrentItem(route_key)

    # ─── 容器创建 & 操作栏 ─────────────────────────────
    _SECTION_META = {
        "system_prompt": "System Prompt",
        "project_title": "Project Title",
        "terminology": "Terminology",
        "style_guide": "Style Guide",
        "translation_rules": "Translation Rules",
        "glossary": "Glossary",
    }

    def _make_section_container(self, key: str) -> tuple:
        """创建带操作栏的容器 Widget，返回 (container, body_layout)。"""
        label = self._SECTION_META.get(key, key)
        container = SimpleCardWidget(self)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        # 标题行
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        title_lbl = _section_label(self._t(label), _prompt_icon(key))
        header.addWidget(title_lbl)
        header.addStretch()

        btn_up = ToolButton(container)
        btn_up.setIcon(FIF.UP)
        btn_up.setFixedSize(28, 28)
        btn_up.clicked.connect(lambda checked=False, c=container: self._request_move_section(c, -1))
        install_hover_hint(btn_up, self._t("Move Up"))

        btn_down = ToolButton(container)
        btn_down.setIcon(FIF.DOWN)
        btn_down.setFixedSize(28, 28)
        btn_down.clicked.connect(lambda checked=False, c=container: self._request_move_section(c, 1))
        install_hover_hint(btn_down, self._t("Move Down"))

        btn_del = ToolButton(container)
        btn_del.setIcon(FIF.DELETE)
        btn_del.setFixedSize(28, 28)
        btn_del.clicked.connect(lambda: self._remove_section(container, key))
        install_hover_hint(btn_del, self._t("Delete"))
        container._move_up_button = btn_up
        container._move_down_button = btn_down

        header.addWidget(btn_up)
        header.addWidget(btn_down)
        header.addWidget(btn_del)
        outer.addLayout(header)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        outer.addLayout(body, 1)
        outer.addWidget(_divider())

        return container, body

    # 各字段区在纵向多余空间中的分配权重（0 = 保持内容高度）
    _SECTION_STRETCHES = {
        "system_prompt": 3,
        "terminology": 2,
        "style_guide": 1,
        "translation_rules": 1,
        "glossary": 3,
    }

    def _section_stretch(self, key: str) -> int:
        return self._SECTION_STRETCHES.get(key, 0)

    def _insert_section(self, key: str, idx: int = -1, **kwargs):
        """创建并插入一个字段区域到 layout。"""
        container, body = self._make_section_container(key)

        # 根据 key 填充 body
        if key == "system_prompt":
            self._fill_system_prompt(body, kwargs.get("text", ""))
        elif key == "project_title":
            self._fill_project_title(body, kwargs.get("title", ""))
        elif key == "terminology":
            self._fill_terminology(body, kwargs.get("term", {}))
        elif key == "style_guide":
            self._fill_style_guide(body, kwargs.get("rules", []))
        elif key == "translation_rules":
            self._fill_translation_rules(body, kwargs.get("rules", []))
        elif key == "glossary":
            self._fill_glossary(body, kwargs.get("glossary", {}))

        section_layout = self._template_sections_layout
        if idx < 0:
            section_layout.addWidget(container, self._section_stretch(key))
            self._section_containers.append((key, container))
        else:
            section_layout.insertWidget(idx, container, self._section_stretch(key))
            self._section_containers.insert(idx, (key, container))
        self._refresh_section_move_buttons()

    # ─── 各字段的填充方法 ──────────────────────────────
    def _fill_system_prompt(self, layout: QVBoxLayout, text: str = ""):
        self._system_prompt_edit = _styled_text_edit(text)
        self._system_prompt_edit.setMinimumHeight(180)
        layout.addWidget(self._system_prompt_edit, 1)

    def _fill_project_title(self, layout: QVBoxLayout, title: str = ""):
        self._title_edit = QLineEdit()
        self._title_edit.setText(title)
        layout.addWidget(self._title_edit)

    def _fill_terminology(self, layout: QVBoxLayout, term: dict = None):
        if term is None:
            term = {}
        entries = [{"original": k, "translation": v} for k, v in term.items()]
        self._term_table = _make_editable_glossary_table(entries)
        self._term_table.setMinimumHeight(100)
        layout.addWidget(self._term_table, 1)

        btn_row = QHBoxLayout()
        add_btn = QPushButton(self._t("Add Row"))
        add_btn.setIcon(FIF.ADD)
        add_btn.clicked.connect(lambda: self._add_table_row(self._term_table, 2))
        up_btn = QPushButton(self._t("Move Up"))
        up_btn.setIcon(FIF.UP)
        up_btn.clicked.connect(lambda: self._move_table_row(self._term_table, -1))
        down_btn = QPushButton(self._t("Move Down"))
        down_btn.setIcon(FIF.DOWN)
        down_btn.clicked.connect(lambda: self._move_table_row(self._term_table, 1))
        del_btn = QPushButton(self._t("Delete Row"))
        del_btn.setIcon(FIF.DELETE)
        del_btn.clicked.connect(lambda: self._del_table_row(self._term_table))
        btn_row.addWidget(add_btn)
        btn_row.addWidget(up_btn)
        btn_row.addWidget(down_btn)
        btn_row.addWidget(del_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

    def _fill_style_guide(self, layout: QVBoxLayout, rules: list = None):
        layout.addWidget(_dim_label(self._t("One rule per line")))
        text = "\n".join(str(x) for x in rules) if rules else ""
        self._style_guide_edit = _styled_text_edit(text)
        self._style_guide_edit.setMinimumHeight(100)
        layout.addWidget(self._style_guide_edit, 1)

    def _fill_translation_rules(self, layout: QVBoxLayout, rules: list = None):
        layout.addWidget(_dim_label(self._t("One rule per line")))
        text = "\n".join(str(x) for x in rules) if rules else ""
        self._rules_edit = _styled_text_edit(text)
        self._rules_edit.setMinimumHeight(100)
        layout.addWidget(self._rules_edit, 1)

    def _fill_glossary(self, layout: QVBoxLayout, glossary: dict = None):
        if glossary is None:
            glossary = {}

        glossary_tabs = SimpleCardWidget(self)
        glossary_tabs_layout = QVBoxLayout(glossary_tabs)
        glossary_tabs_layout.setContentsMargins(10, 10, 10, 10)
        glossary_tabs_layout.setSpacing(8)
        self._glossary_tab_segmented = SegmentedWidget(glossary_tabs)
        self._glossary_tab_stack = PopUpAniStackedWidget(glossary_tabs)
        glossary_tabs_layout.addWidget(self._glossary_tab_segmented)
        glossary_tabs_layout.addWidget(self._glossary_tab_stack, 1)
        glossary_tabs.setMinimumHeight(220)
        self._glossary_tables = {}
        self._glossary_tab_pages = {}

        all_cats = list(dict.fromkeys(
            [c for c in _GLOSSARY_CATEGORIES if c in glossary] +
            [c for c in glossary if c not in _GLOSSARY_CATEGORIES]
        ))
        if not all_cats:
            all_cats = list(_GLOSSARY_CATEGORIES)

        for cat_key in all_cats:
            entries = glossary.get(cat_key, [])
            if not isinstance(entries, list):
                entries = []
            self._add_glossary_category_tab(cat_key, entries)

        layout.addWidget(glossary_tabs, 1)

    def _glossary_tab_title(self, cat_key: str, count: int) -> str:
        return f"{self._t(cat_key)} ({count})"

    def _glossary_category_options(self) -> List[str]:
        categories = list(_GLOSSARY_CATEGORIES)
        for cat_key in self._glossary_tables:
            if cat_key not in categories:
                categories.append(cat_key)
        return categories

    def _add_glossary_category_tab(self, cat_key: str, entries: Optional[List[Dict[str, Any]]] = None) -> QTableWidget:
        if self._glossary_tab_segmented is None or self._glossary_tab_stack is None:
            raise RuntimeError("Glossary tab widget is not initialized")

        if cat_key in self._glossary_tables:
            return self._glossary_tables[cat_key]

        normalized_entries = entries if isinstance(entries, list) else []
        tab_page = SimpleCardWidget(self._glossary_tab_stack)
        tab_lay = QVBoxLayout(tab_page)
        tab_lay.setContentsMargins(6, 6, 6, 6)
        tab_lay.setSpacing(6)

        tbl = _make_glossary_entry_table(
            normalized_entries,
            editable=True,
        )
        tbl.itemDoubleClicked.connect(
            lambda item, category=cat_key, t=tbl: self._edit_glossary_row(
                category, t, item.row()
            )
        )
        tab_lay.addWidget(_dim_label(self._t("Double-click a row to edit details")))

        tbl.setMinimumHeight(120)
        self._glossary_tables[cat_key] = tbl
        self._glossary_tab_pages[cat_key] = tab_page
        tab_lay.addWidget(tbl)

        g_btn_row = QHBoxLayout()
        add_btn = QPushButton(self._t("Add Row"))
        add_btn.setIcon(FIF.ADD)
        g_btn_row.addWidget(add_btn)
        add_btn.clicked.connect(
            lambda checked=False, category=cat_key, t=tbl: self._add_glossary_row(category, t)
        )
        edit_btn = QPushButton(self._t("Edit"))
        edit_btn.setIcon(FIF.EDIT)
        edit_btn.clicked.connect(
            lambda checked=False, category=cat_key, t=tbl: self._edit_selected_glossary_row(
                category, t
            )
        )
        g_btn_row.addWidget(edit_btn)
        move_up_btn = QPushButton(self._t("Move Up"))
        move_up_btn.setIcon(FIF.UP)
        move_up_btn.clicked.connect(lambda checked=False, t=tbl: self._move_table_row(t, -1))
        g_btn_row.addWidget(move_up_btn)
        move_down_btn = QPushButton(self._t("Move Down"))
        move_down_btn.setIcon(FIF.DOWN)
        move_down_btn.clicked.connect(lambda checked=False, t=tbl: self._move_table_row(t, 1))
        g_btn_row.addWidget(move_down_btn)
        del_btn = QPushButton(self._t("Delete Row"))
        del_btn.setIcon(FIF.DELETE)
        del_btn.clicked.connect(lambda checked=False, category=cat_key, t=tbl: self._delete_glossary_row(category, t))
        g_btn_row.addWidget(del_btn)
        g_btn_row.addStretch()
        tab_lay.addLayout(g_btn_row)

        route_key = f"glossary_{cat_key}"
        page_index = self._glossary_tab_stack.count()
        self._glossary_tab_stack.addWidget(tab_page)
        self._glossary_tab_segmented.addItem(
            route_key,
            self._glossary_tab_title(cat_key, tbl.rowCount()),
            onClick=lambda checked=False, key=route_key, index=page_index: (
                self._glossary_tab_stack.setCurrentIndex(index),
                self._glossary_tab_segmented.setCurrentItem(key),
            ),
            icon=_glossary_category_icon(cat_key),
        )
        if page_index == 0:
            self._glossary_tab_stack.setCurrentIndex(page_index)
            self._glossary_tab_segmented.setCurrentItem(route_key)
        return tbl

    def _ensure_glossary_category_tab(self, cat_key: str) -> QTableWidget:
        if cat_key in self._glossary_tables:
            return self._glossary_tables[cat_key]
        table = self._add_glossary_category_tab(cat_key, [])
        self._refresh_glossary_tab_titles()
        return table

    def _refresh_glossary_tab_titles(self):
        if self._glossary_tab_segmented is None:
            return
        for cat_key in self._glossary_tab_pages:
            row_count = self._glossary_tables.get(cat_key).rowCount() if cat_key in self._glossary_tables else 0
            self._glossary_tab_segmented.setItemText(
                f"glossary_{cat_key}",
                self._glossary_tab_title(cat_key, row_count),
            )

    def _delete_glossary_row(self, category: str, table: QTableWidget):
        self._del_table_row(table)
        if category in self._glossary_tables:
            self._refresh_glossary_tab_titles()

    def _apply_glossary_result(
        self,
        source_category: str,
        source_table: QTableWidget,
        source_row: Optional[int],
        dialog: GlossaryEntryDialog,
    ):
        target_category = dialog.get_category()
        entry = dialog.get_entry()
        target_table = self._ensure_glossary_category_tab(target_category)

        if source_row is not None and source_row >= 0 and source_category == target_category:
            _set_glossary_entry_row(
                target_table,
                source_row,
                entry,
            )
            target_table.selectRow(source_row)
        else:
            target_row = target_table.rowCount()
            target_table.insertRow(target_row)
            _set_glossary_entry_row(
                target_table,
                target_row,
                entry,
            )

            if source_row is not None and source_row >= 0:
                source_table.removeRow(source_row)

            page = self._glossary_tab_pages.get(target_category)
            if page is not None and self._glossary_tab_stack is not None and self._glossary_tab_segmented is not None:
                self._glossary_tab_stack.setCurrentWidget(page)
                self._glossary_tab_segmented.setCurrentItem(f"glossary_{target_category}")
            target_table.selectRow(target_row)

        self._refresh_glossary_tab_titles()

    def _add_glossary_row(self, category: str, table: QTableWidget):
        dialog = GlossaryEntryDialog(
            category=category,
            available_categories=self._glossary_category_options(),
            t_func=self._t,
            parent=self,
        )
        if dialog.exec() != DialogCode.Accepted:
            return
        self._apply_glossary_result(category, table, None, dialog)

    def _edit_selected_glossary_row(self, category: str, table: QTableWidget):
        row = table.currentRow()
        if row < 0:
            return
        self._edit_glossary_row(category, table, row)

    def _edit_glossary_row(self, category: str, table: QTableWidget, row: int):
        if row < 0:
            return
        dialog = GlossaryEntryDialog(
            _get_glossary_entry_row(table, row),
            category=category,
            available_categories=self._glossary_category_options(),
            t_func=self._t,
            parent=self,
        )
        if dialog.exec() != DialogCode.Accepted:
            return
        self._apply_glossary_result(category, table, row, dialog)

    # ─── 字段操作：移动 & 删除 ─────────────────────────
    def _refresh_section_move_buttons(self):
        total = len(self._section_containers)
        for index, (_, container) in enumerate(self._section_containers):
            up_button = getattr(container, "_move_up_button", None)
            down_button = getattr(container, "_move_down_button", None)
            if up_button is not None:
                up_button.setEnabled(total > 1 and index > 0)
            if down_button is not None:
                down_button.setEnabled(total > 1 and index < total - 1)

    def _section_order_snapshot(self) -> List[str]:
        return [key for key, _ in self._section_containers]

    def _section_key_for_container(self, container: QWidget) -> str:
        for key, registered_container in self._section_containers:
            if registered_container is container:
                return key
        return "<unknown>"

    def _layout_section_order_snapshot(self) -> List[str]:
        order: List[str] = []
        layout = getattr(self, "_template_sections_layout", None)
        if layout is None:
            return order
        for index in range(layout.count()):
            item = layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if widget is None:
                continue
            order.append(self._section_key_for_container(widget))
        return order

    def _request_move_section(self, container: QWidget, direction: int):
        key = self._section_key_for_container(container)
        logger.info(
            "Prompt editor move button clicked: file=%s key=%s direction=%s order=%s layout=%s",
            self._file_path,
            key,
            direction,
            self._section_order_snapshot(),
            self._layout_section_order_snapshot(),
        )
        self._move_section(container, direction)

    def _reflow_section_widgets(self):
        layout = self._template_sections_layout
        logger.info(
            "Prompt editor reflow start: file=%s order=%s layout_before=%s",
            self._file_path,
            self._section_order_snapshot(),
            self._layout_section_order_snapshot(),
        )
        for _, widget in self._section_containers:
            layout.removeWidget(widget)
        for key, widget in self._section_containers:
            layout.addWidget(widget, self._section_stretch(key))
            widget.show()
        self._refresh_section_move_buttons()
        layout.invalidate()
        layout.activate()
        if self._tab_stack is not None:
            self._tab_stack.update()
        logger.info(
            "Prompt editor reflow end: file=%s order=%s layout_after=%s",
            self._file_path,
            self._section_order_snapshot(),
            self._layout_section_order_snapshot(),
        )

    def _move_section(self, container: QWidget, direction: int):
        """direction: -1=上移, +1=下移"""
        idx = None
        for i, (k, c) in enumerate(self._section_containers):
            if c is container:
                idx = i
                break
        if idx is None:
            logger.warning(
                "Prompt editor move ignored: file=%s container not found direction=%s order=%s",
                self._file_path,
                direction,
                self._section_order_snapshot(),
            )
            return
        new_idx = idx + direction
        if new_idx < 0 or new_idx >= len(self._section_containers):
            logger.info(
                "Prompt editor move ignored: file=%s key=%s from=%s to=%s order=%s",
                self._file_path,
                self._section_containers[idx][0],
                idx,
                new_idx,
                self._section_order_snapshot(),
            )
            return

        # 交换 list
        logger.info(
            "Prompt editor move apply: file=%s key=%s from=%s to=%s order_before=%s",
            self._file_path,
            self._section_containers[idx][0],
            idx,
            new_idx,
            self._section_order_snapshot(),
        )
        self._section_containers[idx], self._section_containers[new_idx] = \
            self._section_containers[new_idx], self._section_containers[idx]
        self._reflow_section_widgets()

    def _remove_section(self, container: QWidget, key: str):
        """删除字段区域并清空对应控件引用。"""
        # 从列表中移除
        self._section_containers = [(k, c) for k, c in self._section_containers if c is not container]

        # 从 layout 中移除
        self._template_sections_layout.removeWidget(container)
        delete_widget(container)
        self._refresh_section_move_buttons()

        # 清空控件引用
        if key == "system_prompt":
            self._system_prompt_edit = None
        elif key == "project_title":
            self._title_edit = None
        elif key == "terminology":
            self._term_table = None
        elif key == "style_guide":
            self._style_guide_edit = None
        elif key == "translation_rules":
            self._rules_edit = None
        elif key == "glossary":
            self._glossary_tables.clear()
            self._glossary_tab_segmented = None
            self._glossary_tab_stack = None
            self._glossary_tab_pages.clear()

    # ─── 添加字段菜单 ──────────────────────────────────
    _SECTION_DEFS = [
        ("system_prompt", "System Prompt"),
        ("project_title", "Project Title"),
        ("terminology", "Terminology"),
        ("style_guide", "Style Guide"),
        ("translation_rules", "Translation Rules"),
        ("glossary", "Glossary"),
    ]

    def _get_existing_sections(self) -> set:
        return {k for k, _ in self._section_containers}

    def _show_add_section_menu(self):
        menu = RoundMenu(parent=self)
        existing = self._get_existing_sections()
        has_items = False
        for key, label in self._SECTION_DEFS:
            if key not in existing:
                action = Action(_prompt_icon(key), self._t(label), self)
                action.triggered.connect(lambda checked=False, k=key: self._on_add_section(k))
                menu.addAction(action)
                has_items = True

        if not has_items:
            action = Action(self._t("All sections added"), self)
            action.setEnabled(False)
            menu.addAction(action)

        menu.exec(self._add_section_btn.mapToGlobal(
            self._add_section_btn.rect().topLeft()
        ))

    def _on_add_section(self, key: str):
        """在"添加字段"按钮上方插入新的字段区域。"""
        self._insert_section(key)

    # ─── 自由编辑 Tab ──────────────────────────────────
    def _build_free_tab(self):
        page = SimpleCardWidget(self._tab_stack)
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(12, 10, 12, 10)
        page_layout.setSpacing(6)
        page_layout.addWidget(_dim_label(self._t("Edit the raw file content directly")))
        self._free_editor = _styled_text_edit(self._original_content)
        page_layout.addWidget(self._free_editor, 1)
        route_key = "raw_edit"
        page_index = self._tab_stack.count()
        self._tab_stack.addWidget(page)
        self._tab_segmented.addItem(
            route_key,
            self._t("Raw Edit"),
            onClick=lambda checked=False: (
                self._tab_stack.setCurrentIndex(page_index),
                self._tab_segmented.setCurrentItem(route_key),
            ),
            icon=_prompt_icon("raw_edit"),
        )
        if page_index == 0:
            self._tab_stack.setCurrentIndex(page_index)
            self._tab_segmented.setCurrentItem(route_key)

    # ─── 表格行增删 ────────────────────────────────────
    @staticmethod
    def _add_table_row(table: QTableWidget, cols: int):
        row = table.rowCount()
        table.insertRow(row)
        for c in range(cols):
            table.setItem(row, c, QTableWidgetItem(""))

    @staticmethod
    def _del_table_row(table: QTableWidget):
        rows = sorted(set(idx.row() for idx in table.selectedIndexes()), reverse=True)
        if not rows:
            last = table.rowCount() - 1
            if last >= 0:
                rows = [last]
        for r in rows:
            table.removeRow(r)

    @staticmethod
    def _move_table_row(table: Optional[QTableWidget], direction: int) -> bool:
        if table is None or table.rowCount() <= 1:
            return False

        current_row = table.currentRow()
        if current_row < 0:
            selected_rows = sorted({index.row() for index in table.selectedIndexes()})
            if not selected_rows:
                return False
            current_row = selected_rows[0]

        target_row = current_row + direction
        if target_row < 0 or target_row >= table.rowCount():
            return False

        column_count = table.columnCount()
        current_items = [table.takeItem(current_row, col) for col in range(column_count)]
        target_items = [table.takeItem(target_row, col) for col in range(column_count)]

        for col, item in enumerate(target_items):
            if item is not None:
                table.setItem(current_row, col, item)
        for col, item in enumerate(current_items):
            if item is not None:
                table.setItem(target_row, col, item)

        table.clearSelection()
        table.selectRow(target_row)
        table.setCurrentCell(target_row, 0)
        return True

    # ─── 从模板收集数据 ────────────────────────────────
    def _collect_template_data(self) -> dict:
        """从模板编辑控件收集数据，并按当前 section 顺序重建结构。"""
        base_data = self._data if isinstance(self._data, dict) else {}
        managed_keys = {
            "system_prompt",
            "project_data",
            "style_guide",
            "translation_rules",
            "glossary",
            "output_format",
            "persona",
        }
        passthrough_items = [(key, value) for key, value in base_data.items() if key not in managed_keys]
        section_order = [key for key, _ in self._section_containers]
        data: Dict[str, Any] = {}

        base_project = base_data.get("project_data", {})
        if not isinstance(base_project, dict):
            base_project = {}
        passthrough_project_items = [
            (key, value)
            for key, value in base_project.items()
            if key not in {"title", "terminology", "character_list"}
        ]

        project_section_order = [key for key in section_order if key in {"project_title", "terminology"}]
        project_data: Optional[Dict[str, Any]] = None
        if project_section_order or passthrough_project_items:
            project_data = {}
            for key in project_section_order:
                if key == "project_title" and self._title_edit is not None:
                    project_data["title"] = self._title_edit.text()
                elif key == "terminology" and self._term_table is not None:
                    terms = {}
                    for row in range(self._term_table.rowCount()):
                        entry = _get_basic_glossary_row(self._term_table, row)
                        if entry["original"]:
                            terms[entry["original"]] = entry["translation"]
                    project_data["terminology"] = terms
            for key, value in passthrough_project_items:
                project_data[key] = value

        glossary_data: Optional[Dict[str, List[Dict[str, Any]]]] = None
        if "glossary" in section_order:
            glossary_data = {}
            for cat_key, tbl in self._glossary_tables.items():
                entries: List[Dict[str, Any]] = []
                for row in range(tbl.rowCount()):
                    entry = _get_glossary_entry_row(tbl, row)
                    if entry["original"]:
                        entries.append(serialize_glossary_entry(entry))
                # 保留空分类，避免保存后 glossary 被塌缩成 {}。
                glossary_data[cat_key] = entries

        project_inserted = False
        for key in section_order:
            if key == "system_prompt" and self._system_prompt_edit is not None:
                data["system_prompt"] = self._system_prompt_edit.toPlainText()
                continue
            if key in {"project_title", "terminology"}:
                if not project_inserted and project_data is not None:
                    data["project_data"] = project_data
                    project_inserted = True
                continue
            if key == "style_guide" and self._style_guide_edit is not None:
                data["style_guide"] = [
                    line for line in self._style_guide_edit.toPlainText().split("\n") if line.strip()
                ]
            elif key == "translation_rules" and self._rules_edit is not None:
                data["translation_rules"] = [
                    line for line in self._rules_edit.toPlainText().split("\n") if line.strip()
                ]
            elif key == "glossary" and glossary_data is not None:
                data["glossary"] = glossary_data

        if not project_inserted and project_data is not None:
            data["project_data"] = project_data

        for key, value in passthrough_items:
            data[key] = value

        return data

    # ─── 保存 ──────────────────────────────────────────
    def _save(self):
        current_tab = self._tab_stack.currentIndex()

        # 判断用哪个 Tab 的内容
        if self._is_structured and current_tab == 0:
            # 模板编辑 → 收集数据 → 序列化
            data = self._collect_template_data()
            ext = os.path.splitext(self._file_path)[1].lower()
            try:
                if ext in (".yaml", ".yml"):
                    try:
                        import yaml
                        content = yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False)
                    except ImportError:
                        content = json.dumps(data, indent=2, ensure_ascii=False)
                else:
                    content = json.dumps(data, indent=2, ensure_ascii=False)
            except Exception as e:
                self._status.setText(f"❌ {self._t('Serialize Error')}: {e}")
                return
        else:
            # 自由编辑
            content = self._free_editor.toPlainText()

            # 格式验证
            ext = os.path.splitext(self._file_path)[1].lower()
            if ext == ".json":
                try:
                    json.loads(content)
                except json.JSONDecodeError as e:
                    self._status.setText(f"❌ JSON {self._t('Format Error')}: {e}")
                    return
            elif ext in (".yaml", ".yml"):
                try:
                    import yaml
                    yaml.safe_load(content)
                except ImportError:
                    pass
                except Exception as e:
                    self._status.setText(f"❌ YAML {self._t('Format Error')}: {e}")
                    return

        # 写入文件
        try:
            with open(self._file_path, "w", encoding="utf-8") as f:
                f.write(content)
            self._status.setText(f"✅ {self._t('Saved successfully')}")
            self._was_saved = True
            self._original_content = content
            # 同步另一个 tab
            if self._is_structured and current_tab == 0:
                self._free_editor.setPlainText(content)
            self.accept()
        except Exception as e:
            self._status.setText(f"❌ {self._t('Save failed')}: {e}")

    def get_was_modified(self) -> bool:
        if self._is_structured:
            # 简单比较自由编辑内容
            return self._was_saved or self._free_editor.toPlainText() != self._original_content
        return self._was_saved or self._free_editor.toPlainText() != self._original_content
