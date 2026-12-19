from PyQt6.QtCore import QTimer
from services.workflow_pipeline_service import build_workflow_pipeline


def _set_progress_state(self, state: str):
    return


def _set_start_button_state(self, state: str):
    return


def update_workflow_mode_description(self, index: int | None = None):
    """根据翻译流程模式更新翻译页标题下方的介绍文字。"""
    if not hasattr(self, "translation_page_subtitle"):
        return

    if index is None:
        if hasattr(self, "workflow_mode_combo"):
            index = self.workflow_mode_combo.currentIndex()
        else:
            index = 0

    mode_keys = {
        0: "Normal Translation",
        1: "Export Translation",
        2: "Export Original Text",
        3: "Translate JSON Only",
        4: "Import Translation and Render",
        5: "Colorize Only",
        6: "Upscale Only",
        7: "Inpaint Only",
        8: "Replace Translation",
    }
    tip_keys = {
        0: "Tip: Standard translation pipeline with detection, OCR, translation and rendering",
        1: "Tip: After exporting, check manga_translator_work/translations/ for imagename_translated.txt files",
        2: "Tip: After exporting, manually translate imagename_original.txt in manga_translator_work/originals/, then use 'Import Translation and Render' mode",
        3: "Tip: Requires existing JSON data. The app reads original text from JSON, translates it, writes results back to JSON, and deletes imagename_original.txt after success",
        4: "Tip: Will read TXT files from manga_translator_work/originals/ or translations/ and render (prioritize _original.txt)",
        5: "Tip: Only colorize images, no detection, OCR, translation or rendering",
        6: "Tip: Only upscale images, no detection, OCR, translation or rendering",
        7: "Tip: Detect text regions and inpaint to output clean images, no translation or rendering",
        8: "Tip: Place translated images in manga_translator_work/translated_images with matching filenames. The app extracts translated text, matches regions on raw images, inpaints originals, and renders translated text.",
    }
    try:
        local_json_export = bool(
            self.config_service.get_config().cli.export_from_local_json
        )
    except Exception:
        local_json_export = False
    if local_json_export:
        tip_keys[1] = "Tip: Reads existing local JSON and exports translated text only; no detection, OCR, API translation, or JSON write-back"
        tip_keys[2] = "Tip: Reads existing local JSON and exports original text only; no detection, OCR, API translation, or JSON write-back"
    mode_key = mode_keys.get(index, mode_keys[0])
    tip_key = tip_keys.get(index, tip_keys[0])
    if hasattr(self, "translation_page_title"):
        self.translation_page_title.setText(self._t(mode_key))
    self.translation_page_subtitle.setText(self._t(tip_key))
    refresh_workflow_pipeline(self)


def refresh_workflow_pipeline(self):
    """根据当前工作流模式和参数配置刷新翻译页中的可执行流程步骤条。"""
    pipeline_bar = getattr(self, "workflow_pipeline_bar", None)
    if pipeline_bar is None:
        return
    try:
        config = self.config_service.get_config()
    except Exception:
        return

    display_mappings = {}
    controller = getattr(self, "controller", None)
    if controller is not None and hasattr(controller, "get_display_mapping"):
        for map_key in ("colorizer", "upscaler", "realcugan_model", "translator", "renderer"):
            try:
                mapping = controller.get_display_mapping(map_key)
                if mapping:
                    display_mappings[map_key] = mapping
            except Exception:
                pass

    steps = build_workflow_pipeline(
        config,
        translate=self._t,
        display_mappings=display_mappings,
    )
    pipeline_bar.set_steps(steps)


def sync_skip_existing_from_config(self):
    """根据 cli.overwrite 同步翻译页“跳过已有输出（增量翻译）”开关状态。"""
    switch = getattr(self, "skip_existing_switch", None)
    if switch is None:
        return
    try:
        overwrite = bool(self.config_service.get_config().cli.overwrite)
    except Exception:
        return
    switch.setCheckedSilently(not overwrite)


def on_skip_existing_toggled(self, checked: bool):
    """切换翻译页增量跳过开关，并与设置页 cli.overwrite 保持双向同步。"""
    overwrite = not bool(checked)
    controller = getattr(self, "controller", None)
    if controller is not None and hasattr(controller, "update_single_config"):
        controller.update_single_config("cli.overwrite", overwrite)
    else:
        config = self.config_service.get_config()
        config.cli.overwrite = overwrite
        self.config_service.set_config(config)
        self.config_service.save_config_file()

    bindings = getattr(self, "_settings_value_bindings", None) or {}
    overwrite_binding = bindings.get("cli.overwrite")
    if overwrite_binding is not None:
        widget = overwrite_binding[0]
        if hasattr(widget, "setCheckedSilently"):
            try:
                widget.setCheckedSilently(overwrite)
            except RuntimeError:
                pass
    refresh_workflow_pipeline(self)


