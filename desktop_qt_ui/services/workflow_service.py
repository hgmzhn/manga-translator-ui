"""向后兼容导出层：核心实现已下沉至 ``manga_translator.utils.text_workflow``。"""

from __future__ import annotations

import logging
import os

from manga_translator.utils.text_workflow import (
    IMAGE_FILE_GLOB_PATTERNS,
    SUPPORTED_IMAGE_EXTENSIONS,
    _load_large_json_optimized,
    _load_template_definition,
    _render_template_items,
    _strip_legacy_horizontal_tags,
    auto_detect_and_update_translations,
    batch_process_json_folder,
    batch_update_directory_translations,
    ensure_default_template_exists,
    ensure_translation_template_exists,
    export_with_custom_template,
    find_json_path,
    find_txt_files,
    generate_original_text,
    generate_text_from_template,
    generate_translated_text,
    get_application_dir,
    get_config_path,
    get_default_template_path,
    get_original_txt_path,
    get_template_path_from_config,
    get_translated_txt_path,
    get_translation_output_format,
    import_with_custom_template,
    parse_template,
    parse_translation_template_config,
    process_json_file_list,
    restore_translation_to_text,
    safe_update_large_json_from_text,
    should_restore_translation_to_text,
    smart_update_translations_from_images,
)

logger = logging.getLogger(__name__)


def create_template_selection_dialog(parent=None):
    """创建模板选择对话框（历史 UI 辅助入口）。"""
    try:
        import tkinter as tk
        from tkinter import filedialog

        if parent is None:
            root = tk.Tk()
            root.withdraw()
            parent = root

        template_path = filedialog.askopenfilename(
            parent=parent,
            title="选择翻译模板文件",
            filetypes=[
                ("JSON模板文件", "*.json"),
                ("文本模板文件", "*.txt"),
                ("所有文件", "*.*"),
            ],
            initialdir=os.path.dirname(get_default_template_path()),
        )
        return template_path if template_path else None
    except ImportError:
        logger.warning("Cannot import tkinter; file selection dialog is unavailable")
        return None
    except Exception as e:
        logger.error(f"Failed to create template selection dialog: {e}")
        return None


__all__ = [
    "IMAGE_FILE_GLOB_PATTERNS",
    "SUPPORTED_IMAGE_EXTENSIONS",
    "_load_large_json_optimized",
    "_load_template_definition",
    "_render_template_items",
    "_strip_legacy_horizontal_tags",
    "auto_detect_and_update_translations",
    "batch_process_json_folder",
    "batch_update_directory_translations",
    "create_template_selection_dialog",
    "ensure_default_template_exists",
    "ensure_translation_template_exists",
    "export_with_custom_template",
    "find_json_path",
    "find_txt_files",
    "generate_original_text",
    "generate_text_from_template",
    "generate_translated_text",
    "get_application_dir",
    "get_config_path",
    "get_default_template_path",
    "get_original_txt_path",
    "get_template_path_from_config",
    "get_translated_txt_path",
    "get_translation_output_format",
    "import_with_custom_template",
    "parse_template",
    "parse_translation_template_config",
    "process_json_file_list",
    "restore_translation_to_text",
    "safe_update_large_json_from_text",
    "should_restore_translation_to_text",
    "smart_update_translations_from_images",
]
