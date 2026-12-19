"""Interactive workflow pipeline step preview bar with Fluent-aligned styling."""

from __future__ import annotations

from typing import Sequence

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QFrame, QLabel, QPushButton, QSizePolicy, QWidget
from qfluentwidgets import FlowLayout, isDarkTheme, themeColor
from services.workflow_pipeline_service import WorkflowPipelineStep


class WorkflowPipelineBar(QWidget):
    """Displays active and toggleable optional pipeline steps as Fluent-styled chips."""

    step_clicked = pyqtSignal(str, str)

    _CHIP_HEIGHT = 26

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._steps: tuple[WorkflowPipelineStep, ...] = ()
        self._buttons: list[tuple[QPushButton, WorkflowPipelineStep]] = []
        self._separators: list[QWidget] = []

        self._flow = FlowLayout(self, needAni=False)
        # An empty FlowLayout starts at QSize(-1, -1) on Qt before the first update.
        self._flow.setContentsMargins(1, 2, 1, 2)
        self._flow.setHorizontalSpacing(4)
        self._flow.setVerticalSpacing(5)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    @property
    def steps(self) -> tuple[WorkflowPipelineStep, ...]:
        return self._steps

    def set_steps(self, steps: Sequence[WorkflowPipelineStep]) -> None:
        new_steps = tuple(steps)
        if new_steps == self._steps and self._buttons:
            return
        self._steps = new_steps
        self._rebuild()

    def apply_theme(self) -> None:
        self._apply_styles()

    def _clear_items(self) -> None:
        self._buttons.clear()
        self._separators.clear()
        while self._flow.count():
            item = self._flow.takeAt(0)
            widget = item.widget() if hasattr(item, "widget") else item
            if isinstance(widget, QWidget):
                widget.setParent(None)
                widget.deleteLater()

    def _rebuild(self) -> None:
        self._clear_items()
        flow_steps = [step for step in self._steps if step.group != "modifier"]
        modifier_steps = [step for step in self._steps if step.group == "modifier"]

        for idx, step in enumerate(flow_steps):
            if idx > 0:
                prev_inactive = flow_steps[idx - 1].kind == "inactive"
                curr_inactive = step.kind == "inactive"
                arrow = QLabel("›", self)
                arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
                arrow.setFixedHeight(self._CHIP_HEIGHT)
                arrow.setProperty("sep_muted", prev_inactive or curr_inactive)
                self._separators.append(arrow)
                self._flow.addWidget(arrow)
            button = self._create_step_button(step)
            self._buttons.append((button, step))
            self._flow.addWidget(button)

        if modifier_steps and flow_steps:
            divider = QFrame(self)
            divider.setFrameShape(QFrame.Shape.NoFrame)
            divider.setFixedSize(1, 14)
            divider.setProperty("is_divider", True)
            self._separators.append(divider)
            self._flow.addWidget(divider)

        for step in modifier_steps:
            button = self._create_step_button(step)
            self._buttons.append((button, step))
            self._flow.addWidget(button)

        self._apply_styles()
        self.updateGeometry()

    def _create_step_button(self, step: WorkflowPipelineStep) -> QPushButton:
        text = f"{step.label} · {step.detail}" if step.detail else step.label
        button = QPushButton(text, self)
        button.setFixedHeight(self._CHIP_HEIGHT)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setToolTip(step.tooltip)
        button.setProperty("step_id", step.step_id)
        button.setProperty("step_kind", step.kind)
        button.setProperty("step_group", step.group)
        button.setProperty("target_setting_key", step.target_setting_key)
        button.setProperty("target_tab_id", step.target_tab_id)
        button.clicked.connect(
            lambda _checked=False, key=step.target_setting_key, tab=step.target_tab_id: (
                self.step_clicked.emit(key, tab)
            )
        )
        return button

    def _apply_styles(self) -> None:
        dark = isDarkTheme()
        accent = QColor(themeColor())
        ar, ag, ab = accent.red(), accent.green(), accent.blue()
        accent_hex = accent.name()
        accent_text = accent.lighter(138).name() if dark else accent.darker(128).name()

        sep_active = "rgba(255, 255, 255, 0.36)" if dark else "rgba(0, 0, 0, 0.34)"
        sep_muted = "rgba(255, 255, 255, 0.16)" if dark else "rgba(0, 0, 0, 0.18)"
        div_color = "rgba(255, 255, 255, 0.16)" if dark else "rgba(0, 0, 0, 0.14)"

        for sep in self._separators:
            if sep.property("is_divider"):
                sep.setStyleSheet(
                    f"QFrame {{ background-color: {div_color}; margin: 6px 3px; }}"
                )
            else:
                color = sep_muted if sep.property("sep_muted") else sep_active
                sep.setStyleSheet(
                    f"QLabel {{ color: {color}; font-size: 13px; padding: 0 1px; background: transparent; }}"
                )

        # Standard Fluent Design 5px control corner radius matching PushButton / ComboBox / LineEdit
        styles_by_kind = {
            "core": (
                f"QPushButton {{"
                f"  background-color: {'rgba(255, 255, 255, 0.06)' if dark else 'rgba(255, 255, 255, 0.82)'};"
                f"  color: {'#F3F3F3' if dark else '#1A1A1A'};"
                f"  border: 1px solid {'rgba(255, 255, 255, 0.09)' if dark else 'rgba(0, 0, 0, 0.09)'};"
                f"  border-bottom-color: {'rgba(255, 255, 255, 0.13)' if dark else 'rgba(0, 0, 0, 0.16)'};"
                f"  border-radius: 5px;"
                f"  padding: 0 8px;"
                f"  font-size: 12px;"
                f"}}"
                f"QPushButton:hover {{"
                f"  background-color: {'rgba(255, 255, 255, 0.10)' if dark else 'rgba(249, 249, 249, 0.96)'};"
                f"  border-color: {accent_hex};"
                f"}}"
                f"QPushButton:pressed {{"
                f"  background-color: {'rgba(255, 255, 255, 0.04)' if dark else 'rgba(0, 0, 0, 0.04)'};"
                f"}}"
            ),
            "extra": (
                f"QPushButton {{"
                f"  background-color: {'rgba(245, 158, 11, 0.15)' if dark else '#FFF4CE'};"
                f"  color: {'#FDE68A' if dark else '#7A4400'};"
                f"  border: 1px solid {'rgba(245, 158, 11, 0.34)' if dark else 'rgba(157, 93, 0, 0.28)'};"
                f"  border-left: 3px solid {'#F59E0B' if dark else '#D97706'};"
                f"  border-radius: 5px;"
                f"  padding: 0 8px 0 6px;"
                f"  font-size: 12px;"
                f"  font-weight: 500;"
                f"}}"
                f"QPushButton:hover {{"
                f"  background-color: {'rgba(245, 158, 11, 0.23)' if dark else '#FDEAB5'};"
                f"  border-color: {'#F59E0B' if dark else '#B45309'};"
                f"}}"
                f"QPushButton:pressed {{"
                f"  background-color: {'rgba(245, 158, 11, 0.12)' if dark else '#F9DF96'};"
                f"}}"
            ),
            "inactive": (
                f"QPushButton {{"
                f"  background-color: transparent;"
                f"  color: {'rgba(255, 255, 255, 0.44)' if dark else 'rgba(0, 0, 0, 0.44)'};"
                f"  border: 1px dashed {'rgba(255, 255, 255, 0.18)' if dark else 'rgba(0, 0, 0, 0.18)'};"
                f"  border-radius: 5px;"
                f"  padding: 0 8px;"
                f"  font-size: 12px;"
                f"}}"
                f"QPushButton:hover {{"
                f"  background-color: {'rgba(255, 255, 255, 0.06)' if dark else 'rgba(0, 0, 0, 0.04)'};"
                f"  color: {'#F3F3F3' if dark else '#1A1A1A'};"
                f"  border: 1px solid {'rgba(255, 255, 255, 0.26)' if dark else 'rgba(0, 0, 0, 0.24)'};"
                f"}}"
                f"QPushButton:pressed {{"
                f"  background-color: {'rgba(255, 255, 255, 0.03)' if dark else 'rgba(0, 0, 0, 0.06)'};"
                f"}}"
            ),
            "warning": (
                f"QPushButton {{"
                f"  background-color: {'rgba(239, 68, 68, 0.15)' if dark else '#FDE7E9'};"
                f"  color: {'#FCA5A5' if dark else '#A4262C'};"
                f"  border: 1px solid {'rgba(248, 113, 113, 0.36)' if dark else 'rgba(196, 43, 28, 0.30)'};"
                f"  border-left: 3px solid {'#F87171' if dark else '#C42B1C'};"
                f"  border-radius: 5px;"
                f"  padding: 0 8px 0 6px;"
                f"  font-size: 12px;"
                f"  font-weight: 500;"
                f"}}"
                f"QPushButton:hover {{"
                f"  background-color: {'rgba(239, 68, 68, 0.23)' if dark else '#FAD2D6'};"
                f"  border-color: {'#F87171' if dark else '#C42B1C'};"
                f"}}"
            ),
            "badge": (
                f"QPushButton {{"
                f"  background-color: rgba({ar}, {ag}, {ab}, {0.16 if dark else 0.10});"
                f"  color: {accent_text};"
                f"  border: 1px solid rgba({ar}, {ag}, {ab}, {0.36 if dark else 0.28});"
                f"  border-radius: 5px;"
                f"  padding: 0 8px;"
                f"  font-size: 12px;"
                f"}}"
                f"QPushButton:hover {{"
                f"  background-color: rgba({ar}, {ag}, {ab}, {0.24 if dark else 0.16});"
                f"  border-color: {accent_hex};"
                f"}}"
            ),
        }
        for button, step in self._buttons:
            button.setStyleSheet(styles_by_kind.get(step.kind, styles_by_kind["core"]))