def navigate_to_setting(self, full_key: str, tab_id: str | None = None) -> bool:
    """切换到设置页并定位、滚动并高亮指定的设置项。"""
    if hasattr(self, "_switch_content_page"):
        self._switch_content_page("settings")

    if not getattr(self, "_settings_ui_ready", False):
        try:
            config = self.config_service.get_config().model_dump()
            self.set_parameters(config)
        except Exception:
            pass
    if not getattr(self, "_settings_ui_ready", False):
        self._pending_setting_navigation = (full_key, tab_id)
        return True

    tab_by_key = getattr(self, "_settings_tab_by_key", {}) or {}
    rows_by_key = getattr(self, "_settings_rows_by_key", {}) or {}
    resolved_tab_id = tab_by_key.get(full_key) or tab_id

    route_map = getattr(self, "settings_tab_id_to_route", {}) or {}
    route_key = route_map.get(resolved_tab_id) if resolved_tab_id else None
    if route_key:
        if hasattr(self, "settings_tabs"):
            try:
                self.settings_tabs.setCurrentItem(route_key)
            except Exception:
                pass
        switcher = getattr(self, "_switch_settings_tab", None)
        if callable(switcher):
            switcher(route_key)

    row = rows_by_key.get(full_key)
    if row is None:
        return bool(route_key)

    if hasattr(row, "_activate"):
        try:
            row._activate()
        except RuntimeError:
            return False

    scroll_area = (getattr(self, "settings_tab_scroll_areas", {}) or {}).get(resolved_tab_id)

    def _scroll_and_focus():
        try:
            if scroll_area is not None:
                scroll_area.ensureWidgetVisible(row, 0, 80)
            widgets = getattr(row, "_widgets", None) or []
            if widgets:
                widgets[0].setFocus()
        except RuntimeError:
            pass

    QTimer.singleShot(0, _scroll_and_focus)
    return True







def update_progress(self, current: int, total: int, message: str = ""):
    """更新进度条。"""
    progress_state = (int(current), int(total), str(message or ""))
    if getattr(self, "_last_progress_state", None) == progress_state:
        return
    self._last_progress_state = progress_state

    if total > 0:
        self.progress_bar.setMaximum(total)
        self.progress_bar.setValue(current)
        percentage = int((current / total) * 100) if total > 0 else 0
        self.progress_count_label.setText(f"{current}/{total} ({percentage}%)")
        if hasattr(self, "progress_info_label"):
            self.progress_info_label.setText(message or f"已完成 {current}/{total}")

        if not getattr(self, "_progress_active", False):
            self._progress_active = True
            _set_progress_state(self, "active")
    else:
        self._progress_active = False
        self.progress_bar.setMaximum(100)
        self.progress_bar.setValue(0)
        self.progress_count_label.setText("0/0 (0%)")
        if hasattr(self, "progress_info_label"):
            self.progress_info_label.setText("")
        _set_progress_state(self, "idle")


def reset_progress(self):
    """重置进度条为初始状态（灰色）。"""
    self._last_progress_state = None
    self._progress_active = False
    self.progress_bar.setMaximum(100)
    self.progress_bar.setValue(0)
    self.progress_count_label.setText("0/0 (0%)")
    if hasattr(self, "progress_info_label"):
        self.progress_info_label.setText("")
    _set_progress_state(self, "idle")


def on_translation_state_changed(self, is_translating: bool):
    """根据翻译状态更新开始/停止按钮。"""
    # 文件列表保持可选择，以便翻译期间仍可从主页进入编辑器；文件增删
    # 控件和业务层修改入口继续锁定，避免改变当前任务的输入。
    for name in (
        "add_files_button",
        "add_folder_button",
        "clear_list_button",
        "skip_existing_switch",
        "env_page",
    ):
        widget = getattr(self, name, None)
        if widget is not None:
            widget.setEnabled(not is_translating)

    file_list = getattr(self, "file_list", None)
    if file_list is not None and hasattr(file_list, "set_remove_enabled"):
        file_list.set_remove_enabled(not is_translating)

    if is_translating:
        self.start_button.setEnabled(False)
        self.start_button.setText(self._t("Starting..."))
        QTimer.singleShot(2000, self._enable_stop_button)
    else:
        self.start_button.setEnabled(True)
        _set_start_button_state(self, "ready")

        try:
            self.start_button.clicked.disconnect()
        except TypeError:
            pass
        self.start_button.clicked.connect(self.controller.start_backend_task)
        self.update_start_button_text()


