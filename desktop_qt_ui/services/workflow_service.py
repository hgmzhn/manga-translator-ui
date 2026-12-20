import json
import logging
import os
import re
import sys
from typing import List, Tuple

# 添加项目根目录到路径以便导入path_manager
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
from manga_translator.image_formats import (
    IMAGE_FILE_GLOB_PATTERNS,
)
from manga_translator.output_lock import publication_lock
from manga_translator.output_paths import (
    atomic_write_bytes,
    file_version,
    path_key,
    project_page_key,
    valid_output,
    write_text_export,
)
from manga_translator.output_publication import (
    publication_target,
    require_complete_project,
)
from manga_translator.runtime_paths import get_config_path
from manga_translator.utils.path_manager import (
    find_json_path,
    find_txt_files,
    get_original_txt_path,
    get_translated_txt_path,
    project_source_path,
)
from manga_translator.utils.translation_template import (
    ensure_translation_template_exists,
    get_translation_output_format,
    parse_template,
    render_page_text,
    resolve_translation_template,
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
            
        target = publication_target(json_path, None)
        require_complete_project(target)
        version = file_version(os.stat(target))
        with open(target, encoding="utf-8-sig") as f:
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
            payload = json.dumps(data, ensure_ascii=False, indent=4).encode("utf-8")
            with publication_lock(target):
                require_complete_project(target)
                if publication_target(json_path, None) != target or file_version(os.stat(target)) != version:
                    raise OSError("Project changed during text restore")
                atomic_write_bytes(target, payload)
            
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
    import glob
    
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

def _project_text_target(project, page_key, output_format, *, original):
    """Resolve the page inside this project directory; never follow an external JSON key."""
    source = project_source_path(project, (page_key,))
    if source:
        resolve = get_original_txt_path if original else get_translated_txt_path
        return resolve(source, output_format=output_format, create_dir=False)
    suffix = "original" if original else "translated"
    return f"{os.path.splitext(project)[0]}_{suffix}.{output_format}"


def _generate_project_text(
    project: str, template_path: str | None, output_path: str | None, source_path: str | None, *, original: bool,
) -> str:
    """Export one page. A shared JSON file alone cannot identify the current image."""
    try:
        require_complete_project(project)
        with open(project, encoding="utf-8-sig") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or not data:
            return "Error: Expected a non-empty project object."
        if source_path:
            key = project_page_key(data, source_path)
            if key is None and len(data) == 1:
                # Only a confirmed sidecar may use a moved or unlabelled page.
                sidecar = find_json_path(source_path)
                if sidecar and path_key(sidecar) == path_key(project):
                    key = project_page_key(data, source_path, sidecar=True, allow_unlabelled=True)
            if key is None:
                return "Error: No matching page in the project."
        elif len(data) == 1:
            key = next(iter(data))
        else:
            return "Error: A source image is required for a multi-page project."

        page = data[key]
        regions = page.get("regions") if isinstance(page, dict) else page
        if not isinstance(regions, list):
            return "Error: Could not find 'regions' list in source JSON."
    except Exception as exc:
        return f"Error reading JSON file: {exc}"

    try:
        output_format, content = render_page_text(regions, template_path, original=original)
    except Exception as exc:
        return f"Error reading template file: {exc}"

    try:
        if output_path is None:
            if source_path:
                resolve = get_original_txt_path if original else get_translated_txt_path
                output_path = resolve(source_path, output_format=output_format, create_dir=False)
            else:
                output_path = _project_text_target(project, key, output_format, original=original)
        field = "original" if original else "translated"
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        write_text_export(output_path, content)
        logger.info("%s text exported to: %s", field.capitalize(), output_path)
        return output_path
    except Exception as exc:
        return f"Error writing to output file: {exc}"


def generate_original_text(
    detailed_json_path: str, template_path: str = None, output_path: str = None, *, source_path: str = None,
) -> str:
    """导出指定页原文。多页工程需提供原图路径，未翻译的条目用原文占位。"""
    return _generate_project_text(detailed_json_path, template_path, output_path, source_path, original=True)


def generate_translated_text(
    detailed_json_path: str, template_path: str = None, output_path: str = None, *, source_path: str = None,
) -> str:
    """导出指定页译文。多页工程需提供原图路径，保留空译文。"""
    return _generate_project_text(detailed_json_path, template_path, output_path, source_path, original=False)


def generate_text_from_template(
    detailed_json_path: str, template_path: str, *, source_path: str = None, output_path: str = None,
) -> str:
    """兼容旧接口，同时生成原文与译文并返回译文路径。"""
    original_result = generate_original_text(detailed_json_path, template_path, source_path=source_path)
    if original_result.startswith("Error"):
        logger.warning("Failed to generate original text: %s", original_result)
    return generate_translated_text(detailed_json_path, template_path, output_path, source_path=source_path)


def get_template_path_from_config(custom_path: str = None) -> str:
    """
    获取模板文件路径，支持自定义路径
    
    Args:
        custom_path: 用户指定的自定义模板路径
        
    Returns:
        str: 最终使用的模板路径
    """
    return resolve_translation_template(custom_path)


def create_template_selection_dialog(parent=None):
    """
    创建模板选择对话框
    
    Args:
        parent: 父窗口
        
    Returns:
        str: 选择的模板文件路径，如果取消则返回None
    """
    try:
        import tkinter as tk
        from tkinter import filedialog
        
        # 如果没有父窗口，创建一个隐藏的root窗口
        if parent is None:
            root = tk.Tk()
            root.withdraw()
            parent = root
        
        # 打开文件选择对话框
        template_path = filedialog.askopenfilename(
            parent=parent,
            title="选择翻译模板文件",
            filetypes=[
                ("JSON模板文件", "*.json"),
                ("文本模板文件", "*.txt"),
                ("所有文件", "*.*")
            ],
            initialdir=os.path.dirname(get_default_template_path())
        )
        
        return template_path if template_path else None
        
    except ImportError:
        logger.warning("Cannot import tkinter; file selection dialog is unavailable")
        return None
    except Exception as e:
        logger.error(f"Failed to create template selection dialog: {e}")
        return None


def export_with_custom_template(
    json_path: str,
    template_path: str = None,
    output_path: str = None,
    *,
    source_path: str = None,
) -> str:
    """
    使用自定义模板导出翻译文件
    
    Args:
        json_path: JSON文件路径
        template_path: 模板文件路径
        output_path: 译文输出文件路径，如果为None则自动生成
        source_path: 多页工程中要导出的原图路径
        
    Returns:
        str: 导出结果或错误信息
    """
    if not os.path.exists(json_path):
        return f"错误：JSON文件不存在: {json_path}"
    
    # 获取模板路径
    final_template_path = get_template_path_from_config(template_path)
    if not os.path.exists(final_template_path):
        return f"错误：模板文件不存在: {final_template_path}"
    
    try:
        result_path = generate_text_from_template(
            json_path, final_template_path, source_path=source_path, output_path=output_path,
        )
        if result_path and os.path.exists(result_path):
            return f"成功导出到: {result_path}"
        else:
            return f"导出失败: {result_path}"
    except Exception as e:
        return f"导出过程中出错: {e}"


def import_with_custom_template(
    txt_path: str,
    json_path: str = None, 
    template_path: str = None
) -> str:
    """
    使用自定义模板从TXT文件导入翻译到JSON
    
    Args:
        txt_path: TXT文件路径
        json_path: JSON文件路径，如果为None则自动推断
        template_path: 模板文件路径
        
    Returns:
        str: 导入结果或错误信息
    """
    if not os.path.exists(txt_path):
        return f"错误：TXT文件不存在: {txt_path}"
    
    # 自动推断JSON路径
    if json_path is None:
        base_name = os.path.splitext(txt_path)[0]
        json_path = base_name + ".json"
    
    if not os.path.exists(json_path):
        return f"错误：JSON文件不存在: {json_path}"
    
    # 获取模板路径
    final_template_path = get_template_path_from_config(template_path)
    if not os.path.exists(final_template_path):
        return f"错误：模板文件不存在: {final_template_path}"
    
    try:
        result = safe_update_large_json_from_text(txt_path, json_path, final_template_path)
        return result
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
    template_path: str = None
) -> str:
    """
    根据加载的图片文件路径，智能匹配对应的JSON和TXT文件进行翻译更新
    支持新的目录结构和向后兼容

    Args:
        image_file_paths: 图片文件路径列表
        template_path: 模板文件路径，如果为None则使用默认模板

    Returns:
        str: 处理结果报告
    """
    if not image_file_paths:
        return "错误：未提供图片文件路径"

    # 使用默认模板如果未指定，并确保模板文件存在
    if template_path is None:
        template_path = ensure_default_template_exists()
        if template_path is None:
            return "错误：无法创建或找到默认模板文件"

    if not os.path.exists(template_path):
        return f"错误：模板文件不存在: {template_path}"

    results = []

    output_format = get_translation_output_format(template_path)
    for image_path in image_file_paths:
        if not os.path.exists(image_path):
            results.append(f"✗ {os.path.basename(image_path)}: 图片文件不存在")
            continue

        # 使用path_manager查找JSON和TXT文件（支持新目录结构）
        json_path = find_json_path(image_path)
        original_txt_path, translated_txt_path = find_txt_files(image_path, output_format=output_format)

        # 检查文件存在性
        if not json_path:
            results.append(f"- {os.path.basename(image_path)}: 未找到JSON文件")
            continue

        # 使用原文TXT（用户修改原文后导入）
        txt_path = original_txt_path if original_txt_path else translated_txt_path

        if not txt_path:
            results.append(f"- {os.path.basename(image_path)}: 未找到TXT文件")
            continue

        # 执行翻译更新
        try:
            result = safe_update_large_json_from_text(txt_path, json_path, template_path, source_path=image_path)
            mark = "✓" if result.startswith("成功") else "✗"
            results.append(f"{mark} {os.path.basename(image_path)}: {result}")
        except Exception as e:
            results.append(f"✗ {os.path.basename(image_path)}: 更新失败 - {e}")

    if not results:
        return "未找到任何可处理的文件"

    # 统计结果
    successful = len([r for r in results if r.startswith("✓")])
    total = len(results)

    summary = f"批量翻译更新完成 (成功: {successful}/{total}):\n" + "\n".join(results)
    return summary


