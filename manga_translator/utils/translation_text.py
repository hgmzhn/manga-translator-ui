import re
import unicodedata
from typing import Any

_TRAILING_REMOVABLE_PUNCT_CHARS = ".。．｡︒﹒,，︐﹐‚„"
_TRAILING_CLOSERS = "\"'”’)]}）］】〉》」』"

# 尾部换行标记：[BR]、<BR>、<br/>、【BR】、{BR}
_TRAILING_BREAK_MARKER = re.compile(
    r"(?:\s*(?:\[BR\]|【BR】|\{BR\}|<br\s*/?>))+\s*$",
    re.IGNORECASE,
)


def _is_ignorable_tail_char(char: str) -> bool:
    """行尾可忽略字符：空白 + 零宽/格式字符（LLM 输出里很常见）。

    这类字符本身不可见，却会挡在句号后面，导致"末尾去句号"失效。
    """
    return char.isspace() or unicodedata.category(char) == "Cf"


def _split_text_tail(text: str) -> tuple[str, str]:
    """把正文与"尾部修饰"分开，尾部修饰包含闭合符号、空白和换行标记。

    闭合符号、空白/零宽字符与换行标记会交替出现（``你好。\u200b”``、
    ``你好。[BR]``），因此这里做一次连续扫描，而不是分几趟各扫一种，
    否则扫描会停在交替的字符上导致句号去不掉。
    """
    value = str(text or "")
    end = len(value)

    while end > 0:
        # 先整段匹配换行标记：``[BR]`` 的 ``]`` 也在闭合符号集合里，
        # 若先按单字符剥离就会把标记拆散，永远匹配不到。
        match = _TRAILING_BREAK_MARKER.search(value[:end])
        if match is not None and match.end() == end and match.start() < end:
            end = match.start()
            continue
        char = value[end - 1]
        if _is_ignorable_tail_char(char) or char in _TRAILING_CLOSERS:
            end -= 1
            continue
        break

    return value[:end], value[end:]


def has_terminal_punctuation(text: str) -> bool:
    body, _suffix = _split_text_tail(text)
    if not body:
        return False

    last_char = body[-1]
    if last_char in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return True

    return unicodedata.category(last_char).startswith("P")


def _ends_with_ascii_ellipsis(body: str) -> bool:
    """正文是否以三个及以上 ASCII 点结尾（英文省略号）。"""
    count = 0
    for char in reversed(body):
        if char != ".":
            break
        count += 1
    return count >= 3


def strip_trailing_period(text: str) -> str:
    """无条件去掉末尾的一个句读（句号或逗号），保留闭合引号与尾随空白。

    只删一个字符：省略号、问号、感叹号不在 ``_TRAILING_REMOVABLE_PUNCT_CHARS``
    里，因此不会被误删；``……`` 之类多字符标点也不会被截断。
    """
    value = str(text or "")
    if not value:
        return value
    body, suffix = _split_text_tail(value)
    if not body or body[-1] not in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return value
    if _ends_with_ascii_ellipsis(body):
        # "Hello..." 是省略号，不该被削成 "Hello.."
        return value
    return body[:-1] + suffix


def _iter_leaf_text_runs(blocks) -> list[dict]:
    """按阅读顺序收集富文本块里承载正文的 text run（ruby 只取 base）。"""
    runs: list[dict] = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        for inline in block.get("inlines") or []:
            if not isinstance(inline, dict):
                continue
            inline_type = inline.get("type", "text")
            if inline_type == "text":
                runs.append(inline)
            elif inline_type == "ruby":
                runs.extend(
                    run for run in inline.get("base") or [] if isinstance(run, dict)
                )
            elif inline_type == "tcy":
                runs.extend(
                    run for run in inline.get("content") or [] if isinstance(run, dict)
                )
    return runs


def _strip_last_removable_punct_from_blocks(blocks) -> bool:
    flat: list[tuple[dict, int, str]] = []
    for run in _iter_leaf_text_runs(blocks):
        text = run.get("text")
        if not isinstance(text, str):
            continue
        flat.extend((run, index, char) for index, char in enumerate(text))
    if not flat:
        return False

    end = len(flat)
    while end > 0 and (
        _is_ignorable_tail_char(flat[end - 1][2])
        or flat[end - 1][2] in _TRAILING_CLOSERS
    ):
        # 闭合符号与零宽/空白可能交替出现，必须一起跳，不能分两趟
        end -= 1

    if end <= 0 or flat[end - 1][2] not in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return False

    # 跨 run 统计连续 ASCII 点，避免把 "Hello..." 削成 "Hello.."
    dot_count = 0
    cursor = end - 1
    while cursor >= 0 and flat[cursor][2] == ".":
        dot_count += 1
        cursor -= 1
    if dot_count >= 3:
        return False

    position = end
    run, index, _char = flat[position - 1]
    text = run["text"]
    run["text"] = text[:index] + text[index + 1:]
    return True


def strip_trailing_period_from_value(value: Any) -> Any:
    """纯文本或 richtext.v1 文档统一去掉末尾一个句读。

    返回新值，不修改入参；无法处理的值（None、非 richtext 字典）原样返回。
    """
    if isinstance(value, str):
        return strip_trailing_period(value)

    try:
        from ..rendering.rich_text import ensure_rich_text_document, is_rich_text_document
    except ImportError:  # pragma: no cover - 仅在包结构异常时触发
        return value

    if not is_rich_text_document(value):
        return value

    document = ensure_rich_text_document(value).to_dict()
    if _strip_last_removable_punct_from_blocks(document.get("blocks")):
        return document
    return value


def remove_trailing_period_if_needed(source_text: str, translation_text: str, enabled: bool) -> str:
    translation = str(translation_text or "")
    if not enabled or not translation or has_terminal_punctuation(source_text):
        return translation

    body, suffix = _split_text_tail(translation)
    if not body or body[-1] not in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return translation

    if len(body) >= 2 and body[-2] in _TRAILING_REMOVABLE_PUNCT_CHARS:
        return translation

    return body[:-1] + suffix