def enable_stop_button(self):
    """启用停止按钮（延迟调用）。"""
    if (
        self.controller.state_manager.is_translating()
        and not getattr(self.controller, "_stop_requested", False)
    ):
        self.start_button.setEnabled(True)
        self.start_button.setText(self._t("Stop Translation"))
        _set_start_button_state(self, "stop")
        try:
            self.start_button.clicked.disconnect()
        except TypeError:
            pass
        self.start_button.clicked.connect(self.controller.stop_task)


def set_stopping_state(self):
    """设置按钮为“停止中...”状态，避免重复点击。"""
    self.start_button.setEnabled(False)
    self.start_button.setText(self._t("Stopping..."))
    _set_start_button_state(self, "stopping")
    try:
        self.start_button.clicked.disconnect()
    except TypeError:
        pass


def sync_workflow_mode_from_config(self):
    """从配置同步下拉框的选择。"""
    try:
        config = self.config_service.get_config()
        self.workflow_mode_combo.blockSignals(True)
        try:
            if config.cli.replace_translation:
                self.workflow_mode_combo.setCurrentIndex(8)
            elif config.cli.inpaint_only:
                self.workflow_mode_combo.setCurrentIndex(7)
            elif config.cli.upscale_only:
                self.workflow_mode_combo.setCurrentIndex(6)
            elif config.cli.colorize_only:
                self.workflow_mode_combo.setCurrentIndex(5)
            elif config.cli.load_text:
                self.workflow_mode_combo.setCurrentIndex(4)
            elif config.cli.translate_json_only:
                self.workflow_mode_combo.setCurrentIndex(3)
            elif config.cli.template:
                self.workflow_mode_combo.setCurrentIndex(2)
            elif config.cli.generate_and_export:
                self.workflow_mode_combo.setCurrentIndex(1)
            else:
                self.workflow_mode_combo.setCurrentIndex(0)
        finally:
            self.workflow_mode_combo.blockSignals(False)
        sync_skip_existing_from_config(self)
        update_workflow_mode_description(self, self.workflow_mode_combo.currentIndex())
    except Exception as e:
        print(f"Error syncing workflow mode: {e}")


def on_workflow_mode_changed(self, index: int):
    """处理翻译流程模式改变并持久化。"""
    config = self.config_service.get_config()

    config.cli.load_text = False
    config.cli.translate_json_only = False
    config.cli.template = False
    config.cli.generate_and_export = False
    config.cli.colorize_only = False
    config.cli.upscale_only = False
    config.cli.inpaint_only = False
    config.cli.replace_translation = False

    if index == 1:
        config.cli.generate_and_export = True
    elif index == 2:
        config.cli.template = True
    elif index == 3:
        config.cli.translate_json_only = True
    elif index == 4:
        config.cli.load_text = True
    elif index == 5:
        config.cli.colorize_only = True
    elif index == 6:
        config.cli.upscale_only = True
    elif index == 7:
        config.cli.inpaint_only = True
    elif index == 8:
        config.cli.replace_translation = True

    self.config_service.set_config(config)
    self.config_service.save_config_file()
    self.update_start_button_text()
    update_workflow_mode_description(self, index)


def update_start_button_text(self):
    """根据当前模式更新开始按钮文案。"""
    if self.controller.state_manager.is_translating():
        return

    try:
        config = self.config_service.get_config()
        if config.cli.replace_translation:
            self.start_button.setText(self._t("Start Replace Translation"))
        elif config.cli.inpaint_only:
            self.start_button.setText(self._t("Start Inpainting"))
        elif config.cli.upscale_only:
            self.start_button.setText(self._t("Start Upscaling"))
        elif config.cli.colorize_only:
            self.start_button.setText(self._t("Start Colorizing"))
        elif config.cli.translate_json_only:
            self.start_button.setText(self._t("Start JSON Translation"))
        elif config.cli.load_text:
            self.start_button.setText(self._t("Import Translation and Render"))
        elif config.cli.template:
            self.start_button.setText(self._t("Generate Original Text Template"))
        elif config.cli.generate_and_export:
            self.start_button.setText(self._t("Export Translation"))
        else:
            self.start_button.setText(self._t("Start Translation"))
    except Exception as e:
        self.start_button.setText(self._t("Start Translation"))
        print(f"Could not update button text: {e}")
