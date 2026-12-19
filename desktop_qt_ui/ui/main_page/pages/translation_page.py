from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    LineEdit,
    PrimaryPushButton,
    PushButton,
)
from qfluentwidgets import (
    FluentIcon as FIF,
)

from ui.widgets.file_workspace import FileWorkspace
from ui.widgets.toggle_switch import ToggleSwitch
from ui.widgets.workflow_pipeline_bar import WorkflowPipelineBar


class _TranslationPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._paste_handler = None

    def set_paste_handler(self, handler) -> None:
        self._paste_handler = handler

    def keyPressEvent(self, event):
        focused = QApplication.focusWidget()
        if (
            self._paste_handler is not None
            and event.matches(QKeySequence.StandardKey.Paste)
            and not isinstance(focused, (QLineEdit, QTextEdit, QPlainTextEdit))
            and self._paste_handler()
        ):
            event.accept()
            return
        super().keyPressEvent(event)


def create_translation_page(self) -> QWidget:
    page = _TranslationPage()
    page_layout = QVBoxLayout(page)
    page_layout.setContentsMargins(12, 10, 12, 8)
    page_layout.setSpacing(8)

    page_header = QWidget()
    page_header_layout = QHBoxLayout(page_header)
    page_header_layout.setContentsMargins(2, 0, 2, 0)
    page_header_layout.setSpacing(10)
    self.translation_page_title = BodyLabel(self._t("Normal Translation"))
    self.translation_page_title.setStyleSheet("font-size: 16px; font-weight: 600;")
    self.translation_page_subtitle = CaptionLabel(
        self._t("Tip: Standard translation pipeline with detection, OCR, translation and rendering")
    )
    self.translation_page_subtitle.setWordWrap(False)
    self.translation_page_subtitle.setToolTip(self.translation_page_subtitle.text())
    page_header_layout.addWidget(self.translation_page_title)
    page_header_layout.addWidget(self.translation_page_subtitle, 1)
    page_layout.addWidget(page_header)

    input_card = CardWidget()
    input_layout = QVBoxLayout(input_card)
    input_layout.setContentsMargins(10, 8, 10, 8)
    input_layout.setSpacing(6)

    file_toolbar = QHBoxLayout()
    file_toolbar.setContentsMargins(0, 0, 0, 0)
    file_toolbar.setSpacing(6)
    self.add_files_button = PushButton(self._t("Add Files"))
    self.add_folder_button = PushButton(self._t("Add Folder"))
    self.clear_list_button = PushButton(self._t("Clear List"))
    self.add_files_button.setIcon(FIF.ADD)
    self.add_folder_button.setIcon(FIF.FOLDER_ADD)
    self.clear_list_button.setIcon(FIF.BROOM)
    file_toolbar.addWidget(self.add_files_button)
    file_toolbar.addWidget(self.add_folder_button)
    file_toolbar.addWidget(self.clear_list_button)
    file_toolbar.addStretch(1)
    input_layout.addLayout(file_toolbar)

    self.file_workspace = FileWorkspace(
        data_service=getattr(self.controller, "file_list_data_service", None),
        translate=self._t,
    )
    self.file_list = self.file_workspace
    page.set_paste_handler(self.file_workspace.paste_paths_from_clipboard)
    input_layout.addWidget(self.file_workspace, 1)
    page_layout.addWidget(input_card, 1)

    task_card = CardWidget()
    task_layout = QGridLayout(task_card)
    task_layout.setContentsMargins(12, 8, 12, 8)
    task_layout.setHorizontalSpacing(8)
    task_layout.setVerticalSpacing(4)
    self.translation_task_title = BodyLabel(self._t("Translation Task"))
    self.translation_task_title.setStyleSheet("font-weight: 600;")
    task_layout.addWidget(self.translation_task_title, 0, 0, 1, 6)

    self.output_folder_label = CaptionLabel(self._t("Output Directory:"))
    task_layout.addWidget(self.output_folder_label, 1, 0)
    self.output_folder_input = LineEdit()
    self.output_folder_input.setPlaceholderText(self._t("Select or drag output folder..."))
    task_layout.addWidget(self.output_folder_input, 1, 1, 1, 3)
    self.browse_button = PushButton(self._t("Browse..."))
    self.open_button = PushButton(self._t("Open"))
    task_layout.addWidget(self.browse_button, 1, 4)
    task_layout.addWidget(self.open_button, 1, 5)

    self.workflow_mode_label = CaptionLabel(self._t("Translation Workflow Mode:"))
    task_layout.addWidget(self.workflow_mode_label, 2, 0)
    self.workflow_mode_combo = ComboBox()
    self.workflow_mode_combo.addItems([
        self._t("Normal Translation"),
        self._t("Export Translation"),
        self._t("Export Original Text"),
        self._t("Translate JSON Only"),
        self._t("Import Translation and Render"),
        self._t("Colorize Only"),
        self._t("Upscale Only"),
        self._t("Inpaint Only"),
        self._t("Replace Translation"),
    ])
    task_layout.addWidget(self.workflow_mode_combo, 2, 1, 1, 2)
    skip_existing_container = QWidget(task_card)
    skip_existing_layout = QHBoxLayout(skip_existing_container)
    skip_existing_layout.setContentsMargins(4, 0, 4, 0)
    skip_existing_layout.setSpacing(6)
    self.skip_existing_switch = ToggleSwitch(skip_existing_container, checked=False)
    self.skip_existing_label = CaptionLabel(
        self._t("Skip existing outputs (incremental)"),
        skip_existing_container,
    )
    skip_existing_tooltip = self._t("skip_existing_outputs_tooltip")
    skip_existing_container.setToolTip(skip_existing_tooltip)
    self.skip_existing_switch.setToolTip(skip_existing_tooltip)
    self.skip_existing_label.setToolTip(skip_existing_tooltip)
    skip_existing_layout.addWidget(self.skip_existing_switch, 0)
    skip_existing_layout.addWidget(self.skip_existing_label, 1)
    task_layout.addWidget(skip_existing_container, 2, 3, 1, 2)
    self.start_button = PrimaryPushButton(self._t("Start Translation"))
    self.start_button.setFixedHeight(36)
    task_layout.addWidget(self.start_button, 2, 5)

    self.workflow_pipeline_label = CaptionLabel(self._t("Active Pipeline:"))
    self.workflow_pipeline_label.setContentsMargins(0, 5, 0, 0)
    task_layout.addWidget(
        self.workflow_pipeline_label,
        3,
        0,
        alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
    )
    self.workflow_pipeline_bar = WorkflowPipelineBar(task_card)
    task_layout.addWidget(self.workflow_pipeline_bar, 3, 1, 1, 5)
    page_layout.addWidget(task_card, 0)
    self.translation_task_card = task_card

    self.add_files_button.clicked.connect(self._trigger_add_files)
    self.add_folder_button.clicked.connect(self.controller.add_folder)
    self.clear_list_button.clicked.connect(self.file_workspace.clear_action)
    self.file_workspace.selected_remove_requested.connect(
        lambda paths: [self.controller.remove_file(path) for path in paths]
    )
    self.file_workspace.clear_requested.connect(self.controller.clear_file_list)
    self.file_workspace.selection_count_changed.connect(
        lambda count: self.clear_list_button.setText(
            self._t("Clear Selected") if count else self._t("Clear List")
        )
    )
    self.browse_button.clicked.connect(self.controller.select_output_folder)
    self.open_button.clicked.connect(self.controller.open_output_folder)
    self.start_button.clicked.connect(self.controller.start_backend_task)
    self.workflow_mode_combo.currentIndexChanged.connect(self._on_workflow_mode_changed)
    self.skip_existing_switch.checkedChanged.connect(self._on_skip_existing_toggled)
    self.workflow_pipeline_bar.step_clicked.connect(self.navigate_to_setting)

    return page
