from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable

from desktop_qt_ui.core.git_update_helpers import (
    GIT_MIRRORS,
    current_commit,
    git_executable,
    mirror_index,
    remote_url,
    set_origin_url,
    update_branch,
)
from manga_translator.mcp_server import (
    build_client_config_snippet,
    get_mcp_tool_count,
)
from manga_translator.runtime_paths import get_application_dir
from manga_translator.utils.system_proxy import set_system_proxy_enabled
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QFont, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    IconWidget,
    LineEdit,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
)
from qfluentwidgets import (
    FluentIcon as FIF,
)

from theme_registry import THEME_OPTIONS
from ui.secondary_pages.fluent_dialog import normalize_dialog_parent
from ui.secondary_pages.themed_message_box import _apply_flexible_size
from ui.widgets.toggle_switch import ToggleSwitch
from utils.app_version import format_version_label
from utils.resource_helper import resource_path

PROJECT_ROOT = Path(resource_path("."))
GITHUB_REPOSITORY_URL = "https://github.com/hgmzhn/manga-translator-ui"
GITHUB_COMMIT_HASH = os.environ.get("GITHUB_SHA") or current_commit(PROJECT_ROOT)
KOFI_URL = "https://ko-fi.com/hgzmhn"
WIKI_URL = "https://hgmzhn.github.io/manga-translator-ui/zh/"


def _open_about_directory(self, relative_path: str):
    directory = resource_path(relative_path)
    os.makedirs(directory, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(directory))


MIRROR_LABEL_KEYS = ("GitHub Official", "Gitee Mirror", "GitCode Mirror")


def _populate_about_mirror_combo(self):
    self.about_update_mirror_combo.blockSignals(True)
    try:
        self.about_update_mirror_combo.clear()
        for label_key, (_, _, mirror_url) in zip(MIRROR_LABEL_KEYS, GIT_MIRRORS):
            self.about_update_mirror_combo.addItem(
                self._t(label_key), userData=mirror_url
            )
        current = remote_url(PROJECT_ROOT, executable=git_executable(PROJECT_ROOT))
        self.about_update_mirror_combo.setCurrentIndex(mirror_index(current))
    finally:
        self.about_update_mirror_combo.blockSignals(False)


def _on_about_mirror_changed(self, index: int):
    if index < 0:
        return
    mirror_url = self.about_update_mirror_combo.itemData(index)
    if not mirror_url:
        return
    executable = git_executable(PROJECT_ROOT)
    if set_origin_url(PROJECT_ROOT, mirror_url, executable=executable):
        self._set_about_update_status(
            "Update Source Changed",
            name=self.about_update_mirror_combo.currentText(),
        )
    else:
        self._set_about_update_status("Update Source Switch Failed")


BRANCH_LABEL_KEYS = ("Main Branch", "Beta Branch")
BRANCH_VALUES = ("main", "beta")
BRANCH_LABELS = dict(zip(BRANCH_VALUES, BRANCH_LABEL_KEYS))


def format_branch_label(translate: Callable[..., str], branch: str) -> str:
    label_key = BRANCH_LABELS.get(branch)
    return translate(label_key) if label_key else branch


def detect_initial_update_branch(root: Path | None = None) -> str:
    target_root = PROJECT_ROOT if root is None else root
    detected = update_branch(
        target_root,
        executable=git_executable(target_root),
        supported_branches=BRANCH_VALUES,
    )
    return detected if detected in BRANCH_VALUES else "main"


def _populate_about_branch_combo(self):
    self.about_update_branch_combo.blockSignals(True)
    try:
        self.about_update_branch_combo.clear()
        for label_key, branch in zip(BRANCH_LABEL_KEYS, BRANCH_VALUES):
            self.about_update_branch_combo.addItem(self._t(label_key), userData=branch)
        selected = getattr(self, "_update_branch", None)
        if selected not in BRANCH_VALUES:
            selected = detect_initial_update_branch()
            self._update_branch = selected
        index = BRANCH_VALUES.index(selected) if selected in BRANCH_VALUES else 0
        self.about_update_branch_combo.setCurrentIndex(index)
    finally:
        self.about_update_branch_combo.blockSignals(False)


def _on_about_branch_changed(self, index: int):
    if 0 <= index < len(BRANCH_VALUES):
        self._update_branch = BRANCH_VALUES[index]
        self._set_about_update_status(
            "Update Branch Changed",
            name=self.about_update_branch_combo.currentText(),
        )


def _on_about_system_proxy_changed(self, checked: bool):
    enabled = bool(checked)
    set_system_proxy_enabled(enabled)
    self.controller.update_single_config("app.use_system_proxy", enabled)


def _open_about_url(self, url: str):
    QDesktopServices.openUrl(QUrl(url))