def auto_detect_and_update_translations(
    directory_or_files,
    template_path: str = None
) -> str:
    """
    自动检测并更新翻译 - 支持目录或文件列表
    
    Args:
        directory_or_files: 目录路径(str) 或 图片文件路径列表(List[str])
        template_path: 模板文件路径
        
    Returns:
        str: 处理结果报告
    """
    if isinstance(directory_or_files, str):
        # 如果是目录路径，扫描目录中的图片文件
        if os.path.isdir(directory_or_files):
            import glob
            
            image_files = []
            
            for ext in IMAGE_FILE_GLOB_PATTERNS:
                pattern = os.path.join(directory_or_files, "**", ext)
                image_files.extend(glob.glob(pattern, recursive=True))
                # 也搜索大写扩展名
                pattern = os.path.join(directory_or_files, "**", ext.upper())
                image_files.extend(glob.glob(pattern, recursive=True))
            
            if not image_files:
                return f"在目录 {directory_or_files} 中未找到任何图片文件"
            
            return smart_update_translations_from_images(image_files, template_path)
        else:
            return f"错误：目录不存在: {directory_or_files}"
    
    elif isinstance(directory_or_files, list):
        # 如果是文件列表，直接处理
        return smart_update_translations_from_images(directory_or_files, template_path)
    
    else:
        return "错误：参数类型不正确，需要目录路径或图片文件路径列表"


