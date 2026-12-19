import io
import json
import logging
import os
import re
import zipfile
from typing import Optional, Tuple

from manga_translator.runtime_paths import get_application_dir, get_config_path

logger = logging.getLogger(__name__)

_DEFAULT_TEMPLATE_PATH = get_config_path('translation_template.json')
DEFAULT_TRANSLATION_OUTPUT_FORMAT = 'json'
_SAFE_OUTPUT_FORMAT_RE = re.compile(
    r'^[a-z0-9](?:[a-z0-9._-]{0,30}[a-z0-9])?$',
    re.IGNORECASE,
)

_DEFAULT_TEMPLATE_JSON = '''"output_format": "json",
{
    "<original>": "<translated>",
    "<original>": "<translated>",
    "<original>": "<translated>"
}
'''

_OUTPUT_FORMAT_LINE_RE = re.compile(
    r'''(?im)^[ \t]*["']?output_format["']?[ \t]*:[ \t]*'''
    r'''["']?(?P<format>[a-z0-9_.-]+)["']?[ \t]*,?[ \t]*(?:\r?\n|$)'''
)


def normalize_translation_output_format(value: object) -> str:
    """规范化模板输出扩展名，允许任意安全的文件格式名称。"""
    output_format = str(value or '').strip().lower().lstrip('.')
    if _SAFE_OUTPUT_FORMAT_RE.fullmatch(output_format):
        return output_format
    if output_format:
        logger.warning(
            "Invalid translation template output_format '%s'; falling back to '%s'",
            output_format,
            DEFAULT_TRANSLATION_OUTPUT_FORMAT,
        )
    return DEFAULT_TRANSLATION_OUTPUT_FORMAT


def parse_translation_template_config(template_string: str) -> Tuple[str, str]:
    """读取模板级配置，并返回不含配置行的实际文本模板。"""
    match = _OUTPUT_FORMAT_LINE_RE.search(template_string or '')
    if not match:
        return DEFAULT_TRANSLATION_OUTPUT_FORMAT, template_string

    output_format = normalize_translation_output_format(match.group('format'))
    template_content = template_string[:match.start()] + template_string[match.end():]
    return output_format, template_content


def resolve_translation_template(custom_path: Optional[str] = None) -> str:
    """Match the editor's explicit, environment and default template precedence."""
    for candidate in (custom_path, os.getenv("MANGA_TEMPLATE_PATH")):
        if candidate:
            path = candidate if os.path.isabs(candidate) else os.path.join(get_application_dir(), candidate)
            if os.path.isfile(path):
                return path
    return _DEFAULT_TEMPLATE_PATH


def get_translation_output_format(template_path: Optional[str] = None) -> str:
    """读取模板配置的导出扩展名；文件缺失或无参数时默认 JSON。"""
    final_path = template_path or resolve_translation_template()
    try:
        with open(final_path, 'r', encoding='utf-8-sig') as f:
            template_string = f.read()
        output_format, _ = parse_translation_template_config(template_string)
        return output_format
    except FileNotFoundError:
        return DEFAULT_TRANSLATION_OUTPUT_FORMAT
    except Exception as e:
        logger.warning(f"Failed to read translation template output format, using the default JSON format: {e}")
        return DEFAULT_TRANSLATION_OUTPUT_FORMAT


def _write_default_template(file_path: Optional[str] = None) -> str:
    """写入当前内置默认翻译模板。"""
    final_path = file_path or _DEFAULT_TEMPLATE_PATH
    os.makedirs(os.path.dirname(final_path), exist_ok=True)
    with open(final_path, 'w', encoding='utf-8') as f:
        f.write(_DEFAULT_TEMPLATE_JSON)
    return final_path


def ensure_translation_template_exists() -> str:
    """确保翻译模板存在；历史默认模板升级由启动初始化统一处理。"""
    if os.path.exists(_DEFAULT_TEMPLATE_PATH):
        return _DEFAULT_TEMPLATE_PATH

    try:
        _write_default_template(_DEFAULT_TEMPLATE_PATH)
        logger.info(f"Created translation template file: {_DEFAULT_TEMPLATE_PATH}")
    except Exception as e:
        logger.error(f"Failed to create translation template file: {e}")
        
    return _DEFAULT_TEMPLATE_PATH


def parse_template(template_string: str) -> tuple[str, str, str, str]:
    """Split a template into wrapper, repeated item, separator and suffix."""
    _, body = parse_translation_template_config(template_string)
    return _parse_template_body(body)


def _parse_template_body(body: str) -> tuple[str, str, str, str]:
    # Keep the surrounding quotes, indentation and line endings exactly as written.
    items = list(re.finditer(r"<original>(?:[^\r\n]*?<translated>)?", body))
    if not items:
        raise ValueError("Template must contain at least one '<original>' placeholder.")
    first = items[0]
    separator = body[first.end():items[1].start()] if len(items) > 1 else ""
    return body[:first.start()], first.group(), separator, body[items[-1].end():]


def _load_template_definition(template_path: str | None = None):
    """统一加载输出格式与占位符模板；所有扩展名共用同一套解析逻辑。"""
    path = template_path or resolve_translation_template()
    if not path or not os.path.isfile(path):
        return DEFAULT_TRANSLATION_OUTPUT_FORMAT, None
    with open(path, encoding="utf-8-sig") as stream:
        output_format, body = parse_translation_template_config(stream.read())
    return output_format, _parse_template_body(body)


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


def render_page_text(regions: list, template_path: str | None, *, original: bool) -> tuple[str, str]:
    """Render the same template and extension for desktop files and Web archives."""
    output_format, template_parts = _load_template_definition(template_path)
    items = []
    for region in regions:
        text = region.get("text", "").replace("[BR]", "")
        translation = (region.get("translation") or "").replace("[BR]", "")
        if text.strip():
            items.append({
                "original": text,
                "translated": text if original and not translation else translation,
            })
    field = "original" if original else "translated"
    return output_format, _render_template_items(items, template_parts, fallback_field=field)


def build_text_export_archive(page: dict, template_path: str, *, original: bool) -> io.BytesIO:
    """Keep transient Web downloads out of the desktop file publication protocol."""
    output_format, content = render_page_text(page["regions"], template_path, original=original)
    kind = "original" if original else "translated"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("translation.json", json.dumps({"temp_image": page}, ensure_ascii=False, indent=4))
        archive.writestr(f"{kind}.{output_format}", content)
    buffer.seek(0)
    return buffer