def _resolve_mcp_python_executable(app_dir: str) -> str:
    """Resolve the console Python interpreter path for MCP client configuration."""
    if not getattr(sys, "frozen", False):
        exe = sys.executable
        if os.path.basename(exe).lower() == "pythonw.exe":
            sibling = os.path.join(os.path.dirname(exe), "python.exe")
            if os.path.isfile(sibling):
                return sibling
        return exe
    for rel in (
        os.path.join("packaging", "python", "python.exe"),
        os.path.join(".venv", "Scripts", "python.exe"),
        os.path.join(".venv", "bin", "python"),
        os.path.join("python", "python.exe"),
        os.path.join("python", "bin", "python"),
    ):
        candidate = os.path.join(app_dir, rel)
        if os.path.isfile(candidate):
            return candidate
    # Frozen exe without a bundled console Python: emit generic 'python' instead of app.exe.
    return "python"


def _build_about_mcp_config_json(allowed_root: str = "") -> str:
    """Build formatted ``mcpServers`` JSON for the About page copy/preview actions."""
    app_dir = get_application_dir()
    roots = [
        cleaned
        for part in str(allowed_root or "").split(os.pathsep)
        if (cleaned := part.strip().strip('"').strip("'").strip())
    ]
    snippet = build_client_config_snippet(
        allowed_roots=roots or None,
        python_executable=_resolve_mcp_python_executable(app_dir),
        cwd=app_dir,
    )
    return json.dumps(snippet, ensure_ascii=False, indent=2)


def _reset_about_mcp_status(self):
    if getattr(self, "_about_mcp_status_key", None) != "MCP Integration Hint":
        self._about_mcp_status_key = "MCP Integration Hint"
        if hasattr(self, "about_mcp_status_label"):
            self.about_mcp_status_label.setText(self._t("MCP Integration Hint"))


def _on_about_browse_mcp_root(self):
    current = (
        self.about_mcp_root_input.text().strip().strip('"').strip("'")
        if hasattr(self, "about_mcp_root_input")
        else ""
    )
    start_dir = current if (current and os.path.isdir(current)) else get_application_dir()
    selected = QFileDialog.getExistingDirectory(
        normalize_dialog_parent(self._dialog_parent()),
        self._t("Select Allowed Manga Root Folder"),
        start_dir,
    )
    if selected and hasattr(self, "about_mcp_root_input"):
        self.about_mcp_root_input.setText(os.path.normpath(selected))


def _on_about_copy_mcp_config(self) -> str:
    allowed_root = (
        self.about_mcp_root_input.text().strip()
        if hasattr(self, "about_mcp_root_input")
        else ""
    )
    config_json = _build_about_mcp_config_json(allowed_root)
    clipboard = QApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(config_json)
        self._about_mcp_status_key = "MCP Config Copied"
        if hasattr(self, "about_mcp_status_label"):
            self.about_mcp_status_label.setText(self._t("MCP Config Copied"))
    return config_json


def _on_about_copy_mcp_ai_prompt(self) -> str:
    allowed_root = (
        self.about_mcp_root_input.text().strip()
        if hasattr(self, "about_mcp_root_input")
        else ""
    )
    config_json = _build_about_mcp_config_json(allowed_root)
    prompt_text = self._t(
        "MCP AI Install Prompt Template",
        config_json=config_json,
        tool_count=get_mcp_tool_count(),
    )
    if config_json not in prompt_text:
        prompt_text = f"{prompt_text}\n\n```json\n{config_json}\n```"
    clipboard = QApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(prompt_text)
        self._about_mcp_status_key = "MCP AI Prompt Copied"
        if hasattr(self, "about_mcp_status_label"):
            self.about_mcp_status_label.setText(self._t("MCP AI Prompt Copied"))
    return prompt_text


def _on_about_preview_mcp_config(self):
    from qfluentwidgets import Dialog

    allowed_root = (
        self.about_mcp_root_input.text().strip()
        if hasattr(self, "about_mcp_root_input")
        else ""
    )
    config_json = _build_about_mcp_config_json(allowed_root)

    parent = normalize_dialog_parent(self._dialog_parent())
    dialog = Dialog("", "", parent)
    try:
        dialog.setWindowTitle(self._t("MCP Config Preview Title"))
        dialog.titleLabel.hide()
        dialog.contentLabel.hide()
        dialog.textLayout.setSpacing(10)

        heading = SubtitleLabel(self._t("MCP Config Preview Title"), dialog)
        hint = BodyLabel(self._t("MCP Config Preview Hint"), dialog)
        hint.setWordWrap(True)
        dialog.textLayout.addWidget(heading)
        dialog.textLayout.addWidget(hint)

        editor = PlainTextEdit(dialog)
        editor.setReadOnly(True)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(10)
        editor.setFont(mono)
        editor.setPlainText(config_json)
        editor.setMinimumHeight(240)
        dialog.textLayout.addWidget(editor, 1)

        dialog.yesButton.setText(self._t("Copy MCP Config"))
        dialog.cancelButton.setText(self._t("Close"))
        _apply_flexible_size(dialog, 620, 420)
        if dialog.exec():
            self._on_about_copy_mcp_config()
    finally:
        dialog.deleteLater()