def _load_large_json_optimized(json_file_path: str):
    """优化的大文件JSON加载"""
    try:
        import ijson

        # 使用ijson进行流式解析，并立即物化为字典
        with open(json_file_path, 'rb') as f:
            return dict(ijson.kvitems(f, ''))
    except ImportError:
        # 如果没有ijson，回退到标准方法但分块读取
        logger.warning("ijson is unavailable; using standard loading for large files")
        with open(json_file_path, 'r', encoding='utf-8-sig') as f:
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
    *,
    source_path: str | None = None,
) -> str:
    """
    安全地更新大型JSON文件，保护原始数据完整性
    """
    logger.debug(f"Starting safe update. TXT: '{os.path.basename(text_file_path)}', JSON: '{os.path.basename(json_file_path)}'")
    import stat
    import tempfile
    import time
    
    # 检查文件存在
    for file_path, name in [(text_file_path, "TXT"), (json_file_path, "JSON"), (template_path, "模板")]:
        if not os.path.exists(file_path):
            return f"错误：{name}文件不存在: {file_path}"
    
    # 获取文件大小信息
    json_size_mb = os.path.getsize(json_file_path) / (1024 * 1024)
    logger.info(f"Processing JSON file: {os.path.basename(json_file_path)} ({json_size_mb:.2f} MB)")
    
    try:
        # 1. 解析模板和TXT文件
        logger.debug("Reading template and text files.")
        with open(template_path, 'r', encoding='utf-8-sig') as f:
            template_string = f.read()
        with open(text_file_path, 'r', encoding='utf-8') as f:
            text_content = f.read()
    except Exception as e:
        return f"错误：读取输入文件失败: {e}"

    try:
        prefix, item_template, separator, suffix = parse_template(template_string)
    except ValueError as e:
        return f"错误：解析模板失败: {e}"

    # The renderer emits just the wrapper when there is no source text.
    # A zero-byte file additionally requires proof that it was exported intentionally.
    empty_export = (
        text_content == prefix + suffix if text_content
        else valid_output(text_file_path, text_output=True)
    )

    # 2. 解析翻译内容
    logger.debug("Parsing translations from text content.")
    translations = {}
    
    # 首先尝试直接解析为JSON（支持紧凑格式）
    try:
        parsed_json = json.loads(text_content)
        if isinstance(parsed_json, dict):
            translations = parsed_json
            logger.info(f"Parsed JSON directly; found {len(translations)} translations")
        else:
            raise ValueError("Not a dict")
    except (json.JSONDecodeError, ValueError):
        # 如果JSON解析失败，使用原来的模板解析逻辑
        # 移除前缀和后缀
        if prefix and text_content.startswith(prefix):
            text_content = text_content[len(prefix):]
        if suffix and text_content.endswith(suffix):
            text_content = text_content[:-len(suffix)]

        # 分割条目
        if separator:
            # 尝试使用separator分割
            items = text_content.split(separator)
            # 如果只分割出1个item，可能是紧凑格式（没有换行），尝试用逗号分割
            if len(items) == 1 and ',' in text_content:
                # 使用正则表达式分割：匹配 "key": "value", 的模式
                items = re.split(r'",\s*"', text_content)
        else:
            items = [text_content] if text_content.strip() else []
        logger.debug(f"Found {len(items)} items in text file.")

        # 解析每个条目
        parts = re.split(f'({re.escape("<original>")}|{re.escape("<translated>")})', item_template)
        parser_regex_str = ""
        group_order = []
        for part in parts:
            if part == "<original>":
                parser_regex_str += "(.+?)"  # 原文必须至少有一个字符
                group_order.append("original")
            elif part == "<translated>":
                parser_regex_str += "(.*)"  # 译文可以为空，匹配到结尾
                group_order.append("translated")
            else:
                parser_regex_str += re.escape(part)
        
        # 添加结尾匹配，确保匹配到字符串末尾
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
                    continue  # 跳过解析失败的条目

    if not translations and not empty_export:
        logger.warning(f"Could not parse any translations from '{os.path.basename(text_file_path)}'.")
        return "错误：未能从TXT文件中解析出任何翻译内容"

    logger.info(f"Parsed {len(translations)} translations")

    # 2.5. 创建标准化映射（用于模糊匹配）
    def normalize_text(text):
        """标准化文本：去除特殊字符、统一空白字符"""
        import unicodedata
        # 去除控制字符(C)、格式字符(Cf)、替换字符(�)等
        # 保留字母(L)、数字(N)、标点(P)、符号(S)、标记(M)
        text = ''.join(ch for ch in text if unicodedata.category(ch)[0] not in ['C', 'Z'] and ch != '\ufffd')
        # 统一空白字符
        text = ' '.join(text.split())
        return text

    # 创建标准化映射：normalized_text -> original_text
    normalized_to_original = {}
    for original_text in translations.keys():
        normalized = normalize_text(original_text)
        normalized_to_original[normalized] = original_text
        if len(normalized_to_original) <= 3:  # 只记录前3个
            logger.debug(f"Normalized mapping: '{original_text}' -> '{normalized}'")

    temp_path = None
    try:
        target = publication_target(json_file_path, source_path)
        require_complete_project(target)
        original = os.stat(target)
        start_time = time.time()
        
        # 对于大文件使用流式处理以减少内存占用
        if json_size_mb > 50:  # 大于50MB使用优化处理
            logger.debug(f"Loading large file with streaming parser: {os.path.basename(json_file_path)}")
            source_data = _load_large_json_optimized(target)
        else:
            logger.debug(f"Loading JSON file into memory: {os.path.basename(json_file_path)}")
            with open(target, 'r', encoding='utf-8-sig') as f:
                source_data = json.load(f)
        
        load_time = time.time() - start_time
        logger.info(f"JSON loaded in {load_time:.2f} seconds")

        # 5. 更新翻译内容
        logger.debug("Updating translations in memory.")
        updated_count = 0
        if not isinstance(source_data, dict) or not source_data:
            return "错误：JSON文件格式不正确，找不到页面数据"
        if source_path:
            image_key = project_page_key(source_data, source_path, sidecar=True, allow_unlabelled=True)
        elif len(source_data) == 1:
            image_key = next(iter(source_data))
        else:
            return "错误：工程中有多个页面，无法确定导入目标"
        page = source_data.get(image_key)
        regions = page.get("regions") if isinstance(page, dict) else None
        if not isinstance(regions, list):
            return "错误：JSON文件格式不正确，找不到regions数据"
        if empty_export:
            if any(
                not isinstance(region, dict)
                or not isinstance(region.get("text", ""), str)
                or region.get("text", "").replace("[BR]", "").strip()
                for region in regions
            ):
                return "错误：空文本导出与当前工程的文字区域不匹配"
            return "成功更新 0 条翻译"

        start_time = time.time()

        for region in regions:
            original_text = region.get('text', '')

            # 首先尝试精确匹配
            if original_text in translations:
                old_translation = region.get('translation', '')
                new_translation = _strip_legacy_horizontal_tags(translations[original_text])

                # 总是更新translation字段，即使原文和译文相同
                if old_translation != new_translation:
                    region['translation'] = new_translation
                    # 写纯文本译文必须同步失效富文本文档（渲染时 rich 优先，
                    # 不清会导致成图渲染旧译文；与 editor_controller 写入姿势一致）
                    region.pop('translation_rich', None)
                    updated_count += 1
                    logger.debug(f"Updating translation: '{original_text[:30]}...' -> '{new_translation[:30]}...'")
            else:
                # 如果精确匹配失败，尝试模糊匹配
                normalized = normalize_text(original_text)
                logger.debug(f"Exact match failed; trying fuzzy match: '{original_text}' -> '{normalized}'")
                if normalized in normalized_to_original:
                    matched_original = normalized_to_original[normalized]
                    old_translation = region.get('translation', '')
                    new_translation = _strip_legacy_horizontal_tags(translations[matched_original])

                    logger.debug(f"Fuzzy match succeeded: '{original_text}' -> '{matched_original}', old='{old_translation}', new='{new_translation}'")

                    # 总是更新translation字段，即使原文和译文相同
                    if old_translation != new_translation:
                        region['translation'] = new_translation
                        # 同上：写 translation 时同步 pop translation_rich
                        region.pop('translation_rich', None)
                        updated_count += 1
                else:
                    logger.debug(f"Fuzzy match also failed: '{normalized}' not in normalized_to_original")

        update_time = time.time() - start_time
        logger.info(f"Update completed in {update_time:.2f} seconds; updated {updated_count} entries")

        # 导入翻译并渲染：无论导入内容是否与现有 translation 完全相同，
        # 只要这次走了导入流程，后续渲染都应重新执行文字缩放。
        source_data[image_key]['skip_font_scaling'] = False

        # 6. 写回文件（使用临时文件确保原子性）
        logger.debug("Writing updated data to temporary file.")
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', delete=False, dir=os.path.dirname(target), suffix='.tmp',
        ) as temp_file:
            temp_path = temp_file.name
            
            # 使用优化的JSON编码器
            class OptimizedJSONEncoder(json.JSONEncoder):
                def default(self, obj):
                    if hasattr(obj, 'tolist'):  # numpy数组
                        return obj.tolist()
                    if hasattr(obj, '__int__'):  # numpy整数
                        return int(obj)
                    if hasattr(obj, '__float__'):  # numpy浮点数
                        return float(obj)
                    return super().default(obj)
            
            start_time = time.time()
            json.dump(source_data, temp_file, ensure_ascii=False, indent=4, cls=OptimizedJSONEncoder)
            temp_file.flush()
            os.fsync(temp_file.fileno())

        del source_data
        with open(temp_path, encoding="utf-8") as verify:
            json.load(verify)
        with publication_lock(target):
            require_complete_project(target)
            if (
                publication_target(json_file_path, source_path) != target
                or file_version(os.stat(target)) != file_version(original)
            ):
                raise OSError("Project changed during text import")
            if os.name != "nt":
                os.chmod(temp_path, stat.S_IMODE(original.st_mode) & 0o777)
            os.replace(temp_path, target)
            temp_path = None
        write_time = time.time() - start_time
        return f"成功更新 {updated_count} 条翻译 (总时间: {load_time + update_time + write_time:.2f}秒)"
    except Exception as e:
        logger.error("Error updating translations: %s", e)
        return f"错误：更新过程中出现异常: {e}"
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError as exc:
                logger.warning("Could not remove staged translation file: %s", exc)


