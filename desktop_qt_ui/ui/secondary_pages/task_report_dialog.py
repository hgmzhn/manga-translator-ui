"""Task completion & failure audit report dialog with per-folder grouping and export."""

from __future__ import annotations

import os
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QThreadPool, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont
from PyQt6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
    TitleLabel,
    TreeWidget,
    isDarkTheme,
    themeColor,
)
from qfluentwidgets import FluentIcon as FIF
from services.task_audit_service import (
    FailedExportResult,
    TaskAuditReport,
    TaskFailureEntry,
    export_failed_files,
)

from ui.secondary_pages.fluent_dialog import FluentSecondaryDialog


class TaskReportDialog(FluentSecondaryDialog):
    """Fluent secondary dialog listing failed/missing files grouped by source folder."""

    export_finished = pyqtSignal(object)

    def __init__(
        self,
        report: TaskAuditReport,
        *,
        translate: Callable[..., str] | None = None,
        parent: Optional[QWidget] = None,
        can_open_editor: bool = True,
        error_formatter: Callable[[str], str] | None = None,
        open_log_callback: Callable[[], None] | None = None,
        directory_picker: Callable[[Optional[QWidget], str, str], str] | None = None,
    ):
        super().__init__(parent)
        self._report = report
        self._t = translate or (lambda key, **kwargs: key.format(**kwargs) if kwargs else key)
        self._error_formatter = error_formatter
        self._open_log_callback = open_log_callback
        self._directory_picker = directory_picker or self._default_directory_picker
        self._last_export_dir: str = ""
        self.last_export_result: Optional[FailedExportResult] = None
        self.open_editor_requested: bool = False
        self._exporting = False
        self.export_finished.connect(self._show_export_result, Qt.ConnectionType.QueuedConnection)

        self.setWindowTitle(self._t("task_report_title"))
        self.setMinimumSize(680, 520)
        self.resize(880, 680)

        self._build_ui(can_open_editor=can_open_editor and bool(report.saved_files))

    @staticmethod
    def _default_directory_picker(parent: Optional[QWidget], title: str, start_dir: str) -> str:
        return QFileDialog.getExistingDirectory(parent, title, start_dir)

    def _make_stat_chip(self, text: str, tone: str, parent: QWidget) -> QLabel:
        dark = isDarkTheme()
        accent = QColor(themeColor())
        ar, ag, ab = accent.red(), accent.green(), accent.blue()
        accent_text = accent.lighter(138).name() if dark else accent.darker(128).name()

        palettes = {
            "neutral": (
                "rgba(255, 255, 255, 0.07)" if dark else "rgba(0, 0, 0, 0.05)",
                "rgba(255, 255, 255, 0.12)" if dark else "rgba(0, 0, 0, 0.10)",
                "#E5E5E5" if dark else "#262626",
            ),
            "success": (
                "rgba(107, 203, 119, 0.15)" if dark else "#DFF6DD",
                "rgba(107, 203, 119, 0.34)" if dark else "rgba(15, 123, 15, 0.25)",
                "#86EFAC" if dark else "#0F7B0F",
            ),
            "accent": (
                f"rgba({ar}, {ag}, {ab}, {0.16 if dark else 0.10})",
                f"rgba({ar}, {ag}, {ab}, {0.36 if dark else 0.28})",
                accent_text,
            ),
            "danger": (
                "rgba(239, 68, 68, 0.16)" if dark else "#FDE7E9",
                "rgba(248, 113, 113, 0.36)" if dark else "rgba(196, 43, 28, 0.28)",
                "#FCA5A5" if dark else "#A4262C",
            ),
            "warning": (
                "rgba(245, 158, 11, 0.16)" if dark else "#FFF4CE",
                "rgba(245, 158, 11, 0.36)" if dark else "rgba(157, 93, 0, 0.28)",
                "#FDE68A" if dark else "#7A4400",
            ),
        }
        bg, border, fg = palettes.get(tone, palettes["neutral"])
        chip = QLabel(text, parent)
        chip.setFixedHeight(24)
        chip.setStyleSheet(
            f"QLabel {{"
            f"  background-color: {bg};"
            f"  border: 1px solid {border};"
            f"  color: {fg};"
            f"  border-radius: 5px;"
            f"  padding: 0 8px;"
            f"  font-size: 12px;"
            f"  font-weight: 500;"
            f"}}"
        )
        return chip

    def _build_ui(self, *, can_open_editor: bool) -> None:
        dark = isDarkTheme()
        fail_color = QColor("#FCA5A5" if dark else "#C42B1C")
        missing_color = QColor("#FDE68A" if dark else "#9D5D00")

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # ── Header Summary Card ──
        header_card = CardWidget(self)
        header_layout = QVBoxLayout(header_card)
        header_layout.setContentsMargins(16, 12, 16, 12)
        header_layout.setSpacing(8)

        self.title_label = TitleLabel(self._t("task_report_title"), header_card)
        header_layout.addWidget(self.title_label)

        stats_row = QHBoxLayout()
        stats_row.setContentsMargins(0, 0, 0, 0)
        stats_row.setSpacing(6)
        stats_row.addWidget(
            self._make_stat_chip(
                self._t("task_report_summary_total", count=self._report.total_files),
                "neutral",
                header_card,
            )
        )
        stats_row.addWidget(
            self._make_stat_chip(
                self._t("task_report_summary_succeeded", count=self._report.succeeded_count),
                "success",
                header_card,
            )
        )
        if self._report.skipped_count > 0:
            stats_row.addWidget(
                self._make_stat_chip(
                    self._t("task_report_summary_skipped", count=self._report.skipped_count),
                    "accent",
                    header_card,
                )
            )
        if self._report.failed_count > 0:
            stats_row.addWidget(
                self._make_stat_chip(
                    self._t("task_report_summary_failed", count=self._report.failed_count),
                    "danger",
                    header_card,
                )
            )
        if self._report.missing_count > 0:
            stats_row.addWidget(
                self._make_stat_chip(
                    self._t("task_report_summary_missing", count=self._report.missing_count),
                    "warning",
                    header_card,
                )
            )
        stats_row.addStretch(1)
        header_layout.addLayout(stats_row)
        root.addWidget(header_card)

        # ── Grouped Folder/File Issue Tree ──
        tree_card = SimpleCardWidget(self)
        tree_layout = QVBoxLayout(tree_card)
        tree_layout.setContentsMargins(8, 8, 8, 8)
        tree_layout.setSpacing(0)

        self.issue_tree = TreeWidget(tree_card)
        self.issue_tree.setBorderVisible(False)
        self.issue_tree.setBorderRadius(6)
        self.issue_tree.setColumnCount(3)
        self.issue_tree.setHeaderLabels([
            self._t("task_report_col_item"),
            self._t("task_report_col_status"),
            self._t("task_report_col_reason"),
        ])
        self.issue_tree.setHeaderHidden(False)
        self.issue_tree.setRootIsDecorated(True)
        self.issue_tree.setAlternatingRowColors(False)
        self.issue_tree.setUniformRowHeights(True)
        self.issue_tree.setMinimumHeight(230)
        self.issue_tree.setIndentation(18)

        header = self.issue_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.resizeSection(0, 260)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header_bg = "rgba(255, 255, 255, 0.04)" if dark else "rgba(0, 0, 0, 0.025)"
        header_fg = "rgba(255, 255, 255, 0.72)" if dark else "rgba(0, 0, 0, 0.62)"
        header_border = "rgba(255, 255, 255, 0.08)" if dark else "rgba(0, 0, 0, 0.08)"
        header.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {header_bg};"
            f"  color: {header_fg};"
            f"  border: none;"
            f"  border-bottom: 1px solid {header_border};"
            f"  padding: 6px 8px;"
            f"  font-size: 12px;"
            f"  font-weight: 600;"
            f"}}"
        )

        first_entry_item: Optional[QTreeWidgetItem] = None
        bold_font = QFont(self.issue_tree.font())
        bold_font.setBold(True)
        muted_group_color = QColor(255, 255, 255, 165) if dark else QColor(0, 0, 0, 145)

        for group in self._report.groups:
            completed_count = group.succeeded_count + group.skipped_count
            group_status = f"{completed_count}/{group.total_files}"
            issue_parts = []
            if group.failed_count > 0:
                issue_parts.append(self._t("task_report_summary_failed", count=group.failed_count))
            if group.missing_count > 0:
                issue_parts.append(self._t("task_report_summary_missing", count=group.missing_count))
            if group.skipped_count > 0:
                issue_parts.append(self._t("task_report_summary_skipped", count=group.skipped_count))
            group_item = QTreeWidgetItem(
                self.issue_tree,
                [group.group_label, group_status, " · ".join(issue_parts)],
            )
            group_item.setIcon(0, FIF.FOLDER.icon())
            group_item.setFont(0, bold_font)
            group_item.setFont(1, bold_font)
            group_item.setForeground(2, muted_group_color)
            if group.source_root:
                group_item.setToolTip(0, group.source_root)
            group_item.setData(0, Qt.ItemDataRole.UserRole, group)

            for entry in group.failed_entries:
                is_missing = entry.reason_kind == "missing"
                status_label = self._t(
                    "task_report_status_missing" if is_missing else "task_report_status_failed"
                )
                child = QTreeWidgetItem(
                    group_item,
                    [entry.relative_path, status_label, entry.summary],
                )
                child.setIcon(0, FIF.DOCUMENT.icon())
                child.setForeground(1, missing_color if is_missing else fail_color)
                child.setToolTip(0, entry.source_path)
                child.setToolTip(2, entry.error)
                child.setData(0, Qt.ItemDataRole.UserRole, entry)
                if first_entry_item is None:
                    first_entry_item = child

            group_item.setExpanded(True)

        self.issue_tree.currentItemChanged.connect(self._on_current_item_changed)
        tree_layout.addWidget(self.issue_tree)
        root.addWidget(tree_card, 3)

        # ── Detail Card ──
        detail_card = SimpleCardWidget(self)
        detail_layout = QVBoxLayout(detail_card)
        detail_layout.setContentsMargins(12, 10, 12, 10)
        detail_layout.setSpacing(6)

        detail_header = StrongBodyLabel(self._t("task_report_detail_header"), detail_card)
        detail_layout.addWidget(detail_header)

        self.detail_edit = PlainTextEdit(detail_card)
        self.detail_edit.setReadOnly(True)
        self.detail_edit.setMinimumHeight(130)
        self.detail_edit.setMaximumHeight(195)
        detail_layout.addWidget(self.detail_edit, 1)
        root.addWidget(detail_card, 1)

        # ── Export Feedback Banner (hidden until export runs) ──
        feedback_bg = "rgba(107, 203, 119, 0.14)" if dark else "#DFF6DD"
        feedback_border = "rgba(107, 203, 119, 0.34)" if dark else "rgba(15, 123, 15, 0.25)"
        feedback_fg = "#86EFAC" if dark else "#0F7B0F"
        export_feedback_row = QFrame(self)
        export_feedback_row.setObjectName("taskReportExportBanner")
        export_feedback_row.setStyleSheet(
            f"#taskReportExportBanner {{"
            f"  background-color: {feedback_bg};"
            f"  border: 1px solid {feedback_border};"
            f"  border-radius: 6px;"
            f"}}"
        )
        export_feedback_layout = QHBoxLayout(export_feedback_row)
        export_feedback_layout.setContentsMargins(12, 8, 10, 8)
        export_feedback_layout.setSpacing(10)
        self.export_status_label = BodyLabel("", export_feedback_row)
        self.export_status_label.setWordWrap(True)
        self.export_status_label.setStyleSheet(f"color: {feedback_fg}; background: transparent;")
        self.open_exported_button = PushButton(
            self._t("task_report_open_exported_folder"),
            export_feedback_row,
        )
        self.open_exported_button.setIcon(FIF.FOLDER)
        self.open_exported_button.clicked.connect(self._open_exported_folder)
        export_feedback_layout.addWidget(self.export_status_label, 1)
        export_feedback_layout.addWidget(self.open_exported_button, 0)
        export_feedback_row.setVisible(False)
        self._export_feedback_row = export_feedback_row
        root.addWidget(export_feedback_row)

        # ── Footer Action Bar (single Primary button, consistent with FluentSecondaryDialog) ──
        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 2, 0, 0)
        button_row.setSpacing(8)

        self.export_failed_button = PrimaryPushButton(
            self._t("task_report_export_failed_files"),
            self,
        )
        self.export_failed_button.setIcon(FIF.COPY)
        self.export_failed_button.setEnabled(bool(self._report.all_issue_entries))
        self.export_failed_button.clicked.connect(self._on_export_failed_clicked)
        button_row.addWidget(self.export_failed_button)

        if self._open_log_callback is not None:
            self.open_log_button = PushButton(self._t("Open log folder"), self)
            self.open_log_button.setIcon(FIF.FOLDER)
            self.open_log_button.clicked.connect(self._open_log_callback)
            button_row.addWidget(self.open_log_button)

        button_row.addStretch(1)

        if can_open_editor:
            self.open_editor_button = PushButton(self._t("task_report_open_editor"), self)
            self.open_editor_button.setIcon(FIF.EDIT)
            self.open_editor_button.clicked.connect(self._on_open_editor_clicked)
            button_row.addWidget(self.open_editor_button)

        self.close_button = PushButton(self._t("Close"), self)
        self.close_button.setIcon(FIF.CLOSE)
        self.close_button.clicked.connect(self.reject)
        button_row.addWidget(self.close_button)
        root.addLayout(button_row)

        if first_entry_item is not None:
            self.issue_tree.setCurrentItem(first_entry_item)
        self.close_button.setFocus()

    def _on_open_editor_clicked(self) -> None:
        self.open_editor_requested = True
        self.accept()

    @staticmethod
    def _is_failure_entry(payload: object) -> bool:
        return isinstance(payload, TaskFailureEntry) or (
            hasattr(payload, "source_path")
            and hasattr(payload, "reason_kind")
            and hasattr(payload, "error")
        )

    def _on_current_item_changed(
        self,
        current: Optional[QTreeWidgetItem],
        _previous: Optional[QTreeWidgetItem],
    ) -> None:
        if current is None:
            self.detail_edit.setPlainText("")
            return
        payload = current.data(0, Qt.ItemDataRole.UserRole)
        if not self._is_failure_entry(payload):
            if current.childCount() > 0:
                payload = current.child(0).data(0, Qt.ItemDataRole.UserRole)
        if not self._is_failure_entry(payload):
            self.detail_edit.setPlainText("")
            return

        lines = [
            f"{self._t('task_report_detail_source')}: {payload.source_path}",
        ]
        if payload.expected_output_path:
            lines.append(
                f"{self._t('task_report_detail_expected_output')}: {payload.expected_output_path}"
            )
        lines.append("")
        if payload.reason_kind == "missing":
            lines.append(payload.error)
        elif self._error_formatter is not None:
            try:
                lines.append(self._error_formatter(payload.error))
            except Exception:
                lines.append(payload.error)
        else:
            lines.append(payload.error)
        self.detail_edit.setPlainText("\n".join(lines))

    def _on_export_failed_clicked(self) -> None:
        start_dir = self._last_export_dir or self._report.output_folder or os.getcwd()
        target_dir = self._directory_picker(
            self,
            self._t("task_report_select_export_dir"),
            start_dir,
        )
        if not target_dir:
            return
        self.export_failed_to(target_dir)

    def done(self, result: int) -> None:
        # The report owns the lifetime of the extracted sources, including during Esc.
        if not self._exporting:
            super().done(result)

    def closeEvent(self, event) -> None:
        if self._exporting:
            event.ignore()
        else:
            super().closeEvent(event)

    def _set_export_busy(self, busy: bool) -> None:
        self._exporting = busy
        self.export_failed_button.setEnabled(not busy)
        self.close_button.setEnabled(not busy)
        if hasattr(self, "open_editor_button"):
            self.open_editor_button.setEnabled(not busy)

    def export_failed_to(self, destination_dir: str) -> None:
        if self._exporting:
            return
        self._set_export_busy(True)
        self.last_export_result = None
        self._last_export_dir = ""
        self.open_exported_button.hide()
        self.export_status_label.setText(self._t("task_report_export_busy"))
        self.export_status_label.setToolTip("")
        self._export_feedback_row.show()
        report = self._report
        standalone = self._t("task_report_standalone_folder")

        def copy_files():
            try:
                result = export_failed_files(report, destination_dir, standalone_subdir=standalone)
            except Exception as exc:
                result = FailedExportResult(destination_dir, (), (), (), ((destination_dir, str(exc)),))
            self.export_finished.emit(result)

        QThreadPool.globalInstance().start(copy_files)

    def _show_export_result(self, result: FailedExportResult) -> None:
        self._set_export_busy(False)
        self.last_export_result = result
        self._last_export_dir = result.destination_dir if result.copied_count else ""

        display_path = result.destination_dir.replace("\\", "\\\u200b").replace("/", "/\u200b")
        messages = []
        if result.copied_count:
            messages.append(self._t("task_report_export_success", count=result.copied_count, path=display_path))
        if result.skipped_same_path:
            messages.append(self._t("task_report_export_same_path", count=len(result.skipped_same_path)))
        if result.missing_sources:
            messages.append(
                self._t("task_report_export_missing_sources", count=len(result.missing_sources))
            )
        if result.errors:
            messages.append(
                self._t("task_report_export_errors", count=len(result.errors))
            )
        self.export_status_label.setText(" ".join(messages))
        error = result.errors[0][1] if result.errors else ""
        self.export_status_label.setToolTip(error or result.destination_dir)
        self.open_exported_button.setVisible(bool(self._last_export_dir))

    def _open_exported_folder(self) -> None:
        if self._last_export_dir and os.path.isdir(self._last_export_dir):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_export_dir))