def _populate_about_theme_combo(self):
    config = self.config_service.get_config()
    self.about_theme_combo.blockSignals(True)
    try:
        self.about_theme_combo.clear()
        selected_index = 0
        for index, (theme_key, theme_label) in enumerate(THEME_OPTIONS):
            self.about_theme_combo.addItem(self._t(theme_label), userData=theme_key)
            if config.app.theme == theme_key:
                selected_index = index
        self.about_theme_combo.setCurrentIndex(selected_index)
    finally:
        self.about_theme_combo.blockSignals(False)


def _populate_about_language_combo(self):
    current_language = self.config_service.get_config().app.ui_language
    self.about_language_combo.blockSignals(True)
    try:
        self.about_language_combo.clear()
        selected_index = 0
        if self.i18n:
            available_locales = self.i18n.get_available_locales()
            if not current_language or (
                current_language != "auto" and current_language not in available_locales
            ):
                current_language = self.i18n.get_current_locale()
            self.about_language_combo.addItem(
                self._t("Follow System"), userData="auto"
            )
            for index, (locale_code, locale_info) in enumerate(
                available_locales.items(), start=1
            ):
                self.about_language_combo.addItem(
                    locale_info.name, userData=locale_code
                )
                if locale_code == current_language:
                    selected_index = index
        if self.about_language_combo.count():
            self.about_language_combo.setCurrentIndex(selected_index)
    finally:
        self.about_language_combo.blockSignals(False)


def _create_section_card(
    title: str, subtitle: str, icon
) -> tuple[CardWidget, QVBoxLayout]:
    card = CardWidget()
    card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(22, 20, 22, 20)
    layout.setSpacing(16)

    header = QHBoxLayout()
    header.setSpacing(12)
    icon_widget = IconWidget(icon, card)
    icon_widget.setFixedSize(22, 22)
    header.addWidget(icon_widget, 0, Qt.AlignmentFlag.AlignTop)

    text_layout = QVBoxLayout()
    text_layout.setSpacing(3)
    title_label = StrongBodyLabel(title, card)
    subtitle_label = CaptionLabel(subtitle, card)
    subtitle_label.setWordWrap(True)
    card._about_title_label = title_label
    card._about_subtitle_label = subtitle_label
    text_layout.addWidget(title_label)
    text_layout.addWidget(subtitle_label)
    header.addLayout(text_layout, 1)
    layout.addLayout(header)
    return card, layout


def _add_setting_row(
    layout: QGridLayout, row: int, title: str, subtitle: str, control: QWidget
) -> tuple[BodyLabel, CaptionLabel]:
    labels = QVBoxLayout()
    labels.setSpacing(2)
    title_label = BodyLabel(title)
    subtitle_label = CaptionLabel(subtitle)
    subtitle_label.setWordWrap(True)
    labels.addWidget(title_label)
    labels.addWidget(subtitle_label)
    layout.addLayout(labels, row, 0)
    layout.addWidget(
        control, row, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    )
    return title_label, subtitle_label


def _add_resource_row(self, layout: QGridLayout, row: int, title_key: str, path: str):
    title_label = BodyLabel(self._t(title_key))
    path_label = CaptionLabel(resource_path(path))
    labels = QVBoxLayout()
    labels.setSpacing(2)
    labels.addWidget(title_label)
    labels.addWidget(path_label)
    layout.addLayout(labels, row, 0)

    open_button = PushButton(self._t("Open Directory"))
    open_button.setIcon(FIF.FOLDER)
    open_button.clicked.connect(
        lambda checked=False, relative_path=path: self._open_about_directory(
            relative_path
        )
    )
    layout.addWidget(
        open_button,
        row,
        1,
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )
    self.about_resource_rows.append((title_label, path_label, open_button, title_key))


def _add_about_link(self, layout: QHBoxLayout, title_key: str, url: str):
    link_button = PushButton(self._t(title_key))
    link_button.setIcon(FIF.LINK)
    link_button.clicked.connect(
        lambda checked=False, target_url=url: self._open_about_url(target_url)
    )
    self.about_link_buttons.append((link_button, title_key))
    layout.addWidget(link_button)