def batch_update_directory_translations(
    directory_path: str,
    template_path: str = None,
    pattern: str = "*_translations.json"
) -> str:
    """
    批量更新目录中所有JSON文件的翻译
    
    Args:
        directory_path: 目录路径
        template_path: 模板文件路径
        pattern: JSON文件匹配模式
        
    Returns:
        str: 批量处理结果报告
    """
    logger.debug(f"Starting batch update in directory: '{directory_path}' with pattern '{pattern}'")
    import glob

    if not os.path.isdir(directory_path):
        return f"错误：目录不存在: {directory_path}"

    # 使用默认模板如果未指定，并确保模板文件存在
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
    output_format = get_translation_output_format(template_path)
    for json_path in json_files:
        logger.debug(f"Processing file: {json_path}")

        image_path = project_source_path(json_path)
        if not image_path:
            results.append(f"✗ {os.path.basename(json_path)}: 无法唯一确定工程对应的原图")
            continue
        txt_path = get_original_txt_path(image_path, create_dir=False, output_format=output_format)
        if not os.path.lexists(txt_path) and os.path.dirname(os.path.abspath(json_path)) == os.path.dirname(image_path):
            # Older projects may still have their edits beside the JSON.
            txt_path = os.path.splitext(json_path)[0] + ".txt"

        if not os.path.exists(txt_path):
            logger.warning(f"Could not find matching TXT file for '{os.path.basename(json_path)}', skipping.")
            results.append(f"- {os.path.basename(json_path)}: 未找到对应的TXT文件 ({os.path.basename(txt_path)})")
            continue

        try:
            result = safe_update_large_json_from_text(txt_path, json_path, template_path, source_path=image_path)
            mark = "✓" if result.startswith("成功") else "✗"
            results.append(f"{mark} {os.path.basename(json_path)}: {result}")
        except Exception as e:
            logger.error(f"An exception occurred while processing '{os.path.basename(json_path)}': {e}", exc_info=True)
            results.append(f"✗ {os.path.basename(json_path)}: 更新失败 - {e}")

    successful = len([r for r in results if r.startswith("✓")])
    total = len(json_files)
    summary = f"批量更新完成 (处理: {successful}/{total}):\n" + "\n".join(results)
    logger.debug("Batch update completed (processed: %s/%s); files: %s", successful, total, json_files)
    return summary
