"""文本模板导出与回写工作流（无 UI 依赖的共享引擎实现）。"""

from __future__ import annotations

from decimal import Decimal
import glob
import json
import logging
import os
import re
import shutil
import tempfile
import time
import unicodedata
from typing import List, Tuple

from ..image_formats import IMAGE_FILE_GLOB_PATTERNS, SUPPORTED_IMAGE_EXTENSIONS
from ..runtime_paths import get_application_dir, get_config_path
from .path_manager import (
    find_json_path,
    find_txt_files,
    get_original_txt_path,
    get_translated_txt_path,
)
from .translation_template import (
    ensure_translation_template_exists,
    get_translation_output_format,
    parse_translation_template_config,
)

logger = logging.getLogger(__name__)


def restore_translation_to_text(json_path: str) -> bool:
    """
    在加载文本+模板模式下，将翻译结果写回到原文字段
    确保模板模式输出翻译而不是原文

    Args:
        json_path: JSON文件路径

    Returns:
        bool: 是否有修改并成功写回
    """
    try:
        if not os.path.exists(json_path):
            logger.warning(f"JSON file not found: {json_path}")
            return False

        # 读取JSON文件
        with open(json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        modified = False
        processed_regions = 0

        # 遍历所有图片的数据
        for image_key, image_data in data.items():
            if isinstance(image_data, dict) and 'regions' in image_data:
                regions = image_data['regions']

                for region in regions:
                    if isinstance(region, dict):
                        # 获取翻译和原文
                        translation = region.get('translation', '').strip()
                        original_text = region.get('text', '').strip()

                        # 只有翻译不为空且与原文不同时才写回
                        if translation and translation != original_text:
                            # 将翻译写回到原文字段
                            region['text'] = translation

                            # 同时更新texts数组
                            if 'texts' in region and isinstance(region['texts'], list):
                                if len(region['texts']) > 0:
                                    region['texts'][0] = translation
                                else:
                                    region['texts'] = [translation]

                            modified = True
                            processed_regions += 1
                            logger.debug(f"Restored translation to text: '{original_text}' -> '{translation}'")

        # 如果有修改，写回文件
        if modified:
            with open(json_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=4)

            logger.info(f"Processed {processed_regions} regions in {os.path.basename(json_path)}")

        return modified

    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON format in {json_path}: {e}")
        return False
    except Exception as e:
        logger.error(f"Error processing {json_path}: {e}")
        return False


def batch_process_json_folder(folder_path: str, pattern: str = "*_translations.json") -> Tuple[int, int]:
    """
    批量处理文件夹中的JSON文件，将翻译写回原文

    Args:
        folder_path: 文件夹路径
        pattern: 文件匹配模式

    Returns:
        Tuple[int, int]: (成功处理的文件数, 总文件数)
    """
    if not os.path.isdir(folder_path):
        logger.warning(f"Folder not found: {folder_path}")
        return 0, 0

    # 查找所有匹配的JSON文件
    search_pattern = os.path.join(folder_path, "**", pattern)
    json_files = glob.glob(search_pattern, recursive=True)

    successful = 0
    total = len(json_files)

    logger.info(f"Found {total} JSON files in {folder_path}")

    for json_file in json_files:
        try:
            if restore_translation_to_text(json_file):
                successful += 1
                logger.info(f"Successfully processed: {os.path.basename(json_file)}")
            else:
                logger.debug(f"No changes needed for: {os.path.basename(json_file)}")
        except Exception as e:
            logger.error(f"Failed to process {json_file}: {e}")

    return successful, total


def process_json_file_list(file_paths: List[str]) -> Tuple[int, int]:
    """
    处理指定的图片文件列表，查找对应的JSON文件并处理翻译写回

    Args:
        file_paths: 图片文件路径列表

    Returns:
        Tuple[int, int]: (成功处理的文件数, 总文件数)
    """
    successful = 0
    total = 0

    for file_path in file_paths:
        # 生成对应的JSON文件路径
        json_path = os.path.splitext(file_path)[0] + "_translations.json"

        if os.path.exists(json_path):
            total += 1
            try:
                if restore_translation_to_text(json_path):
                    successful += 1
                    logger.info(f"Processed JSON for: {os.path.basename(file_path)}")
            except Exception as e:
                logger.error(f"Failed to process JSON for {file_path}: {e}")
        else:
            logger.debug(f"No JSON file found for: {os.path.basename(file_path)}")

    return successful, total


def should_restore_translation_to_text(load_text_enabled: bool, template_enabled: bool) -> bool:
    """
    检查是否应该执行翻译写回原文的预处理

    Args:
        load_text_enabled: 是否启用了加载文本模式
        template_enabled: 是否启用了模板模式

    Returns:
        bool: 是否应该处理
    """
    result = load_text_enabled and template_enabled
    logger.debug(f"DEBUG: should_restore_translation_to_text - load_text={load_text_enabled}, template={template_enabled}, result={result}")
    return result


def parse_template(template_string: str):
    """
    Parses a free-form text template to find prefix, suffix, item_template, and separator.
    An 'item' is defined as a line containing the <original> placeholder.
    """
    output_format, template_string = parse_translation_template_config(template_string)
    logger.debug(
        f"Parsing template (output_format={output_format}):\n---\n"
        f"{template_string[:200]}...\n---"
    )
    # Find all lines containing <original>
    lines = template_string.splitlines(True)  # Keep endings to preserve original spacing
    item_line_indices = [i for i, line in enumerate(lines) if "<original>" in line]
    logger.debug(f"Found {len(item_line_indices)} lines with <original>: {item_line_indices}")

    if not item_line_indices:
        raise ValueError("Template must contain at least one '<original>' placeholder.")

    # Define the item_template from the first found item line
    first_item_line_index = item_line_indices[0]
    first_item_line = lines[first_item_line_index]

    # 提取item_template：从<original>开始到<translated>结束（不包括前缀空格和后面的逗号等）
    # 找到<original>的开始位置
    original_placeholder = "<original>"
    original_start_index = first_item_line.find(original_placeholder)

    # 找到<translated>的结束位置
    translated_placeholder = "<translated>"
    translated_end_index = first_item_line.find(translated_placeholder)
    if translated_end_index != -1:
        translated_end_index += len(translated_placeholder)
        item_template = first_item_line[original_start_index:translated_end_index]
    else:
        item_template = first_item_line[original_start_index:]

    # 提取前缀空格（从行首到<original>）
    leading_spaces = first_item_line[:original_start_index]

    # Define prefix（包含第一个item的前缀空格）
    prefix_lines = lines[:first_item_line_index]
    prefix = "".join(prefix_lines) + leading_spaces

    # Define separator and suffix
    if len(item_line_indices) > 1:
        # Separator is the content between the end of <translated> and the start of next <original>
        # This includes trailing characters on the first line (like comma) and content between lines
        second_item_line_index = item_line_indices[1]
        second_item_line = lines[second_item_line_index]

        # 从第一行的<translated>结束位置到行尾
        separator_from_first_line = first_item_line[translated_end_index:]

        # 第一行和第二行之间的内容
        separator_lines = lines[first_item_line_index + 1 : second_item_line_index]
        separator_between_lines = "".join(separator_lines)

        # 第二行从行首到<original>开始位置（前缀空格）
        second_original_start_index = second_item_line.find("<original>")
        if second_original_start_index > 0:
            separator_to_second_line = second_item_line[:second_original_start_index]
        else:
            separator_to_second_line = ""

        # 组合分隔符
        separator = separator_from_first_line + separator_between_lines + separator_to_second_line

        # Suffix is the content after the last item line's <translated>
        last_item_line_index = item_line_indices[-1]
        last_item_line = lines[last_item_line_index]
        last_translated_end_index = last_item_line.find(translated_placeholder)
        if last_translated_end_index != -1:
            last_translated_end_index += len(translated_placeholder)
            suffix_from_last_line = last_item_line[last_translated_end_index:]
        else:
            suffix_from_last_line = last_item_line

        suffix_lines = lines[last_item_line_index + 1 :]
        suffix = suffix_from_last_line + "".join(suffix_lines)
    else:
        # Only one item, so no separator, and suffix is everything after <translated>
        separator = ""
        suffix_from_first_line = first_item_line[translated_end_index:]
        suffix_lines = lines[first_item_line_index + 1 :]
        suffix = suffix_from_first_line + "".join(suffix_lines)

    logger.debug(f"Parsed template parts: prefix='{prefix.strip()}', separator='{separator.strip()}', suffix='{suffix.strip()}'")
    logger.debug(f"Item template: '{item_template}'")
    logger.debug(f"Item template (repr): {repr(item_template)}")
    logger.debug(f"Prefix (repr): {repr(prefix)}")
    logger.debug(f"Separator (repr): {repr(separator)}")
    logger.debug(f"Prefix spaces: {prefix.count(' ')}")
    logger.debug(f"Separator spaces: {separator.count(' ')}")
    return prefix, item_template, separator, suffix


def _load_template_definition(template_path: str = None):
    """统一加载输出格式与占位符模板；所有扩展名共用同一套解析逻辑。"""
    output_format = get_translation_output_format(template_path)
    if not template_path or not os.path.exists(template_path):
        return output_format, None

    with open(template_path, 'r', encoding='utf-8') as f:
        template_string = f.read()
    return output_format, parse_template(template_string)


def _render_template_items(items, template_parts, fallback_field: str) -> str:
    if template_parts is None:
        return '\n'.join(item[fallback_field] for item in items)

    prefix, item_template, separator, suffix = template_parts
    if not items:
        return prefix + suffix

    formatted_items = []
    for item in items:
        formatted_item = item_template.replace('<original>', item['original'])
        formatted_item = formatted_item.replace('<translated>', item['translated'])
        formatted_items.append(formatted_item)
    return prefix + separator.join(formatted_items) + suffix


def _resolve_default_text_export_path(
    detailed_json_path: str,
    *,
    is_translated: bool,
    output_format: str,
) -> str:
    """根据工程 JSON 路径推导原文/译文侧车文件默认输出路径。"""
    json_dir = os.path.dirname(detailed_json_path)
    json_basename = os.path.basename(detailed_json_path)
    suffix = "translated" if is_translated else "original"

    if json_dir.endswith(os.path.join('manga_translator_work', 'json')):
        work_dir = os.path.dirname(json_dir)
        image_dir = os.path.dirname(work_dir)
        image_name = json_basename.replace('_translations.json', '')
        path_builder = get_translated_txt_path if is_translated else get_original_txt_path
        for ext in SUPPORTED_IMAGE_EXTENSIONS:
            image_path = os.path.join(image_dir, image_name + ext)
            if os.path.exists(image_path):
                return path_builder(image_path, output_format=output_format)

    return os.path.splitext(detailed_json_path)[0] + f'_{suffix}.{output_format}'


def _export_text_from_json(
    detailed_json_path: str,
    template_path: str = None,
    output_path: str = None,
    *,
    is_translated: bool,
) -> str:
    """共享的 JSON -> 模板文本导出逻辑（用于导出原文与导出译文）。"""
    try:
        with open(detailed_json_path, 'r', encoding='utf-8') as f:
            source_data = json.load(f)
    except Exception as e:
        return f"Error reading JSON file: {e}"

    image_data = next(iter(source_data.values()), None)
    if not image_data or 'regions' not in image_data:
        return "Error: Could not find 'regions' list in source JSON."
    regions = image_data.get('regions', [])

    items = []
    for region in regions:
        original_text = region.get('text', '').replace('[BR]', '')
        translated_text = region.get('translation', '').replace('[BR]', '')
        if original_text.strip():
            items.append({
                'original': original_text,
                'translated': translated_text if is_translated else (translated_text if translated_text else original_text),
            })

    try:
        output_format, template_parts = _load_template_definition(template_path)
    except Exception as e:
        return f"Error reading template file: {e}"

    if not is_translated and not items:
        logger.info(
            f"No text regions found in {detailed_json_path}, "
            f"will create empty .{output_format} file"
        )

    if output_path is None:
        output_path = _resolve_default_text_export_path(
            detailed_json_path,
            is_translated=is_translated,
            output_format=output_format,
        )

    try:
        output_content = _render_template_items(
            items,
            template_parts,
            fallback_field='translated' if is_translated else 'original',
        )

        parent_dir = os.path.dirname(output_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(output_content)
        log_label = "Translated" if is_translated else "Original"
        logger.info(f"{log_label} text exported to: {output_path}")
    except Exception as e:
        return f"Error writing to output file: {e}"

    return output_path


def generate_original_text(
    detailed_json_path: str,
    template_path: str = None,
    output_path: str = None,
) -> str:
    """导出原文到TXT文件。"""
    return _export_text_from_json(
        detailed_json_path,
        template_path=template_path,
        output_path=output_path,
        is_translated=False,
    )


def generate_translated_text(
    detailed_json_path: str,
    template_path: str = None,
    output_path: str = None,
) -> str:
    """导出翻译到TXT文件。"""
    return _export_text_from_json(
        detailed_json_path,
        template_path=template_path,
        output_path=output_path,
        is_translated=True,
    )


def generate_text_from_template(
    detailed_json_path: str,
    template_path: str,
) -> str:
    """
    Generates a custom text format based on a free-form text template file.
    保留用于向后兼容，现在会同时生成原文和翻译两个文件
    """
    original_result = generate_original_text(detailed_json_path, template_path)
    if original_result.startswith("Error"):
        logger.warning(f"Failed to generate original text: {original_result}")

    translated_result = generate_translated_text(detailed_json_path, template_path)
    if translated_result.startswith("Error"):
        return translated_result

    return translated_result


def get_template_path_from_config(custom_path: str = None) -> str:
    """
    获取模板文件路径，支持自定义路径

    Args:
        custom_path: 用户指定的自定义模板路径

    Returns:
        str: 最终使用的模板路径
    """
    base_path = get_application_dir()

    # 优先级: 用户指定 > 环境变量 > 默认路径
    if custom_path:
        path_to_check = custom_path if os.path.isabs(custom_path) else os.path.join(base_path, custom_path)
        if os.path.exists(path_to_check):
            logger.debug(f"Using user-provided template path: {path_to_check}")
            return path_to_check

    env_template = os.environ.get('MANGA_TEMPLATE_PATH')
    if env_template:
        path_to_check = env_template if os.path.isabs(env_template) else os.path.join(base_path, env_template)
        if os.path.exists(path_to_check):
            logger.debug(f"Using environment variable template path: {path_to_check}")
            return path_to_check

    default_path = get_default_template_path()
    logger.debug(f"Using default template path: {default_path}")
    return default_path


def export_with_custom_template(
    json_path: str,
    template_path: str = None,
    output_path: str = None,
) -> str:
    """使用自定义模板导出翻译文件。"""
    if not os.path.exists(json_path):
        return f"错误：JSON文件不存在: {json_path}"

    final_template_path = get_template_path_from_config(template_path)
    if not os.path.exists(final_template_path):
        return f"错误：模板文件不存在: {final_template_path}"

    if output_path is None:
        base_name = os.path.splitext(json_path)[0]
        output_path = base_name + ".txt"

    try:
        result_path = generate_text_from_template(json_path, final_template_path)
        if result_path and os.path.exists(result_path):
            return f"成功导出到: {result_path}"
        return f"导出失败: {result_path}"
    except Exception as e:
        return f"导出过程中出错: {e}"


def import_with_custom_template(
    txt_path: str,
    json_path: str = None,
    template_path: str = None,
) -> str:
    """使用自定义模板从TXT文件导入翻译到JSON。"""
    if not os.path.exists(txt_path):
        return f"错误：TXT文件不存在: {txt_path}"

    if json_path is None:
        base_name = os.path.splitext(txt_path)[0]
        json_path = base_name + ".json"

    if not os.path.exists(json_path):
        return f"错误：JSON文件不存在: {json_path}"

    final_template_path = get_template_path_from_config(template_path)
    if not os.path.exists(final_template_path):
        return f"错误：模板文件不存在: {final_template_path}"

    try:
        return safe_update_large_json_from_text(txt_path, json_path, final_template_path)
    except Exception as e:
        return f"导入过程中出错: {e}"


def get_default_template_path() -> str:
    """获取默认模板文件路径"""
    return get_config_path("translation_template.json")


def ensure_default_template_exists() -> str:
    """确保默认模板存在，并复用核心层的统一默认内容。"""
    return ensure_translation_template_exists()


def smart_update_translations_from_images(
    image_file_paths: List[str],
    template_path: str = None,
) -> str:
    """
    根据加载的图片文件路径，智能匹配对应的JSON和TXT文件进行翻译更新
    支持新的目录结构和向后兼容
    """
    if not image_file_paths:
        return "错误：未提供图片文件路径"

    if template_path is None:
        template_path = ensure_default_template_exists()
        if template_path is None:
            return "错误：无法创建或找到默认模板文件"

    if not os.path.exists(template_path):
        return f"错误：模板文件不存在: {template_path}"

    results = []

    for image_path in image_file_paths:
        if not os.path.exists(image_path):
            results.append(f"✗ {os.path.basename(image_path)}: 图片文件不存在")
            continue

        json_path = find_json_path(image_path)
        original_txt_path, translated_txt_path = find_txt_files(image_path)

        if not json_path:
            results.append(f"- {os.path.basename(image_path)}: 未找到JSON文件")
            continue

        txt_path = original_txt_path if original_txt_path else translated_txt_path

        if not txt_path:
            results.append(f"- {os.path.basename(image_path)}: 未找到TXT文件")
            continue

        try:
            result = safe_update_large_json_from_text(txt_path, json_path, template_path)
            results.append(f"✓ {os.path.basename(image_path)}: {result}")
        except Exception as e:
            results.append(f"✗ {os.path.basename(image_path)}: 更新失败 - {e}")

    if not results:
        return "未找到任何可处理的文件"

    successful = len([r for r in results if r.startswith("✓")])
    total = len(results)

    return f"批量翻译更新完成 (成功: {successful}/{total}):\n" + "\n".join(results)


def auto_detect_and_update_translations(
    directory_or_files,
    template_path: str = None,
) -> str:
    """自动检测并更新翻译 - 支持目录或文件列表。"""
    if isinstance(directory_or_files, str):
        if os.path.isdir(directory_or_files):
            image_files = []

            for ext in IMAGE_FILE_GLOB_PATTERNS:
                pattern = os.path.join(directory_or_files, "**", ext)
                image_files.extend(glob.glob(pattern, recursive=True))
                pattern = os.path.join(directory_or_files, "**", ext.upper())
                image_files.extend(glob.glob(pattern, recursive=True))

            if not image_files:
                return f"在目录 {directory_or_files} 中未找到任何图片文件"

            return smart_update_translations_from_images(image_files, template_path)
        return f"错误：目录不存在: {directory_or_files}"

    if isinstance(directory_or_files, list):
        return smart_update_translations_from_images(directory_or_files, template_path)

    return "错误：参数类型不正确，需要目录路径或图片文件路径列表"


def _load_large_json_optimized(json_file_path: str):
    """优化的大文件JSON加载"""
    try:
        import ijson

        with open(json_file_path, 'rb') as f:
            return dict(ijson.kvitems(f, '', use_float=True))
    except ImportError:
        logger.warning("ijson is unavailable; using standard loading for large files")
        with open(json_file_path, 'r', encoding='utf-8') as f:
            return json.load(f)


def _strip_legacy_horizontal_tags(text):
    """剥除已废除的 <H>...</H> 局部横排标记（保留内文）。

    渲染管线已删除全部 <H> 消费方，字面标记会被当普通字符画上成品图；
    局部横排改用富文本 tcy（旧 <H> 协议已废除）。
    """
    if not isinstance(text, str):
        return text
    if '<H>' not in text and '</H>' not in text:
        return text
    return text.replace('<H>', '').replace('</H>', '')


def safe_update_large_json_from_text(
    text_file_path: str,
    json_file_path: str,
    template_path: str,
) -> str:
    """安全地更新大型JSON文件，保护原始数据完整性。"""
    logger.debug(
        f"Starting safe update. TXT: '{os.path.basename(text_file_path)}', "
        f"JSON: '{os.path.basename(json_file_path)}'"
    )

    for file_path, name in [(text_file_path, "TXT"), (json_file_path, "JSON"), (template_path, "模板")]:
        if not os.path.exists(file_path):
            return f"错误：{name}文件不存在: {file_path}"

    json_size_mb = os.path.getsize(json_file_path) / (1024 * 1024)
    logger.info(f"Processing JSON file: {os.path.basename(json_file_path)} ({json_size_mb:.2f} MB)")

    try:
        logger.debug("Reading template and text files.")
        with open(template_path, 'r', encoding='utf-8') as f:
            template_string = f.read()
        with open(text_file_path, 'r', encoding='utf-8') as f:
            text_content = f.read()
    except Exception as e:
        return f"错误：读取输入文件失败: {e}"

    try:
        prefix, item_template, separator, suffix = parse_template(template_string)
    except ValueError as e:
        return f"错误：解析模板失败: {e}"

    logger.debug("Parsing translations from text content.")
    translations = {}

    try:
        parsed_json = json.loads(text_content)
        if isinstance(parsed_json, dict):
            translations = parsed_json
            logger.info(f"Parsed JSON directly; found {len(translations)} translations")
        else:
            raise ValueError("Not a dict")
    except (json.JSONDecodeError, ValueError):
        if prefix and text_content.startswith(prefix):
            text_content = text_content[len(prefix):]
        if suffix and text_content.endswith(suffix):
            text_content = text_content[:-len(suffix)]

        if separator:
            items = text_content.split(separator)
            if len(items) == 1 and ',' in text_content:
                items = re.split(r'",\s*"', text_content)
        else:
            items = [text_content] if text_content.strip() else []
        logger.debug(f"Found {len(items)} items in text file.")

        parts = re.split(f'({re.escape("<original>")}|{re.escape("<translated>")})', item_template)
        parser_regex_str = ""
        group_order = []
        for part in parts:
            if part == "<original>":
                parser_regex_str += "(.+?)"
                group_order.append("original")
            elif part == "<translated>":
                parser_regex_str += "(.*)"
                group_order.append("translated")
            else:
                parser_regex_str += re.escape(part)

        parser_regex_str += "$"
        parser_regex = re.compile(parser_regex_str, re.DOTALL)

        for item in items:
            item_stripped = item.strip()
            if not item_stripped:
                continue

            match = parser_regex.search(item)
            if match:
                try:
                    result = {}
                    for j, group_name in enumerate(group_order):
                        captured_string = match.group(j + 1)
                        result[group_name] = captured_string
                    translations[result['original']] = result['translated']
                except (IndexError, KeyError):
                    continue

    if not translations:
        logger.warning(f"Could not parse any translations from '{os.path.basename(text_file_path)}'.")
        return "错误：未能从TXT文件中解析出任何翻译内容"

    logger.info(f"Parsed {len(translations)} translations")

    def normalize_text(text):
        """标准化文本：去除特殊字符、统一空白字符"""
        text = ''.join(ch for ch in text if unicodedata.category(ch)[0] not in ['C', 'Z'] and ch != '\ufffd')
        return ' '.join(text.split())

    normalized_to_original = {}
    for original_text in translations.keys():
        normalized = normalize_text(original_text)
        normalized_to_original[normalized] = original_text
        if len(normalized_to_original) <= 3:
            logger.debug(f"Normalized mapping: '{original_text}' -> '{normalized}'")

    backup_path = None
    temp_path = None
    try:
        start_time = time.time()

        if json_size_mb > 50:
            logger.debug(f"Loading large file with streaming parser: {os.path.basename(json_file_path)}")
            source_data = _load_large_json_optimized(json_file_path)
        else:
            logger.debug(f"Loading JSON file into memory: {os.path.basename(json_file_path)}")
            with open(json_file_path, 'r', encoding='utf-8') as f:
                source_data = json.load(f)

        load_time = time.time() - start_time
        logger.info(f"JSON loaded in {load_time:.2f} seconds")

        logger.debug("Updating translations in memory.")
        updated_count = 0
        image_key = next(iter(source_data.keys()), None)

        if not image_key or 'regions' not in source_data[image_key]:
            return "错误：JSON文件格式不正确，找不到regions数据"

        start_time = time.time()

        for region in source_data[image_key]['regions']:
            original_text = region.get('text', '')

            if original_text in translations:
                old_translation = region.get('translation', '')
                new_translation = _strip_legacy_horizontal_tags(translations[original_text])

                if old_translation != new_translation:
                    region['translation'] = new_translation
                    # 写纯文本译文必须同步失效富文本文档（渲染时 rich 优先，
                    # 不清会导致成图渲染旧译文；与 editor_controller 写入姿势一致）
                    region.pop('translation_rich', None)
                    updated_count += 1
                    logger.debug(f"Updating translation: '{original_text[:30]}...' -> '{new_translation[:30]}...'")
            else:
                normalized = normalize_text(original_text)
                logger.debug(f"Exact match failed; trying fuzzy match: '{original_text}' -> '{normalized}'")
                if normalized in normalized_to_original:
                    matched_original = normalized_to_original[normalized]
                    old_translation = region.get('translation', '')
                    new_translation = _strip_legacy_horizontal_tags(translations[matched_original])

                    logger.debug(
                        f"Fuzzy match succeeded: '{original_text}' -> '{matched_original}', "
                        f"old='{old_translation}', new='{new_translation}'"
                    )

                    if old_translation != new_translation:
                        region['translation'] = new_translation
                        region.pop('translation_rich', None)
                        updated_count += 1
                else:
                    logger.debug(f"Fuzzy match also failed: '{normalized}' not in normalized_to_original")

        update_time = time.time() - start_time
        logger.info(f"Update completed in {update_time:.2f} seconds; updated {updated_count} entries")

        # 导入翻译并渲染：无论导入内容是否与现有 translation 完全相同，
        # 只要这次走了导入流程，后续渲染都应重新执行文字缩放。
        source_data[image_key]['skip_font_scaling'] = False

        logger.debug("Writing updated data to temporary file.")
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            delete=False,
            dir=os.path.dirname(json_file_path),
            suffix='.tmp',
        ) as temp_file:
            temp_path = temp_file.name

            class OptimizedJSONEncoder(json.JSONEncoder):
                def default(self, obj):
                    if isinstance(obj, Decimal):
                        return float(obj)
                    if hasattr(obj, 'tolist'):
                        return obj.tolist()
                    if hasattr(obj, '__int__'):
                        return int(obj)
                    if hasattr(obj, '__float__'):
                        return float(obj)
                    return super().default(obj)

            start_time = time.time()
            json.dump(source_data, temp_file, ensure_ascii=False, indent=4, cls=OptimizedJSONEncoder)

        write_time = time.time() - start_time
        logger.info(f"Temporary file written in {write_time:.2f} seconds")

        logger.debug(f"Atomically replacing destination file: {os.path.basename(json_file_path)}")
        os.replace(temp_path, json_file_path)
        temp_path = None

        logger.debug("Clearing source data from memory.")
        del source_data

        try:
            logger.debug("Verifying integrity of written JSON file.")
            with open(json_file_path, 'r', encoding='utf-8') as f:
                json.load(f)
            logger.info("File integrity verification passed")
        except Exception:
            logger.error("File integrity check failed! Restoring backup.")
            if backup_path and os.path.exists(backup_path):
                shutil.copy2(backup_path, json_file_path)
                return "错误：文件写入后验证失败，已恢复备份。请检查磁盘空间和文件权限。"

        try:
            logger.debug("Cleaning up old backups.")
            backup_pattern = f"{json_file_path}.backup_*"
            backup_files = sorted(glob.glob(backup_pattern), reverse=True)
            for old_backup in backup_files[3:]:
                try:
                    os.remove(old_backup)
                    logger.debug(f"Deleting old backup: {os.path.basename(old_backup)}")
                except Exception:
                    pass
        except Exception:
            pass

        return f"成功更新 {updated_count} 条翻译 (总时间: {load_time + update_time + write_time:.2f}秒)"

    except Exception as e:
        error_msg = f"错误：更新过程中出现异常: {e}"
        backup_recovery = "not attempted"

        if temp_path and os.path.exists(temp_path):
            try:
                logger.debug(f"Cleaning up temporary file: {temp_path}")
                os.remove(temp_path)
            except Exception:
                pass

        if backup_path and os.path.exists(backup_path):
            try:
                logger.warning("Exception occurred, attempting to restore backup.")
                shutil.copy2(backup_path, json_file_path)
                error_msg += " (已恢复备份文件)"
                backup_recovery = "restored"
            except Exception:
                error_msg += " (备份恢复失败，请手动恢复)"
                backup_recovery = "failed"

        logger.error("Error updating translations: %s (backup recovery: %s)", e, backup_recovery)
        return error_msg

    finally:
        logger.debug("Running final garbage collection.")


def batch_update_directory_translations(
    directory_path: str,
    template_path: str = None,
    pattern: str = "*_translations.json",
) -> str:
    """批量更新目录中所有JSON文件的翻译。"""
    logger.debug(f"Starting batch update in directory: '{directory_path}' with pattern '{pattern}'")

    if not os.path.isdir(directory_path):
        return f"错误：目录不存在: {directory_path}"

    if template_path is None:
        logger.debug("No template path provided, using default.")
        template_path = ensure_default_template_exists()
        if template_path is None:
            return "错误：无法创建或找到默认模板文件"

    if not os.path.exists(template_path):
        return f"错误：模板文件不存在: {template_path}"
    logger.debug(f"Using template: {template_path}")

    search_pattern = os.path.join(directory_path, "**", pattern)
    json_files = glob.glob(search_pattern, recursive=True)
    logger.debug(f"Found {len(json_files)} JSON files: {json_files}")

    if not json_files:
        return f"在目录 {directory_path} 中未找到匹配 '{pattern}' 的JSON文件"

    results = []
    for json_path in json_files:
        logger.debug(f"Processing file: {json_path}")

        json_dir = os.path.dirname(json_path)
        json_basename = os.path.basename(json_path)

        if json_dir.endswith(os.path.join('manga_translator_work', 'json')):
            work_dir = os.path.dirname(json_dir)
            image_dir = os.path.dirname(work_dir)
            image_name = json_basename.replace('_translations.json', '')

            image_path = None
            for ext in SUPPORTED_IMAGE_EXTENSIONS:
                candidate = os.path.join(image_dir, image_name + ext)
                if os.path.exists(candidate):
                    image_path = candidate
                    break

            if image_path:
                txt_path = get_original_txt_path(image_path, create_dir=False)
            else:
                txt_path = os.path.splitext(json_path)[0] + ".txt"
        else:
            txt_path = os.path.splitext(json_path)[0] + ".txt"

        if not os.path.exists(txt_path):
            logger.warning(f"Could not find matching TXT file for '{os.path.basename(json_path)}', skipping.")
            results.append(f"- {os.path.basename(json_path)}: 未找到对应的TXT文件 ({os.path.basename(txt_path)})")
            continue

        try:
            result = safe_update_large_json_from_text(txt_path, json_path, template_path)
            results.append(f"✓ {os.path.basename(json_path)}: {result}")
        except Exception as e:
            logger.error(f"An exception occurred while processing '{os.path.basename(json_path)}': {e}", exc_info=True)
            results.append(f"✗ {os.path.basename(json_path)}: 更新失败 - {e}")

    successful = len([r for r in results if r.startswith("✓")])
    total = len(json_files)
    summary = f"批量更新完成 (处理: {successful}/{total}):\n" + "\n".join(results)
    logger.debug("Batch update completed (processed: %s/%s); files: %s", successful, total, json_files)
    return summary