def show_sponsor_dialog(self):
    from qfluentwidgets import Dialog

    parent = normalize_dialog_parent(self._dialog_parent())
    dialog = Dialog("", "", parent)
    dialog.setWindowTitle(self._t("Support the Project"))
    dialog.titleLabel.hide()
    dialog.contentLabel.hide()
    dialog.textLayout.setSpacing(12)

    heading = SubtitleLabel(self._t("Support the Project"), dialog)
    message = BodyLabel(self._t("Sponsor Message"), dialog)
    message.setWordWrap(True)
    dialog.textLayout.addWidget(heading)
    dialog.textLayout.addWidget(message)

    international_card = QFrame(dialog)
    international_card.setObjectName("internationalSponsorCard")
    international_card.setStyleSheet(
        """
        QFrame#internationalSponsorCard {
            background-color: rgba(41, 171, 224, 24);
            border: 2px solid #29abe0;
            border-radius: 12px;
        }
        """
    )
    international_layout = QHBoxLayout(international_card)
    international_layout.setContentsMargins(18, 16, 18, 16)
    international_layout.setSpacing(18)

    international_copy = QVBoxLayout()
    international_copy.setSpacing(4)
    international = SubtitleLabel(self._t("International Sponsor"), international_card)
    international_hint = BodyLabel(
        self._t("International Sponsor Hint"), international_card
    )
    international_hint.setWordWrap(True)
    international_copy.addWidget(international)
    international_copy.addWidget(international_hint)

    ko_fi_button = PrimaryPushButton(self._t("Open Ko-fi"), international_card)
    ko_fi_button.setIcon(FIF.LINK)
    ko_fi_button.setMinimumSize(170, 44)
    ko_fi_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(KOFI_URL)))
    international_layout.addLayout(international_copy, 1)
    international_layout.addWidget(ko_fi_button, 0, Qt.AlignmentFlag.AlignVCenter)
    dialog.textLayout.addWidget(international_card)

    qr_layout = QHBoxLayout()
    qr_layout.setSpacing(16)
    for title_key, image_path in (
        ("WeChat Sponsor", "doc/images/mm_reward_qrcode_1765200960689.png"),
        ("Alipay Sponsor", "doc/images/IMG_20251223_173711.jpg"),
    ):
        card = CardWidget(dialog)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(8)
        image_label = QLabel(card)
        image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = QPixmap(resource_path(image_path))
        image_label.setPixmap(
            pixmap.scaled(
                220,
                220,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        caption = StrongBodyLabel(self._t(title_key), card)
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(image_label)
        card_layout.addWidget(caption)
        qr_layout.addWidget(card, 1)
    dialog.textLayout.addLayout(qr_layout)

    dialog.yesButton.hide()
    dialog.cancelButton.setText(self._t("Close"))
    _apply_flexible_size(dialog, 620, 560)
    dialog.exec()


def create_about_page(self) -> QWidget:
    scroll = ScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(ScrollArea.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    page = QWidget(scroll)
    page_layout = QVBoxLayout(page)
    page_layout.setContentsMargins(28, 26, 28, 24)
    page_layout.setSpacing(18)

    hero = CardWidget(page)
    hero.setObjectName("aboutHeroCard")
    hero_layout = QHBoxLayout(hero)
    hero_layout.setContentsMargins(24, 22, 24, 22)
    hero_layout.setSpacing(18)

    application = QApplication.instance()
    application_icon = application.windowIcon() if application is not None else FIF.INFO
    app_icon = IconWidget(application_icon, hero)
    app_icon.setFixedSize(64, 64)
    hero_layout.addWidget(app_icon, 0, Qt.AlignmentFlag.AlignVCenter)

    app_text = QVBoxLayout()
    app_text.setSpacing(5)
    self.about_app_name = SubtitleLabel(self._t("Manga Translator"), hero)
    self.about_app_description = BodyLabel(
        self._t("About Application Description"),
        hero,
    )
    self.about_app_description.setWordWrap(True)
    app_text.addWidget(self.about_app_name)
    app_text.addWidget(self.about_app_description)
    hero_layout.addLayout(app_text, 1)

    self.about_version_label = StrongBodyLabel(
        self._t(
            "Current Version: {version}",
            version=format_version_label(self.app_version) or self._t("Unknown"),
        ),
    )
    self.about_version_label.setAlignment(
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    )
    hero_layout.addWidget(self.about_version_label)
    page_layout.addWidget(hero)
    content = QHBoxLayout()
    content.setSpacing(18)
    self.about_resource_rows = []
    self.about_link_buttons = []

    self.about_preference_rows = []
    preferences_card, preferences_layout = _create_section_card(
        self._t("Application Preferences"),
        self._t("Settings Page Subtitle"),
        FIF.SETTING,
    )
    self.about_preferences_card = preferences_card
    preferences_grid = QGridLayout()
    preferences_grid.setHorizontalSpacing(20)
    preferences_grid.setVerticalSpacing(18)
    preferences_grid.setColumnStretch(0, 1)

    self.about_theme_combo = ComboBox()
    self.about_theme_combo.setMinimumWidth(210)
    self.about_theme_combo.activated.connect(
        lambda index: (
            self.theme_change_requested.emit(self.about_theme_combo.itemData(index))
            if index >= 0 and self.about_theme_combo.itemData(index)
            else None
        )
    )
    title_label, subtitle_label = _add_setting_row(
        preferences_grid,
        0,
        self._t("Theme:").rstrip(":："),
        self._t("desc_app_theme"),
        self.about_theme_combo,
    )
    self.about_preference_rows.append(
        (title_label, subtitle_label, "Theme:", "desc_app_theme")
    )

    self.about_language_combo = ComboBox()
    self.about_language_combo.setMinimumWidth(210)
    self.about_language_combo.activated.connect(
        lambda index: (
            self.language_change_requested.emit(
                self.about_language_combo.itemData(index)
            )
            if index >= 0 and self.about_language_combo.itemData(index)
            else None
        )
    )
    title_label, subtitle_label = _add_setting_row(
        preferences_grid,
        1,
        self._t("Language:").rstrip(":："),
        self._t("desc_app_ui_language"),
        self.about_language_combo,
    )
    self.about_preference_rows.append(
        (title_label, subtitle_label, "Language:", "desc_app_ui_language")
    )

    self.about_auto_check_checkbox = ToggleSwitch(
        checked=bool(self.config_service.get_config().app.auto_check_updates)
    )
    self.about_auto_check_checkbox.setOnText(self._t("Yes"))
    self.about_auto_check_checkbox.setOffText(self._t("No"))
    self.about_auto_check_checkbox.checkedChanged.connect(
        lambda checked: self.controller.update_single_config(
            "app.auto_check_updates", bool(checked)
        )
    )
    title_label, subtitle_label = _add_setting_row(
        preferences_grid,
        2,
        self._t("Automatically Check for Updates"),
        self._t("desc_app_auto_check_updates"),
        self.about_auto_check_checkbox,
    )
    self.about_preference_rows.append(
        (
            title_label,
            subtitle_label,
            "Automatically Check for Updates",
            "desc_app_auto_check_updates",
        )
    )
    self.about_system_proxy_checkbox = ToggleSwitch(
        checked=bool(self.config_service.get_config().app.use_system_proxy)
    )
    self.about_system_proxy_checkbox.setOnText(self._t("Yes"))
    self.about_system_proxy_checkbox.setOffText(self._t("No"))
    self.about_system_proxy_checkbox.checkedChanged.connect(
        self._on_about_system_proxy_changed
    )
    title_label, subtitle_label = _add_setting_row(
        preferences_grid,
        3,
        self._t("Use System Proxy"),
        self._t("desc_app_use_system_proxy"),
        self.about_system_proxy_checkbox,
    )
    self.about_preference_rows.append(
        (
            title_label,
            subtitle_label,
            "Use System Proxy",
            "desc_app_use_system_proxy",
        )
    )
    preferences_layout.addLayout(preferences_grid)
    content.addWidget(preferences_card, 3, Qt.AlignmentFlag.AlignTop)

    update_card, update_layout = _create_section_card(
        self._t("Software Updates"),
        self._t("Software Updates Subtitle"),
        FIF.SYNC,
    )
    self.about_update_card = update_card
    self._about_update_status_state = ("Update Check Not Run", {})
    self.about_update_status = BodyLabel(self._t("Update Check Not Run"))
    self.about_update_status.setWordWrap(True)
    update_layout.addWidget(self.about_update_status)
    self.about_commit_label = CaptionLabel(
        self._t("GitHub Commit Hash: {hash}", hash=GITHUB_COMMIT_HASH)
    )
    self.about_commit_label.setWordWrap(True)
    update_layout.addWidget(self.about_commit_label)

    mirror_row = QHBoxLayout()
    mirror_row.setSpacing(8)
    self.about_update_source_label = BodyLabel(self._t("Update Source"))
    self.about_update_mirror_combo = ComboBox()
    self.about_update_mirror_combo.setMinimumWidth(210)
    self.about_update_mirror_combo.currentIndexChanged.connect(
        self._on_about_mirror_changed
    )
    mirror_row.addWidget(self.about_update_source_label)
    mirror_row.addStretch(1)
    mirror_row.addWidget(self.about_update_mirror_combo)
    update_layout.addLayout(mirror_row)

    branch_row = QHBoxLayout()
    branch_row.setSpacing(8)
    self.about_update_branch_label = BodyLabel(self._t("Update Branch"))
    self.about_update_branch_combo = ComboBox()
    self.about_update_branch_combo.setMinimumWidth(210)
    self.about_update_branch_combo.currentIndexChanged.connect(
        self._on_about_branch_changed
    )
    branch_row.addWidget(self.about_update_branch_label)
    branch_row.addStretch(1)
    branch_row.addWidget(self.about_update_branch_combo)
    update_layout.addLayout(branch_row)

    update_buttons = QHBoxLayout()
    update_buttons.setSpacing(8)
    self.about_check_updates_button = PrimaryPushButton(self._t("Check for Updates"))
    self.about_check_updates_button.setIcon(FIF.SYNC)
    self.about_open_release_button = PushButton(self._t("Open Release Page"))
    self.about_open_release_button.setIcon(FIF.LINK)
    self.about_open_release_button.setVisible(False)
    self.about_check_updates_button.clicked.connect(self.check_for_updates)
    self.about_open_release_button.clicked.connect(self.open_latest_release)
    update_buttons.addWidget(self.about_check_updates_button)
    update_buttons.addWidget(self.about_open_release_button)
    update_buttons.addStretch(1)
    update_layout.addLayout(update_buttons)
    content.addWidget(update_card, 2, Qt.AlignmentFlag.AlignTop)
    resources = QHBoxLayout()
    resources.setSpacing(18)

    left_resources = QVBoxLayout()
    left_resources.setSpacing(18)
    directories_card, directories_layout = _create_section_card(
        self._t("Application Directories"),
        self._t("Application Directories Subtitle"),
        FIF.FOLDER,
    )
    self.about_directories_card = directories_card
    directory_grid = QGridLayout()
    directory_grid.setHorizontalSpacing(20)
    directory_grid.setVerticalSpacing(12)
    directory_grid.setColumnStretch(0, 1)
    _add_resource_row(self, directory_grid, 0, "Logs Directory", "result")
    _add_resource_row(self, directory_grid, 1, "Configuration Directory", "config")
    _add_resource_row(self, directory_grid, 2, "Prompts Directory", "dict")
    directories_layout.addLayout(directory_grid)
    left_resources.addWidget(directories_card)

    mcp_card, mcp_layout = _create_section_card(
        self._t("MCP / Agent Integration"),
        self._t("MCP Integration Subtitle"),
        FIF.ROBOT,
    )
    self.about_mcp_card = mcp_card
    mcp_root_row = QHBoxLayout()
    mcp_root_row.setSpacing(8)
    self.about_mcp_root_input = LineEdit(mcp_card)
    self.about_mcp_root_input.setClearButtonEnabled(True)
    self.about_mcp_root_input.setPlaceholderText(self._t("MCP Allowed Root Placeholder"))
    self.about_mcp_root_input.textChanged.connect(lambda _text: _reset_about_mcp_status(self))
    self.about_mcp_browse_button = PushButton(self._t("Browse..."), mcp_card)
    self.about_mcp_browse_button.setIcon(FIF.FOLDER)
    self.about_mcp_browse_button.clicked.connect(self._on_about_browse_mcp_root)
    mcp_root_row.addWidget(self.about_mcp_root_input, 1)
    mcp_root_row.addWidget(self.about_mcp_browse_button)
    mcp_layout.addLayout(mcp_root_row)

    mcp_buttons = QHBoxLayout()
    mcp_buttons.setSpacing(8)
    self.about_mcp_copy_button = PrimaryPushButton(self._t("Copy MCP Config"), mcp_card)
    self.about_mcp_copy_button.setIcon(FIF.COPY)
    self.about_mcp_copy_button.clicked.connect(self._on_about_copy_mcp_config)
    self.about_mcp_copy_prompt_button = PushButton(
        self._t("Copy AI Setup Prompt"), mcp_card
    )
    self.about_mcp_copy_prompt_button.setIcon(FIF.CHAT)
    self.about_mcp_copy_prompt_button.clicked.connect(
        self._on_about_copy_mcp_ai_prompt
    )
    self.about_mcp_preview_button = PushButton(self._t("Preview MCP Config"), mcp_card)
    self.about_mcp_preview_button.setIcon(FIF.VIEW)
    self.about_mcp_preview_button.clicked.connect(self._on_about_preview_mcp_config)
    mcp_buttons.addWidget(self.about_mcp_copy_button)
    mcp_buttons.addWidget(self.about_mcp_copy_prompt_button)
    mcp_buttons.addWidget(self.about_mcp_preview_button)
    mcp_buttons.addStretch(1)
    mcp_layout.addLayout(mcp_buttons)

    self._about_mcp_status_key = "MCP Integration Hint"
    self.about_mcp_status_label = CaptionLabel(self._t("MCP Integration Hint"), mcp_card)
    self.about_mcp_status_label.setWordWrap(True)
    mcp_layout.addWidget(self.about_mcp_status_label)
    left_resources.addWidget(mcp_card)
    left_resources.addStretch(1)
    resources.addLayout(left_resources, 3)

    right_resources = QVBoxLayout()
    right_resources.setSpacing(18)
    links_card, links_layout = _create_section_card(
        self._t("Web Resources"),
        self._t("Web Resources Subtitle"),
        FIF.LINK,
    )
    self.about_links_card = links_card
    link_buttons = QHBoxLayout()
    link_buttons.setSpacing(8)
    _add_about_link(self, link_buttons, "GitHub Repository", GITHUB_REPOSITORY_URL)
    _add_about_link(self, link_buttons, "Wiki", WIKI_URL)
    link_buttons.addStretch(1)
    links_layout.addLayout(link_buttons)
    right_resources.addWidget(links_card)

    sponsor_card, sponsor_layout = _create_section_card(
        self._t("Support the Project"),
        self._t("Support Project Subtitle"),
        FIF.HEART,
    )
    self.about_sponsor_card = sponsor_card
    self.about_sponsor_button = PrimaryPushButton(self._t("Sponsor"))
    self.about_sponsor_button.setIcon(FIF.HEART)
    self.about_sponsor_button.clicked.connect(lambda: show_sponsor_dialog(self))
    sponsor_buttons = QHBoxLayout()
    sponsor_buttons.addWidget(self.about_sponsor_button)
    sponsor_buttons.addStretch(1)
    sponsor_layout.addLayout(sponsor_buttons)
    right_resources.addWidget(sponsor_card)
    right_resources.addStretch(1)
    resources.addLayout(right_resources, 2)

    page_layout.addLayout(content)
    page_layout.addLayout(resources)
    page_layout.addStretch(1)
    _populate_about_theme_combo(self)
    _populate_about_language_combo(self)
    _populate_about_mirror_combo(self)
    _populate_about_branch_combo(self)
    scroll.setWidget(page)
    scroll.enableTransparentBackground()
    return scroll


def refresh_about_page_texts(self):
    self.about_app_name.setText(self._t("Manga Translator"))
    self.about_app_description.setText(self._t("About Application Description"))
    self.about_version_label.setText(
        self._t(
            "Current Version: {version}",
            version=format_version_label(self.app_version) or self._t("Unknown"),
        )
    )
    for (
        title_label,
        subtitle_label,
        title_key,
        subtitle_key,
    ) in self.about_preference_rows:
        title_label.setText(self._t(title_key).rstrip(":："))
        subtitle_label.setText(self._t(subtitle_key))
    for toggle in (
        self.about_auto_check_checkbox,
        self.about_system_proxy_checkbox,
    ):
        toggle.setOnText(self._t("Yes"))
        toggle.setOffText(self._t("No"))
    self.about_check_updates_button.setText(
        self._t("Checking for Updates")
        if getattr(self, "_update_check_in_progress", False)
        else self._t("Check for Updates")
    )
    self.about_open_release_button.setText(self._t("Open Release Page"))
    self.about_update_source_label.setText(self._t("Update Source"))
    self.about_update_branch_label.setText(self._t("Update Branch"))
    self.about_commit_label.setText(
        self._t("GitHub Commit Hash: {hash}", hash=GITHUB_COMMIT_HASH)
    )
    for card, title_key, subtitle_key in (
        (
            self.about_preferences_card,
            "Application Preferences",
            "Settings Page Subtitle",
        ),
        (self.about_update_card, "Software Updates", "Software Updates Subtitle"),
        (
            self.about_directories_card,
            "Application Directories",
            "Application Directories Subtitle",
        ),
        (self.about_links_card, "Web Resources", "Web Resources Subtitle"),
        (
            self.about_sponsor_card,
            "Support the Project",
            "Support Project Subtitle",
        ),
    ):
        card._about_title_label.setText(self._t(title_key))
        card._about_subtitle_label.setText(self._t(subtitle_key))
    if hasattr(self, "about_mcp_card"):
        self.about_mcp_card._about_title_label.setText(self._t("MCP / Agent Integration"))
        self.about_mcp_card._about_subtitle_label.setText(self._t("MCP Integration Subtitle"))
    if hasattr(self, "about_mcp_root_input"):
        self.about_mcp_root_input.setPlaceholderText(self._t("MCP Allowed Root Placeholder"))
    if hasattr(self, "about_mcp_browse_button"):
        self.about_mcp_browse_button.setText(self._t("Browse..."))
    if hasattr(self, "about_mcp_copy_button"):
        self.about_mcp_copy_button.setText(self._t("Copy MCP Config"))
    if hasattr(self, "about_mcp_copy_prompt_button"):
        self.about_mcp_copy_prompt_button.setText(self._t("Copy AI Setup Prompt"))
    if hasattr(self, "about_mcp_preview_button"):
        self.about_mcp_preview_button.setText(self._t("Preview MCP Config"))
    if hasattr(self, "about_mcp_status_label"):
        mcp_status_key = getattr(self, "_about_mcp_status_key", "MCP Integration Hint")
        self.about_mcp_status_label.setText(self._t(mcp_status_key))
    for title_label, path_label, button, title_key in self.about_resource_rows:
        title_label.setText(self._t(title_key))
        button.setText(self._t("Open Directory"))
    for button, title_key in self.about_link_buttons:
        button.setText(self._t(title_key))
    self.about_sponsor_button.setText(self._t("Sponsor"))
    _populate_about_theme_combo(self)
    _populate_about_language_combo(self)
    _populate_about_mirror_combo(self)
    _populate_about_branch_combo(self)
    status_state = getattr(self, "_about_update_status_state", None)
    if status_state and hasattr(self, "about_update_status"):
        status_key, status_kwargs = status_state
        render_kwargs = dict(status_kwargs)
        if status_key == "Update Source Changed" and hasattr(self, "about_update_mirror_combo"):
            render_kwargs["name"] = self.about_update_mirror_combo.currentText()
        elif status_key == "Update Branch Changed" and hasattr(self, "about_update_branch_combo"):
            render_kwargs["name"] = self.about_update_branch_combo.currentText()
        elif status_key == "Branch Switch Available Status":
            latest_info = getattr(self, "_latest_update_info", None)
            target_branch = getattr(latest_info, "target_branch", "") if latest_info else ""
            if target_branch:
                render_kwargs["branch"] = format_branch_label(self._t, target_branch)
        self.about_update_status.setText(self._t(status_key, **render_kwargs))


def set_about_update_status(self, key: str, **kwargs):
    self._about_update_status_state = (key, dict(kwargs))
    if hasattr(self, "about_update_status"):
        self.about_update_status.setText(self._t(key, **kwargs))


def show_update_dialog(self, info):
    dialog_parent = normalize_dialog_parent(self._dialog_parent())
    dialog = UpdateDialog(
        info,
        self._t,
        dialog_parent,
        on_update=self.start_update_maintenance,
    )
    dialog.exec()


class UpdateDialog:
    """Modal release summary shown when a newer version is available."""

    def __new__(
        cls,
        info,
        translate: Callable[..., str],
        parent=None,
        on_update: Callable[[], bool] | None = None,
    ):
        from PyQt6.QtWidgets import QTextBrowser
        from qfluentwidgets import Dialog

        is_branch_switch = bool(getattr(info, "is_branch_switch", False))

        dialog = Dialog("", "", parent)
        dialog.setWindowTitle(
            translate("Switch Update Branch" if is_branch_switch else "Update Available")
        )
        dialog.titleLabel.hide()
        dialog.contentLabel.hide()
        dialog.textLayout.setSpacing(8)

        heading = SubtitleLabel(
            translate("Switch Update Branch" if is_branch_switch else "New Version Available"),
            dialog,
        )
        heading.setWordWrap(True)
        if is_branch_switch:
            summary_text = translate(
                "Update Branch Switch Summary",
                current_branch=format_branch_label(translate, info.current_branch),
                target_branch=format_branch_label(translate, info.target_branch),
                current=info.current_version,
                latest=info.latest_version,
            )
        else:
            summary_text = translate(
                "Update Version Summary",
                current=info.current_version,
                latest=info.latest_version,
            )
        summary = BodyLabel(summary_text, dialog)
        summary.setWordWrap(True)
        dialog.textLayout.addWidget(heading)
        dialog.textLayout.addWidget(summary)

        commits_differ = info.current_commit != info.latest_commit
        if (
            info.current_commit
            and info.latest_commit
            and (commits_differ or info.commits_behind > 0)
        ):
            if info.commits_behind > 0:
                commit_text = translate(
                    "Update Commit Summary",
                    current=info.current_commit[:12],
                    latest=info.latest_commit[:12],
                    count=info.commits_behind,
                )
            else:
                commit_text = translate(
                    "Update Commit Switch Summary",
                    current=info.current_commit[:12],
                    latest=info.latest_commit[:12],
                )
            commit_summary = CaptionLabel(commit_text, dialog)
            commit_summary.setWordWrap(True)
            dialog.textLayout.addWidget(commit_summary)

        log_heading = StrongBodyLabel(translate("Update Log"), dialog)
        dialog.textLayout.addWidget(log_heading)

        markdown = info.release_notes or translate("No Release Notes")
        markdown_lines = markdown.splitlines()
        if markdown_lines and markdown_lines[0].lstrip().startswith("# "):
            markdown_lines = markdown_lines[1:]
            while markdown_lines and not markdown_lines[0].strip():
                markdown_lines.pop(0)

        notes = QTextBrowser(dialog)
        notes.setOpenExternalLinks(True)
        notes.document().setDefaultStyleSheet(
            "body { font-size: 14px; } "
            "h1 { font-size: 20px; margin: 8px 0 6px; } "
            "h2 { font-size: 17px; margin: 10px 0 5px; } "
            "h3 { font-size: 15px; margin: 8px 0 4px; } "
            "p { margin: 4px 0; } li { margin: 2px 0; }"
        )
        notes.setMarkdown("\n".join(markdown_lines))
        notes.setMinimumHeight(240)
        dialog.textLayout.addWidget(notes, 1)

        dialog.yesButton.hide()
        dialog.cancelButton.setText(translate("Later"))
        if on_update is not None:
            update_button = PrimaryPushButton(
                translate("Switch Now" if is_branch_switch else "Update Now"),
                dialog.buttonGroup,
            )
            update_button.clicked.connect(
                lambda: dialog.accept() if on_update() else None
            )
            dialog.buttonLayout.insertWidget(0, update_button, 1)

        release_button = PushButton(translate("Open Release Page"), dialog.buttonGroup)
        release_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(info.release_url))
        )
        dialog.buttonLayout.insertWidget(1, release_button, 1)

        _apply_flexible_size(dialog, 640, 460)
        dialog.setContentCopyable(True)
        dialog._update_info = info
        return dialog
