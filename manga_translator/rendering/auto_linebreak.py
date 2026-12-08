# auto_linebreak v2.1.0
# 完全自包含的换行引擎：CJK 标点禁则、英文连字符均内嵌在布局决策阶段
import math
import os
import re
import tempfile
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

import numpy as np
from shapely.geometry import Polygon

from . import text_render
from .text_render import (
    CJK_Compatibility_Forms_translate,
    get_char_offset_x,
    get_char_offset_y,
    get_vertical_char_bitmap_width,
    get_string_width,
    select_hyphenator,
)
from .chinese_linebreak import NO_END_CHARS as _CJK_NO_END_CHARS
from .chinese_linebreak import NO_START_CHARS as _CJK_NO_START_CHARS
from .chinese_linebreak import append_chinese_linebreak_debug_record, layout_chinese_cjk
from ..utils.log import get_logger
from ..utils.textblock import resolve_effective_region_line_count
from ..config import Config

logger = get_logger('render')

_PYTHAINLP_DATA_DIR = os.path.join(tempfile.gettempdir(), "manga-translator-ui", "pythainlp-data")
os.environ.setdefault("PYTHAINLP_DATA", _PYTHAINLP_DATA_DIR)
try:
    os.makedirs(_PYTHAINLP_DATA_DIR, exist_ok=True)
except OSError:
    pass

try:
    from pythainlp.tokenize import word_tokenize as thai_word_tokenize
    HAS_PYTHAINLP = True
except Exception:
    thai_word_tokenize = None
    HAS_PYTHAINLP = False


@dataclass
class NoBrLayoutResult:
    text_with_br: str
    font_size: int
    n_segments: int
    required_width: float
    required_height: float


def _normalize_no_br_text(text: str, horizontal: bool = False) -> str:
    return re.sub(r"\s*(\[BR\]|<br>|【BR】)\s*", "", text or "", flags=re.IGNORECASE)


def _compact_debug_text(text: str, limit: int = 120) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _calculate_uniformity(values: List[float]) -> float:
    if not values or len(values) <= 1:
        return 0.0
    mean_v = sum(values) / len(values)
    if mean_v <= 0:
        return float("inf")
    variance = sum((v - mean_v) ** 2 for v in values) / len(values)
    return math.sqrt(variance) / mean_v


_LINE_QUALITY_PREFERRED_BREAK_CHARS = set("，、。．｡､,.!?！？；;：:﹐﹑﹒﹔﹕﹖﹗︐︑︒︓︔︕︖…‥⋯︰⋮︙︴—－–−︱︲～〜〰~≀|")
_LINE_QUALITY_STRONG_STANDALONE_MARKS = set("!?！？︕︖⁈⁉‼…‥⋯︰⋮︙♪♫♬♡♥❤★☆")
_LINE_QUALITY_CLOSING_CHARS = set(
    "”’〞〟＂＇»›"
    "》，」』】）﹂﹄︶︸︺︼︾﹀﹚﹜﹞﹈)]｝｣》〉"
    "⁆⟧⟩⟫⦄⦆⦈⦊⦌⦎⦐⦒⧽"
)


def _visible_line_quality_text(line: str) -> str:
    return str(line or "").strip()


def _line_quality_content_char_count(line: str) -> int:
    visible = _visible_line_quality_text(line)
    count = 0
    for char in visible:
        if char.isspace():
            continue
        if unicodedata.category(char)[:1] in {"L", "N"}:
            count += 1
    return count


def _is_weak_single_char_quality_line(line: str, line_index: int = 0) -> bool:
    visible = _visible_line_quality_text(line)
    if not visible:
        return False
    content_count = _line_quality_content_char_count(visible)
    if content_count == 0:
        return True
    if content_count == 1:
        has_strong_mark = any(char in _LINE_QUALITY_STRONG_STANDALONE_MARKS for char in visible)
        return line_index > 0 if has_strong_mark else True
    return False


def _line_ends_at_preferred_break(line: str) -> bool:
    visible = _visible_line_quality_text(line)
    if not visible:
        return False
    index = len(visible) - 1
    while index >= 0 and visible[index] in _LINE_QUALITY_CLOSING_CHARS:
        index -= 1
    return index >= 0 and visible[index] in _LINE_QUALITY_PREFERRED_BREAK_CHARS


def _target_line_count_penalty(line_count: int, target_segments: int) -> int:
    target = max(1, int(target_segments))
    if target <= 2:
        return abs(line_count - target)
    if line_count in (target - 1, target):
        return 0
    return min(abs(line_count - target), abs(line_count - (target - 1)))


def _minimum_quality_line_count(target_segments: int) -> int:
    target = max(1, int(target_segments))
    if target <= 2:
        return target
    return target - 1


_LINE_GEOMETRY_OVERFLOW_TOLERANCE = 0.05


def _line_break_geometry_overflow_score(
    lines: List[str],
    metrics: List[int],
    horizontal: bool,
    font_size: int,
    line_spacing_multiplier: float,
    box_width: Optional[float],
    box_height: Optional[float],
) -> Tuple[float, float]:
    if (
        not lines
        or not metrics
        or not isinstance(box_width, (int, float))
        or not isinstance(box_height, (int, float))
        or not math.isfinite(box_width)
        or not math.isfinite(box_height)
        or box_width <= 0
        or box_height <= 0
    ):
        return 0.0, 0.0

    line_count = len(lines)
    safe_font_size = max(1, int(font_size))
    if horizontal:
        required_width = float(max(metrics))
        spacing = text_render.calc_horizontal_line_spacing_px(
            safe_font_size,
            line_spacing_multiplier,
        )
        required_height = float(
            safe_font_size * line_count + spacing * max(0, line_count - 1)
        )
    else:
        required_height = float(max(metrics))
        spacing = text_render.calc_vertical_line_spacing_px(
            safe_font_size,
            line_spacing_multiplier,
        )
        required_width = float(
            safe_font_size * line_count + spacing * max(0, line_count - 1)
        )

    width_overflow = max(
        0.0,
        required_width / float(box_width) - 1.0 - _LINE_GEOMETRY_OVERFLOW_TOLERANCE,
    )
    height_overflow = max(
        0.0,
        required_height / float(box_height) - 1.0 - _LINE_GEOMETRY_OVERFLOW_TOLERANCE,
    )
    return max(width_overflow, height_overflow), width_overflow + height_overflow


def _line_break_quality_score(
    lines: List[str],
    metrics: List[int],
    target_segments: int,
    geometry_overflow: Tuple[float, float] = (0.0, 0.0),
) -> Tuple[int, float, float, int, int, int, int, float]:
    line_count = len(lines)
    target = max(1, int(target_segments))
    target_penalty = _target_line_count_penalty(line_count, target)
    too_many_penalty = max(0, line_count - target)
    too_few_penalty = max(0, _minimum_quality_line_count(target) - line_count)
    weak_single_count = sum(1 for idx, line in enumerate(lines) if _is_weak_single_char_quality_line(line, idx))
    preferred_breaks = sum(1 for line in lines[:-1] if _line_ends_at_preferred_break(line))
    uniformity = _calculate_uniformity(metrics if metrics else [len(line) for line in lines])
    max_geometry_overflow, total_geometry_overflow = geometry_overflow
    return (
        target_penalty,
        max_geometry_overflow,
        total_geometry_overflow,
        too_few_penalty + too_many_penalty,
        weak_single_count,
        -preferred_breaks,
        too_many_penalty,
        uniformity,
    )


def _hyphenate_enabled(config: Any) -> bool:
    return not (config and hasattr(config, "render") and getattr(config.render, "no_hyphenation", False))


def _semantic_linebreak_enabled(config: Any) -> bool:
    return bool(config and hasattr(config, "render") and getattr(config.render, "semantic_linebreak", False))


_LINEBREAK_EDGE_PUNCT_RE = re.compile(r"([，。．｡,.︐︒﹐﹒‚„]+)?\s*(\[BR\]|<br>|【BR】)\s*([，。．｡,.︐︒﹐﹒‚„]+)?", re.IGNORECASE)


def strip_linebreak_edge_punctuation(text: str) -> str:
    if not text:
        return text
    return _LINEBREAK_EDGE_PUNCT_RE.sub(lambda match: match.group(2), text)


# Leave ASCII and dashes alone to preserve mixed Latin text and intentional line starts.
_KINSOKU_EXEMPT_CHARS = set("—－–−︱︲～〜〰~≀|")
KINSOKU_NO_START_CHARS = frozenset(
    c for c in _CJK_NO_START_CHARS if not c.isascii() and c not in _KINSOKU_EXEMPT_CHARS
)
KINSOKU_NO_END_CHARS = frozenset(c for c in _CJK_NO_END_CHARS if not c.isascii())
_BR_SPLIT_RE = re.compile(r"(\s*(?:\[BR\]|<br>|【BR】)\s*)", re.IGNORECASE)


def apply_linebreak_kinsoku(text: str) -> str:
    """Adjust punctuation at explicit breaks without deleting text or intentional blank columns."""
    if not text:
        return text
    parts = _BR_SPLIT_RE.split(text)
    if len(parts) < 3:
        return text
    segments = parts[0::2]
    blank_columns = {i for i, segment in enumerate(segments) if not segment}
    markers = parts[1::2]

    for i in range(1, len(segments)):
        seg = segments[i]
        n = 0
        while n < len(seg) and seg[n] in KINSOKU_NO_START_CHARS:
            n += 1
        if not n:
            continue
        target = i - 1
        while target > 0 and not segments[target] and target not in blank_columns:
            target -= 1
        if not segments[target]:
            continue
        segments[target] += seg[:n]
        segments[i] = seg[n:]

    for i in range(len(segments) - 2, -1, -1):
        seg = segments[i]
        n = len(seg)
        while n > 0 and seg[n - 1] in KINSOKU_NO_END_CHARS:
            n -= 1
        target = i + 1
        while target < len(segments) - 1 and not segments[target] and target not in blank_columns:
            target += 1
        if n == len(seg) or not segments[target]:
            continue
        segments[target] = seg[n:] + segments[target]
        segments[i] = seg[:n]

    out = []
    for i, seg in enumerate(segments):
        if not seg and i not in blank_columns:
            continue
        if out:
            out.append(markers[i - 1])
        out.append(seg)
    return "".join(out)


def _resolve_current_region_render_horizontal(region: Any) -> bool:
    forced_direction = getattr(region, "_direction", None)
    if forced_direction != "auto":
        if forced_direction in ("horizontal", "h"):
            return True
        if forced_direction in ("vertical", "v"):
            return False
    return bool(getattr(region, "horizontal", False))


def _resolve_current_region_source_direction(region: Any) -> str:
    """Infer the source bubble direction from OCR geometry, not the target language."""
    lines = getattr(region, "lines", None)
    if lines is not None and len(lines) > 0:
        max_area = -1.0
        largest_box_aspect_ratio = 1.0

        for line in lines:
            line_points = np.asarray(line, dtype=np.float64)
            if line_points.ndim != 2 or line_points.shape[1] != 2:
                continue

            try:
                area = float(Polygon(line_points).area)
            except Exception:
                area = 0.0

            if area < max_area:
                continue

            max_area = area
            x_coords = line_points[:, 0]
            y_coords = line_points[:, 1]
            width = float(np.max(x_coords) - np.min(x_coords))
            height = float(np.max(y_coords) - np.min(y_coords))
            largest_box_aspect_ratio = width / height if height > 0 else 1.0

        return "v" if largest_box_aspect_ratio < 1.0 else "h"

    return "v" if float(getattr(region, "aspect_ratio", 1.0)) < 1.0 else "h"


def _current_region_direction_mismatch(region: Any) -> bool:
    source_direction = _resolve_current_region_source_direction(region)
    return source_direction.startswith("h") != _resolve_current_region_render_horizontal(region)


def should_force_no_wrap_single_region(region: Any) -> bool:
    if region is None or not hasattr(region, "lines") or len(region.lines) != 1:
        return False
    if resolve_effective_region_line_count(region) > 1:
        return False
    return not _current_region_direction_mismatch(region)


def _should_relax_block_box_no_wrap(
    region: Any,
    clean_text: str,
    font_size: int,
    horizontal: bool,
    bw: float,
    bh: float,
    config: Any = None,
    letter_spacing_multiplier: float = 1.0,
) -> bool:
    """整块检测框（is_block_box）的无 [BR] 译文兜底：
    当强行排单行会导致长边/短边比例严重失衡（短边足以容纳 >=2 行/列）时放行自动换行，
    避免漏断句的长译文被硬压成极细单列。
    """
    if region is None or not bool(getattr(region, "is_block_box", False)):
        return False
    if not clean_text or len(clean_text.strip()) < 4:
        return False
    if bw <= 0 or bh <= 0:
        return False
    _, req_w, req_h = _measure_unwrapped_required_size(
        clean_text,
        max(8, int(font_size)),
        horizontal,
        config=config,
        letter_spacing_multiplier=letter_spacing_multiplier,
    )
    if req_w <= 0 or req_h <= 0:
        return False
    if horizontal:
        req_along, req_cross = float(req_w), float(req_h)
        along_box, cross_box = float(bw), float(bh)
    else:
        req_along, req_cross = float(req_h), float(req_w)
        along_box, cross_box = float(bh), float(bw)
    if req_cross <= 0 or along_box <= 0:
        return False
    single_line_waste_ratio = (req_along / req_cross) * (cross_box / along_box)
    return single_line_waste_ratio >= 2.2

# ---------------------------------------------------------------------------
# 竖排换行引擎（完全内嵌，不依赖 text_render.calc_vertical）
# ---------------------------------------------------------------------------

_BR_RE = re.compile(r'\s*(\[BR\]|<br>|【BR】)\s*', re.IGNORECASE)


def _vert_char_advance(font_size: int, cdpt: str, letter_spacing: float = 1.0) -> int:
    """单个字符的竖排进量（像素），与 text_render.get_char_offset_y 逻辑一致。"""
    return get_char_offset_y(font_size, cdpt, letter_spacing=letter_spacing)


def _vert_char_bitmap_width(font_size: int, cdpt: str) -> int:
    """单个字符的竖排字形实际宽度。"""
    cdpt_trans, _ = CJK_Compatibility_Forms_translate(cdpt, 1)
    try:
        return get_vertical_char_bitmap_width(font_size, cdpt_trans)
    except Exception:
        return font_size


def _vert_char_metrics(font_size: int, cdpt: str, letter_spacing: float = 1.0) -> Tuple[int, int]:
    """一次取竖排进量和字形宽度，避免 layout 尺寸计算重复查同一字形。"""
    try:
        base = text_render._vertical_base(font_size, '　' if cdpt == '＿' else cdpt, letter_spacing)
        width = int(base.frame_width or font_size)
        return int(base.advance_y or font_size), width
    except Exception:
        return (
            _vert_char_advance(font_size, cdpt, letter_spacing=letter_spacing),
            _vert_char_bitmap_width(font_size, cdpt),
        )


def _layout_vertical(font_size: int, text: str, max_height: int, config: Any = None, letter_spacing: float = 1.0) -> Tuple[List[str], List[int]]:
    """
    竖排换行引擎，完全自包含。

    特性：
    1. 普通 CJK 字符用 vertAdvance 逐字累积
    2. CJK_H2V 字形替换（通过 CJK_Compatibility_Forms_translate）
    3. [BR]/<br> 等统一预处理为 \n

    返回 (line_text_list, line_height_list)
    """
    text = text or ''
    text = _BR_RE.sub('\n', text)

    line_text_list: List[str] = []
    line_height_list: List[int] = []

    for paragraph in text.split('\n'):
        if not paragraph:
            line_text_list.append('')
            line_height_list.append(0)
            continue

        current_line_text = ""
        current_line_height = 0
        current_advances: List[int] = []

        for cdpt in paragraph:
            if not cdpt:
                continue
            adv = _vert_char_advance(font_size, cdpt, letter_spacing=letter_spacing)
            if current_line_height + adv > max_height and current_line_text:
                if cdpt in KINSOKU_NO_START_CHARS:
                    # 行首禁则：收尾标点悬挂在本列末尾，允许轻微超出
                    current_line_text += cdpt
                    current_line_height += adv
                    current_advances.append(adv)
                    continue
                carry = 0
                while carry < len(current_line_text) and current_line_text[-1 - carry] in KINSOKU_NO_END_CHARS:
                    carry += 1
                if carry == len(current_line_text):
                    current_line_text += cdpt
                    current_advances.append(adv)
                    current_line_height += adv
                    continue
                if carry:
                    # 行尾禁则：开口标点随下一字移到下一列
                    line_height = current_line_height - sum(current_advances[-carry:])
                    line_text_list.append(current_line_text[:-carry])
                    line_height_list.append(line_height)
                    current_line_text = current_line_text[-carry:]
                    current_advances = current_advances[-carry:]
                    current_line_height = sum(current_advances)
                else:
                    line_text_list.append(current_line_text)
                    line_height_list.append(current_line_height)
                    current_line_text = ""
                    current_advances = []
                    current_line_height = 0
            current_line_text += cdpt
            current_line_height += adv
            current_advances.append(adv)

        if current_line_text:
            line_text_list.append(current_line_text)
            line_height_list.append(current_line_height)

    if not line_text_list:
        line_text_list.append("")
        line_height_list.append(0)

    return line_text_list, line_height_list


def _layout_vertical_metrics(font_size: int, text: str, max_height: int, config: Any = None, letter_spacing: float = 1.0) -> Tuple[List[str], List[int], List[int]]:
    """竖排换行 + 每列宽度，一次扫描完成尺寸测量。"""
    text = text or ''
    text = _BR_RE.sub('\n', text)

    line_text_list: List[str] = []
    line_height_list: List[int] = []
    line_width_list: List[int] = []

    def append_line(line_text: str, line_height: int, line_width: int) -> None:
        line_text_list.append(line_text)
        line_height_list.append(line_height)
        line_width_list.append(max(font_size, int(line_width)))

    for paragraph in text.split('\n'):
        if not paragraph:
            append_line('', 0, font_size)
            continue

        current_line_text = ""
        current_line_height = 0
        current_metrics: List[Tuple[int, int]] = []

        def flush(keep: int) -> None:
            nonlocal current_line_text, current_line_height, current_metrics
            split = len(current_metrics) - keep
            head = current_metrics[:split]
            append_line(
                current_line_text[:split],
                sum(a for a, _ in head),
                max([font_size] + [w for _, w in head]),
            )
            current_line_text = current_line_text[split:]
            current_metrics = current_metrics[split:]
            current_line_height = sum(a for a, _ in current_metrics)

        for cdpt in paragraph:
            if not cdpt:
                continue
            adv, width = _vert_char_metrics(font_size, cdpt, letter_spacing=letter_spacing)
            if current_line_height + adv > max_height and current_line_text:
                if cdpt not in KINSOKU_NO_START_CHARS:
                    carry = 0
                    while carry < len(current_line_text) and current_line_text[-1 - carry] in KINSOKU_NO_END_CHARS:
                        carry += 1
                    if carry < len(current_line_text):
                        flush(carry)
            current_line_text += cdpt
            current_line_height += adv
            current_metrics.append((adv, width))

        if current_line_text:
            flush(0)

    if not line_text_list:
        append_line("", 0, font_size)

    return line_text_list, line_height_list, line_width_list


def _vert_line_width(line_text: str, font_size: int) -> int:
    """竖排单列的实际最大字形宽度，与 put_text_vertical 的 line_widths 逻辑一致。"""
    max_width = font_size
    for c in line_text:
        w = _vert_char_bitmap_width(font_size, c)
        if w > max_width:
            max_width = w
    return max_width


def _vert_total_height(text: str, font_size: int, config: Any = None, letter_spacing: float = 1.0) -> int:
    """不换行时竖排文本的总高度。"""
    text = text or ''
    text = _BR_RE.sub('', text)
    total = 0
    for c in text:
        total += _vert_char_advance(font_size, c, letter_spacing=letter_spacing)
    return total


# ---------------------------------------------------------------------------
# 横排 CJK 换行引擎（完全内嵌，含标点禁则）
# ---------------------------------------------------------------------------

_NO_START_CHARS = "》，。．」』】）！；：？"
_NO_END_CHARS = "《「『【（"


def _layout_horizontal_cjk(font_size: int, text: str, max_width: int, letter_spacing: float = 1.0) -> Tuple[List[str], List[int]]:
    """
    横排 CJK 换行，完全自包含。

    特性：
    1. [BR] 等统一为 \\n
    2. 标点禁则：行首禁则字符追到上一行；行尾禁则字符推到下一行
    """
    text = _BR_RE.sub('\n', text)
    lines: List[Tuple[str, int]] = []

    for paragraph in text.split('\n'):
        if not paragraph:
            lines.append(("", 0))
            continue

        current_line = ""
        current_width = 0

        for char in paragraph:
            char_width = get_char_offset_x(font_size, char, letter_spacing=letter_spacing)

            if current_width + char_width > max_width and current_line:
                # 行首禁则：如果收尾标点本身触发溢出，仍优先贴到上一行。
                if char in _NO_START_CHARS:
                    current_line += char
                    current_width = get_string_width(font_size, current_line, letter_spacing=letter_spacing)
                    continue

                # 行尾禁则：行尾不能以 no_end_chars 结尾 → 把末字推到下一行
                if current_line and current_line[-1] in _NO_END_CHARS:
                    last_char = current_line[-1]
                    previous_line = current_line[:-1]
                    if previous_line:
                        lines.append((previous_line, get_string_width(font_size, previous_line, letter_spacing=letter_spacing)))
                        current_line = last_char + char
                    else:
                        current_line += char
                else:
                    lines.append((current_line, current_width))
                    current_line = char
                current_width = get_string_width(font_size, current_line, letter_spacing=letter_spacing)
            elif not current_line and char in _NO_START_CHARS:
                # 行首禁则：把它追加到上一行
                if lines:
                    prev_text, prev_w = lines[-1]
                    lines[-1] = (prev_text + char, prev_w + char_width)
                else:
                    current_line += char
                    current_width += char_width
            else:
                current_line += char
                current_width += char_width

        if current_line:
            lines.append((current_line, current_width))

    return [line[0] for line in lines], [line[1] for line in lines]


# ---------------------------------------------------------------------------
# 横排英文换行引擎（完全内嵌，含连字符断字 + 超宽自扩 + 优化 pass）
# ---------------------------------------------------------------------------

def _layout_horizontal_eng(
    font_size: int,
    text: str,
    max_width: int,
    language: str = 'en_US',
    hyphenate: bool = True,
    letter_spacing: float = 1.0,
) -> Tuple[List[str], List[int]]:
    """
    横排英文换行，完全自包含。

    特性：
    1. [BR] 等统一为 \\n，保留强制换行
    2. 超宽时自动扩大 max_width（防止死循环）
    3. Hyphenator 音节断字（语言敏感）
    4. 连字符优化 pass：把下一行音节塞到当前行
    5. 行合并 pass：相邻行合并节省行数
    """
    text = _BR_RE.sub('\n', text)
    max_width = max(max_width, 2 * font_size)

    space_w = get_char_offset_x(font_size, ' ', letter_spacing=letter_spacing)
    hyphen_w = get_char_offset_x(font_size, '-', letter_spacing=letter_spacing)

    paragraphs = text.split('\n')
    words: List[str] = []
    newline_positions: set = set()

    for para_idx, paragraph in enumerate(paragraphs):
        if paragraph.strip():
            para_words = re.split(r'[ \t]+', paragraph)
            words.extend(para_words)
            if para_idx < len(paragraphs) - 1:
                newline_positions.add(len(words) - 1)
        elif para_idx < len(paragraphs) - 1:
            words.append('')
            newline_positions.add(len(words) - 1)

    if not words:
        return [], []

    word_widths = [get_string_width(font_size, w, letter_spacing=letter_spacing) for w in words]

    # 超宽自动扩 max_width
    max_height = 99999
    while True:
        max_lines = max_height // font_size + 1
        expected_size = sum(word_widths) + max((len(word_widths) - 1) * space_w - (max_lines - 1) * hyphen_w, 0)
        max_size = max_width * max_lines
        if max_size < expected_size:
            multiplier = math.sqrt(expected_size / max_size)
            max_width = int(max_width * max(multiplier, 1.05))
            max_height *= multiplier
        else:
            break

    hyphenator = select_hyphenator(language) if hyphenate else None

    # 切音节
    syllables: List[List[str]] = []
    for word in words:
        new_syls: List[str] = []
        if hyphenator and len(word) <= 100:
            try:
                new_syls = hyphenator.syllables(word)
            except Exception:
                new_syls = []
        if not new_syls:
            new_syls = [word] if len(word) <= 3 else list(word)
        normalized: List[str] = []
        for syl in new_syls:
            if get_string_width(font_size, syl, letter_spacing=letter_spacing) > max_width:
                normalized.extend(list(syl))
            else:
                normalized.append(syl)
        syllables.append(normalized)

    # 主换行 pass
    line_words_list: List[List[int]] = []
    line_width_list: List[int] = []
    hyphenation_idx_list: List[int] = []
    line_words: List[int] = []
    line_width = 0
    hyphenation_idx = 0

    def break_line():
        nonlocal line_words, line_width, hyphenation_idx
        line_words_list.append(line_words)
        line_width_list.append(line_width)
        hyphenation_idx_list.append(hyphenation_idx)
        line_words = []
        line_width = 0
        hyphenation_idx = 0

    def get_syllables_range(line_idx, word_pos):
        while word_pos < 0:
            word_pos += len(line_words_list[line_idx])
        word_idx = line_words_list[line_idx][word_pos]
        syl_start = 0
        syl_end = len(syllables[word_idx])
        if line_idx > 0 and word_pos == 0 and line_words_list[line_idx - 1][-1] == word_idx:
            syl_start = hyphenation_idx_list[line_idx - 1]
        if line_idx < len(line_words_list) - 1 and word_pos == len(line_words_list[line_idx]) - 1 and line_words_list[line_idx + 1][0] == word_idx:
            syl_end = hyphenation_idx_list[line_idx]
        return syl_start, syl_end

    i = 0
    while True:
        if i >= len(words):
            if line_width > 0:
                break_line()
            break
        cur_w = space_w if line_width > 0 else 0
        if line_width + cur_w + word_widths[i] <= max_width + hyphen_w:
            line_words.append(i)
            line_width += cur_w + word_widths[i]
            i += 1
            if (i - 1) in newline_positions:
                break_line()
        elif word_widths[i] > max_width:
            j = 0
            hyphenation_idx = 0
            while j < len(syllables[i]):
                syl = syllables[i][j]
                sw = get_string_width(font_size, syl, letter_spacing=letter_spacing)
                if line_width + cur_w + sw <= max_width:
                    cur_w += sw
                    j += 1
                    hyphenation_idx = j
                else:
                    if hyphenation_idx > 0:
                        line_words.append(i)
                        line_width += cur_w
                    cur_w = 0
                    break_line()
            line_words.append(i)
            line_width += cur_w
            i += 1
            if (i - 1) in newline_positions:
                break_line()
        else:
            if hyphenate:
                break_line()
            else:
                line_words.append(i)
                line_width += cur_w + word_widths[i]
                i += 1
                if (i - 1) in newline_positions:
                    break_line()

    # 连字符优化 pass
    max_lines = max_height // font_size + 1
    if hyphenate and len(line_words_list) > max_lines:
        li = 0
        while li < len(line_words_list) - 1:
            lw1 = line_words_list[li]
            lw2 = line_words_list[li + 1]
            left_space = max_width - line_width_list[li]
            first_word = True
            while lw2:
                widx = lw2[0]
                if first_word and widx == lw1[-1]:
                    ss = hyphenation_idx_list[li]
                    se = hyphenation_idx_list[li + 1] if li < len(line_width_list) - 2 and widx == line_words_list[li + 2][0] else len(syllables[widx])
                else:
                    left_space -= space_w
                    ss = 0
                    se = len(syllables[widx]) if len(lw2) > 1 else hyphenation_idx_list[li + 1]
                first_word = False
                cur_w = 0
                for si in range(ss, se):
                    sw = get_string_width(font_size, syllables[widx][si], letter_spacing=letter_spacing)
                    if left_space > cur_w + sw:
                        cur_w += sw
                    else:
                        if cur_w > 0:
                            left_space -= cur_w
                            line_width_list[li] = max_width - left_space
                            hyphenation_idx_list[li] = si
                            lw1.append(widx)
                        break
                else:
                    left_space -= cur_w
                    line_width_list[li] = max_width - left_space
                    lw1.append(widx)
                    lw2.pop(0)
                    continue
                break
            if not lw2:
                line_words_list.pop(li + 1)
                line_width_list.pop(li + 1)
                hyphenation_idx_list.pop(li)
            else:
                li += 1

    # 行合并 pass
    li = 0
    while li < len(line_words_list) - 1:
        lw1 = line_words_list[li]
        lw2 = line_words_list[li + 1]
        merged_widx = -1
        if lw1[-1] == lw2[0]:
            s1, e1 = get_syllables_range(li, -1)
            s2, e2 = get_syllables_range(li + 1, 0)
            w1_text = ''.join(syllables[lw1[-1]][s1:e1])
            w2_text = ''.join(syllables[lw2[0]][s2:e2])
            w1_w = get_string_width(font_size, w1_text, letter_spacing=letter_spacing)
            w2_w = get_string_width(font_size, w2_text, letter_spacing=letter_spacing)
            if len(w2_text) == 1 or w2_w < font_size:
                merged_widx = lw1[-1]
                lw2.pop(0)
                line_width_list[li] += w2_w
                line_width_list[li + 1] -= w2_w + space_w
            elif len(w1_text) == 1 or w1_w < font_size:
                merged_widx = lw1[-1]
                lw1.pop(-1)
                line_width_list[li] -= w1_w + space_w
                line_width_list[li + 1] += w1_w
        if not lw1:
            line_words_list.pop(li)
            line_width_list.pop(li)
            hyphenation_idx_list.pop(li)
        elif not lw2:
            line_words_list.pop(li + 1)
            line_width_list.pop(li + 1)
            hyphenation_idx_list.pop(li)
        elif li >= len(line_words_list) - 1 or line_words_list[li + 1] != merged_widx:
            li += 1

    use_hyphen_chars = hyphenate and hyphenator and max_width > 1.5 * font_size and len(words) > 1

    line_text_list: List[str] = []
    for li, line in enumerate(line_words_list):
        line_text = ''
        for j, widx in enumerate(line):
            s, e = get_syllables_range(li, j)
            line_text += ''.join(syllables[widx][s:e])
            if not line_text:
                continue
            if j == 0 and li > 0 and line_text_list and line_text_list[-1].endswith('-') and line_text.startswith('-'):
                line_text = line_text[1:]
                line_width_list[li] -= hyphen_w
            if j < len(line) - 1 and line_text:
                line_text += ' '
            elif use_hyphen_chars and e != len(syllables[widx]) and len(words[widx]) > 3 and not line_text.endswith('-') and not (e < len(syllables[widx]) and not re.search(r'\w', syllables[widx][e][0])):
                line_text += '-'
                line_width_list[li] += hyphen_w
        line_width_list[li] = get_string_width(font_size, line_text, letter_spacing=letter_spacing)
        line_text_list.append(line_text)

    return line_text_list, line_width_list


# ---------------------------------------------------------------------------
# 统一的布局调度函数
# ---------------------------------------------------------------------------

def _is_cjk_lang(lang: str) -> bool:
    lang = (lang or '').lower().replace('-', '_')
    return (
        any(lang.startswith(p) for p in ('zh', 'ja', 'ko'))
        or lang in ('chs', 'cht', 'jpn', 'zho', 'chi', 'japanese', 'chinese')
    )

def _is_chinese_lang(lang: str) -> bool:
    lang = (lang or '').lower().replace('-', '_')
    return (
        lang.startswith('zh_')
        or lang in ('zh', 'zh_cn', 'zh_tw', 'zh_hans', 'zh_hant', 'chs', 'cht', 'zho', 'chi', 'chinese')
    )

def _is_korean_lang(lang: str) -> bool:
    lang = (lang or '').lower().replace('-', '_')
    return lang in ('kor', 'ko', 'ko_kr', 'korean') or lang.startswith('ko_')

def _is_thai_lang(lang: str) -> bool:
    lang = (lang or '').lower()
    return lang in ('th', 'tha', 'th_th')

def _measure_horizontal_line_width(font_size: int, line_text: str, letter_spacing: float = 1.0) -> int:
    if not line_text:
        return 0
    if hasattr(text_render, '_measure_horizontal_text_width'):
        return text_render._measure_horizontal_text_width(line_text, font_size, letter_spacing=letter_spacing)
    return get_string_width(font_size, line_text, letter_spacing=letter_spacing)

def _tokenize_thai_words(text: str) -> List[str]:
    if not text:
        return []

    if HAS_PYTHAINLP:
        try:
            tokens = thai_word_tokenize(text, engine='nlpo3', keep_whitespace=True)
            if tokens:
                return tokens
        except Exception:
            try:
                tokens = thai_word_tokenize(text, engine='newmm', keep_whitespace=True)
                if tokens:
                    return tokens
            except Exception:
                pass

    return re.findall(r'[\u0E00-\u0E7F]+|\s+|[^\u0E00-\u0E7F\s]+', text)

def _layout_horizontal_thai(font_size: int, text: str, max_width: int, letter_spacing: float = 1.0) -> Tuple[List[str], List[int]]:
    """Thai word-level line breaking. Never split inside a token."""
    text = _BR_RE.sub('\n', text)
    width_limit = max(1, int(max_width))
    lines: List[str] = []
    widths: List[int] = []

    for paragraph in text.split('\n'):
        if not paragraph:
            lines.append("")
            widths.append(0)
            continue

        tokens = _tokenize_thai_words(paragraph)
        if not tokens:
            lines.append(paragraph)
            widths.append(_measure_horizontal_line_width(font_size, paragraph, letter_spacing=letter_spacing))
            continue

        current_parts: List[str] = []
        current_width = 0

        for token in tokens:
            if not token:
                continue

            token_width = _measure_horizontal_line_width(font_size, token, letter_spacing=letter_spacing)
            next_width = current_width + token_width

            if current_parts and next_width > width_limit and not token.isspace():
                line_text = ''.join(current_parts).rstrip()
                if line_text:
                    lines.append(line_text)
                    widths.append(_measure_horizontal_line_width(font_size, line_text, letter_spacing=letter_spacing))
                current_parts = [token.lstrip()]
                current_width = _measure_horizontal_line_width(font_size, current_parts[0], letter_spacing=letter_spacing) if current_parts[0] else 0
                continue

            if not current_parts and token.isspace():
                continue

            current_parts.append(token)
            current_width = next_width

        line_text = ''.join(current_parts).rstrip()
        if line_text or not lines:
            lines.append(line_text)
            widths.append(_measure_horizontal_line_width(font_size, line_text, letter_spacing=letter_spacing))

    if not lines:
        return [""], [0]
    return lines, widths

def _layout_horizontal_korean(font_size: int, text: str, max_width: int, letter_spacing: float = 1.0) -> Tuple[List[str], List[int]]:
    """Korean horizontal layout prefers word-boundary breaks and only splits overlong words."""
    return _layout_horizontal_eng(
        font_size,
        text,
        max_width,
        language='ko_KR',
        hyphenate=False,
        letter_spacing=letter_spacing,
    )


def _calc_horizontal_layout(
    font_size: int,
    text: str,
    max_width: int,
    target_lang: str,
    hyphenate: bool,
    semantic_linebreak: bool = False,
    letter_spacing: float = 1.0,
) -> Tuple[List[str], List[int]]:
    width = max(1, int(max_width))
    if _is_thai_lang(target_lang or 'en_US'):
        return _layout_horizontal_thai(font_size, text, width, letter_spacing=letter_spacing)
    if _is_korean_lang(target_lang or 'en_US'):
        return _layout_horizontal_korean(font_size, text, width, letter_spacing=letter_spacing)
    if _is_cjk_lang(target_lang or 'en_US'):
        if semantic_linebreak and _is_chinese_lang(target_lang or 'en_US'):
            semantic_layout = layout_chinese_cjk(
                font_size,
                text,
                width,
                horizontal=True,
                letter_spacing=letter_spacing,
            )
            if semantic_layout:
                return semantic_layout
        return _layout_horizontal_cjk(font_size, text, width, letter_spacing=letter_spacing)
    return _layout_horizontal_eng(font_size, text, width, language=target_lang or 'en_US', hyphenate=hyphenate, letter_spacing=letter_spacing)


def _calc_vertical_layout(
    font_size: int,
    text: str,
    max_height: int,
    config: Any,
    target_lang: str = "",
    semantic_linebreak: bool = False,
    letter_spacing: float = 1.0,
) -> Tuple[List[str], List[int]]:
    height = max(1, int(max_height))
    if semantic_linebreak and _is_chinese_lang(target_lang or ""):
        semantic_layout = layout_chinese_cjk(
            font_size,
            text,
            height,
            horizontal=False,
            letter_spacing=letter_spacing,
        )
        if semantic_layout:
            return semantic_layout
    return _layout_vertical(font_size, text, height, config=config, letter_spacing=letter_spacing)


# ---------------------------------------------------------------------------
# fallback: 像素预算均匀插 [BR]
# ---------------------------------------------------------------------------

def _insert_br_by_word_pixel_budget(
    text: str,
    n_segments: int,
    font_size: int,
    letter_spacing: float = 1.0,
) -> Optional[str]:
    words = re.findall(r'\S+', text or '')
    if len(words) <= 1:
        return None

    n_segments = max(1, min(int(n_segments), len(words)))
    if n_segments <= 1:
        return ' '.join(words)

    space_w = max(0, get_char_offset_x(font_size, ' ', letter_spacing=letter_spacing))
    word_widths = [max(0, get_string_width(font_size, word, letter_spacing=letter_spacing)) for word in words]
    prefix: List[int] = []
    total = 0
    for idx, width in enumerate(word_widths):
        total += width
        if idx > 0:
            total += space_w
        prefix.append(total)

    if total <= 0:
        return None

    break_positions: List[int] = []
    prev = 0
    for k in range(1, n_segments):
        target = total * (k / n_segments)
        min_pos = prev + 1
        max_pos = len(words) - (n_segments - k)
        if min_pos > max_pos:
            break

        idx = bisect_left(prefix, target)
        candidates = []
        for ci in (idx - 1, idx):
            pos = ci + 1
            if min_pos <= pos <= max_pos:
                candidates.append(pos)
        if candidates:
            pos = min(candidates, key=lambda p: abs(prefix[p - 1] - target))
        else:
            pos = min(max(idx + 1, min_pos), max_pos)
        break_positions.append(pos)
        prev = pos

    if not break_positions:
        return None

    parts = []
    start = 0
    for pos in break_positions:
        parts.append(' '.join(words[start:pos]))
        start = pos
    parts.append(' '.join(words[start:]))
    return '[BR]'.join(part for part in parts if part)


def _insert_br_by_pixel_budget(
    text: str,
    n_segments: int,
    font_size: int,
    horizontal: bool,
    letter_spacing: float = 1.0,
    target_lang: str = "",
) -> str:
    if not text or n_segments <= 1:
        return text

    if horizontal and _is_korean_lang(target_lang):
        word_wrapped = _insert_br_by_word_pixel_budget(text, n_segments, font_size, letter_spacing)
        if word_wrapped:
            return word_wrapped

    text_len = len(text)
    if text_len <= 1:
        return text

    n_segments = max(1, min(n_segments, text_len))
    n_breaks = n_segments - 1
    if n_breaks <= 0:
        return text

    if horizontal:
        advances = [max(0, get_char_offset_x(font_size, c, letter_spacing=letter_spacing)) for c in text]
    else:
        advances = [max(0, get_char_offset_y(font_size, c, letter_spacing=letter_spacing)) for c in text]

    prefix: List[int] = []
    total = 0
    for adv in advances:
        total += adv
        prefix.append(total)

    if total <= 0:
        step = text_len / n_segments
        break_positions = []
        prev = 0
        for k in range(1, n_segments):
            pos = int(round(step * k))
            pos = max(prev + 1, min(pos, text_len - (n_segments - k)))
            break_positions.append(pos)
            prev = pos
    else:
        break_positions = []
        prev = 0
        for k in range(1, n_segments):
            target = total * (k / n_segments)
            min_pos = prev + 1
            max_pos = text_len - (n_segments - k)
            if min_pos > max_pos:
                break
            idx = bisect_left(prefix, target)
            candidates = []
            for ci in (idx - 1, idx):
                pos = ci + 1
                if min_pos <= pos <= max_pos:
                    candidates.append(pos)
            if candidates:
                pos = min(candidates, key=lambda p: abs(prefix[p - 1] - target))
            else:
                pos = min(max(idx + 1, min_pos), max_pos)
            break_positions.append(pos)
            prev = pos

    if not break_positions:
        return text

    break_set = set(break_positions)
    out = []
    for i, ch in enumerate(text, start=1):
        out.append(ch)
        if i in break_set and i < text_len:
            out.append("[BR]")
    return "".join(out)


# ---------------------------------------------------------------------------
# 最优换行搜索
# ---------------------------------------------------------------------------

def _find_best_lines_for_target_segments(
    clean_text: str,
    font_size: int,
    horizontal: bool,
    target_segments: int,
    target_lang: str,
    config: Any,
    line_spacing_multiplier: float = 1.0,
    letter_spacing_multiplier: float = 1.0,
    max_line_budget: Optional[float] = None,
    box_width: Optional[float] = None,
    box_height: Optional[float] = None,
) -> List[str]:
    if not clean_text:
        return []

    hyphenate = _hyphenate_enabled(config)
    semantic_linebreak = _semantic_linebreak_enabled(config)

    if horizontal:
        base_lines, base_metrics = _calc_horizontal_layout(
            font_size,
            clean_text,
            99999,
            target_lang,
            hyphenate,
            semantic_linebreak=semantic_linebreak,
            letter_spacing=letter_spacing_multiplier,
        )
        total_budget = max(1, int(max(base_metrics))) if base_metrics else max(1, get_string_width(font_size, clean_text, letter_spacing=letter_spacing_multiplier))
    else:
        base_lines, base_metrics = _calc_vertical_layout(
            font_size,
            clean_text,
            99999,
            config,
            target_lang=target_lang,
            semantic_linebreak=semantic_linebreak,
            letter_spacing=letter_spacing_multiplier,
        )
        total_budget = max(1, int(max(base_metrics))) if base_metrics else max(1, _vert_total_height(clean_text, font_size, config=config, letter_spacing=letter_spacing_multiplier))

    _ = base_lines
    min_budget = max(1, int(font_size))
    max_budget = max(min_budget, total_budget)
    target_segments = max(1, target_segments)
    semantic_budget_limit = max_budget
    if isinstance(max_line_budget, (int, float)) and math.isfinite(max_line_budget) and max_line_budget > 0:
        semantic_budget_limit = max(min_budget, min(max_budget, int(max_line_budget)))

    def layout_for_budget(budget: int):
        budget = max(min_budget, min(int(budget), max_budget))
        if horizontal:
            return _calc_horizontal_layout(
                font_size,
                clean_text,
                budget,
                target_lang,
                hyphenate,
                semantic_linebreak=semantic_linebreak,
                letter_spacing=letter_spacing_multiplier,
            )
        return _calc_vertical_layout(
            font_size,
            clean_text,
            budget,
            config,
            target_lang=target_lang,
            semantic_linebreak=semantic_linebreak,
            letter_spacing=letter_spacing_multiplier,
        )

    if semantic_linebreak and _is_chinese_lang(target_lang or ""):
        best_exact: Optional[Tuple[int, List[str]]] = None
        low, high = min_budget, semantic_budget_limit
        while low <= high:
            mid = (low + high) // 2
            lines, _ = layout_for_budget(mid)
            line_count = len(lines) if lines else 0
            if line_count <= 0:
                break
            if line_count == target_segments:
                best_exact = (mid, lines)
                low = mid + 1
            elif line_count > target_segments:
                low = mid + 1
            else:
                high = mid - 1

        if best_exact is not None:
            return best_exact[1]

        budget = max(min_budget, min(semantic_budget_limit, int(math.ceil(total_budget / target_segments))))
        lines, _ = layout_for_budget(budget)
        return lines or []

    evaluated = {}

    def evaluate(budget: int):
        budget = max(min_budget, min(int(budget), max_budget))
        if budget in evaluated:
            return evaluated[budget]

        if horizontal:
            lines, metrics = _calc_horizontal_layout(
                font_size,
                clean_text,
                budget,
                target_lang,
                hyphenate,
                semantic_linebreak=semantic_linebreak,
                letter_spacing=letter_spacing_multiplier,
            )
        else:
            lines, metrics = _calc_vertical_layout(
                font_size,
                clean_text,
                budget,
                config,
                target_lang=target_lang,
                semantic_linebreak=semantic_linebreak,
                letter_spacing=letter_spacing_multiplier,
            )

        if not lines:
            evaluated[budget] = None
            return None

        line_count = len(lines)
        geometry_overflow = _line_break_geometry_overflow_score(
            lines,
            metrics,
            horizontal,
            font_size,
            line_spacing_multiplier,
            box_width,
            box_height,
        )
        score = _line_break_quality_score(
            lines,
            metrics,
            target_segments,
            geometry_overflow=geometry_overflow,
        )
        evaluated[budget] = (score, lines, line_count)
        return evaluated[budget]

    low, high = min_budget, max_budget
    for _ in range(24):
        if low > high:
            break
        mid = (low + high) // 2
        result = evaluate(mid)
        if result is None:
            break
        _, _, line_count = result
        if line_count > target_segments:
            low = mid + 1
        else:
            high = mid - 1

    anchors = {min_budget, max_budget, low, high, low - 1, low + 1, high - 1, high + 1}
    base = max_budget / max(1, target_segments)
    for factor in (0.75, 0.9, 1.0, 1.1, 1.25):
        anchors.add(int(round(base * factor)))
    for anchor in anchors:
        evaluate(anchor)

    candidates = [v for v in evaluated.values() if v is not None]
    if not candidates:
        return []
    _, best_lines, _ = min(candidates, key=lambda item: item[0])
    # 返回候选断行文本；旧横排块标签不再作为渲染协议。
    return best_lines
def _find_best_lines_for_rect_shape(
    clean_text: str,
    font_size: int,
    horizontal: bool,
    bubble_width: float,
    bubble_height: float,
    target_lang: str,
    config: Any,
    line_spacing_multiplier: float,
    letter_spacing_multiplier: float,
    max_line_budget: Optional[float] = None,
) -> NoBrLayoutResult:
    """Choose the line count whose measured footprint best fits a rectangle."""
    text_len = len(clean_text)
    safe_font_size = max(1, int(font_size))
    box_width = max(1.0, float(bubble_width))
    box_height = max(1.0, float(bubble_height))
    if text_len <= 0:
        return NoBrLayoutResult("", safe_font_size, 1, 0.0, 0.0)

    max_segments = min(
        text_len,
        max(1, min(64, max(8, int(max(box_width, box_height) // safe_font_size) + 8))),
    )
    target_ratio = box_width / box_height
    best: Optional[tuple[tuple[float, ...], NoBrLayoutResult]] = None
    seen_text: set[str] = set()

    for target_segments in range(1, max_segments + 1):
        lines = _find_best_lines_for_target_segments(
            clean_text,
            safe_font_size,
            horizontal,
            target_segments,
            target_lang,
            config,
            line_spacing_multiplier=line_spacing_multiplier,
            letter_spacing_multiplier=letter_spacing_multiplier,
            max_line_budget=max_line_budget,
            box_width=box_width,
            box_height=box_height,
        )
        if (
            len(lines) != target_segments
            and not (_semantic_linebreak_enabled(config) and _is_chinese_lang(target_lang or ""))
        ):
            forced_text = _insert_br_by_pixel_budget(
                clean_text,
                target_segments,
                safe_font_size,
                horizontal,
                letter_spacing=letter_spacing_multiplier,
                target_lang=target_lang,
            )
            if forced_text:
                forced_lines = forced_text.split("[BR]")
                if len(forced_lines) == target_segments:
                    lines = forced_lines
        if not lines:
            continue

        text_with_br = "[BR]".join(lines) if len(lines) > 1 else clean_text
        if text_with_br in seen_text:
            continue
        seen_text.add(text_with_br)
        n_segments, required_width, required_height = _measure_required_size(
            text_with_br,
            safe_font_size,
            horizontal,
            line_spacing_multiplier,
            target_lang,
            config,
            letter_spacing_multiplier=letter_spacing_multiplier,
        )
        if required_width <= 0 or required_height <= 0:
            continue

        width_scale = required_width / box_width
        height_scale = required_height / box_height
        overflow = max(0.0, width_scale - 1.0, height_scale - 1.0)
        measured_ratio = required_width / required_height
        ratio_error = abs(math.log(max(measured_ratio, 1e-9) / max(target_ratio, 1e-9)))
        dimension_error = max(abs(width_scale - 1.0), abs(height_scale - 1.0))
        score = (
            1.0 if overflow > 0.0 else 0.0,
            overflow,
            ratio_error,
            dimension_error,
        )
        result = NoBrLayoutResult(
            text_with_br,
            safe_font_size,
            max(1, int(n_segments)),
            float(required_width),
            float(required_height),
        )
        if best is None or score < best[0]:
            best = (score, result)

    if best is not None:
        return best[1]

    _, required_width, required_height = _measure_unwrapped_required_size(
        clean_text,
        safe_font_size,
        horizontal,
        config=config,
        letter_spacing_multiplier=letter_spacing_multiplier,
    )
    return NoBrLayoutResult(clean_text, safe_font_size, 1, required_width, required_height)



# ---------------------------------------------------------------------------
# 尺寸度量
# ---------------------------------------------------------------------------

def _measure_required_size(
    text_with_br: str,
    font_size: int,
    horizontal: bool,
    line_spacing_multiplier: float,
    target_lang: str,
    config: Any,
    letter_spacing_multiplier: float = 1.0,
) -> Tuple[int, float, float]:
    semantic_linebreak = _semantic_linebreak_enabled(config)

    if horizontal:
        metrics = text_render.measure_rich_text_metrics(
            font_size,
            text_with_br,
            True,
            line_spacing_multiplier,
            config=config,
            letter_spacing=letter_spacing_multiplier,
        )
        return (
            max(1, int(metrics['n_lines'])),
            float(metrics['width']),
            float(metrics['height']),
        )

    lines, heights = _calc_vertical_layout(
        font_size,
        text_with_br,
        99999,
        config,
        target_lang=target_lang,
        semantic_linebreak=semantic_linebreak,
        letter_spacing=letter_spacing_multiplier,
    )
    n = max(1, len(lines))
    spacing_x = int(font_size * 0.2 * line_spacing_multiplier)
    required_height = max(heights) if heights else _vert_total_height(
        _normalize_no_br_text(text_with_br, horizontal=False),
        font_size,
        config=config,
        letter_spacing=letter_spacing_multiplier,
    )
    # 精确计算各列实际字形宽度之和，与 put_text_vertical 的 line_widths 逻辑一致
    line_widths = [_vert_line_width(line, font_size) for line in lines]
    required_width = sum(line_widths) + spacing_x * max(0, n - 1)
    return n, float(required_width), float(required_height)


def _measure_unwrapped_required_size(
    text: str,
    font_size: int,
    horizontal: bool,
    config: Any = None,
    letter_spacing_multiplier: float = 1.0,
) -> Tuple[int, float, float]:
    clean_text = _normalize_no_br_text(text, horizontal=horizontal)
    if not clean_text:
        return 1, 0.0, 0.0

    if horizontal:
        metrics = text_render.measure_rich_text_metrics(
            font_size,
            clean_text,
            True,
            1.0,
            config=config,
            letter_spacing=letter_spacing_multiplier,
        )
        return 1, float(metrics['width']), float(metrics['height'])

    required_height = _vert_total_height(clean_text, font_size, config=config, letter_spacing=letter_spacing_multiplier)
    required_width = _vert_line_width(clean_text, font_size)
    return 1, float(required_width), float(required_height)


def _resolve_initial_segments(
    text_len: int,
    horizontal: bool,
    bubble_width: float,
    bubble_height: float,
    seed_segments: int,
) -> int:
    if text_len <= 0:
        return 1

    try:
        explicit_seed = int(seed_segments)
    except (TypeError, ValueError):
        explicit_seed = 0

    if explicit_seed > 0:
        return max(1, min(explicit_seed, text_len))

    safe_width = bubble_width if isinstance(bubble_width, (int, float)) and bubble_width > 0 else 1.0
    safe_height = bubble_height if isinstance(bubble_height, (int, float)) and bubble_height > 0 else 1.0
    aspect_segments = safe_height / safe_width if horizontal else safe_width / safe_height
    estimated_segments = int(round(aspect_segments))
    return max(1, min(estimated_segments, text_len))


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------

def solve_no_br_layout(
    text: str,
    horizontal: bool,
    seed_segments: int,
    seed_font_size: int,
    bubble_width: float,
    bubble_height: float,
    min_font_size: int,
    max_font_size: int,
    line_spacing_multiplier: float,
    target_lang: str = "en_US",
    config: Any = None,
    iterations: int = 3,
    letter_spacing_multiplier: float = 1.0,
    adjust_font_size: bool = True,
    max_line_budget: Optional[float] = None,
    debug_context: str = "",
    debug_expected_segments: Optional[int] = None,
) -> NoBrLayoutResult:
    clean_text = _normalize_no_br_text(text, horizontal=horizontal)
    if not clean_text:
        return NoBrLayoutResult("", max(1, min_font_size), 1, 0.0, 0.0)
    current_region = getattr(config, "_current_region", None) if config is not None else None
    force_no_wrap_single_region = should_force_no_wrap_single_region(current_region)

    text_len = len(clean_text)
    bw = bubble_width if isinstance(bubble_width, (int, float)) and bubble_width > 0 else 1.0
    bh = bubble_height if isinstance(bubble_height, (int, float)) and bubble_height > 0 else 1.0
    safe_min_font = max(1, int(min_font_size))
    safe_max_font = max(safe_min_font, int(max_font_size))
    current_font = max(safe_min_font, min(int(seed_font_size), safe_max_font))
    current_segments = _resolve_initial_segments(text_len, horizontal, bw, bh, seed_segments)
    line_spacing_multiplier = line_spacing_multiplier or 1.0
    letter_spacing_multiplier = letter_spacing_multiplier or 1.0
    semantic_debug = _semantic_linebreak_enabled(config) and _is_chinese_lang(target_lang or "")
    initial_segments = current_segments
    initial_font = current_font

    def finish(result: NoBrLayoutResult, reason: str) -> NoBrLayoutResult:
        if semantic_debug:
            expected_segments = (
                int(debug_expected_segments)
                if isinstance(debug_expected_segments, (int, float)) and debug_expected_segments > 0
                else None
            )
            append_chinese_linebreak_debug_record(
                config,
                {
                    "stage": debug_context or "layout",
                    "region_index": getattr(config, "_semantic_linebreak_current_region_idx", None) if config is not None else None,
                    "input": clean_text,
                    "direction": "h" if horizontal else "v",
                    "seed_font": seed_font_size,
                    "initial_font": initial_font,
                    "output_font": result.font_size,
                    "seed_target": seed_segments,
                    "initial_target": initial_segments,
                    "output_segments": result.n_segments,
                    "box_budget": {"width": float(bw), "height": float(bh)},
                    "line_budget": (
                        float(max_line_budget)
                        if isinstance(max_line_budget, (int, float)) and math.isfinite(max_line_budget)
                        else None
                    ),
                    "adjust_font": bool(adjust_font_size),
                    "expected_segments": expected_segments,
                    "accepted": None if expected_segments is None else result.n_segments == expected_segments,
                    "required": {"width": float(result.required_width), "height": float(result.required_height)},
                    "reason": reason,
                    "output": result.text_with_br,
                },
            )
        return result

    if force_no_wrap_single_region and _should_relax_block_box_no_wrap(
        current_region,
        clean_text,
        current_font,
        horizontal,
        bw,
        bh,
        config=config,
        letter_spacing_multiplier=letter_spacing_multiplier,
    ):
        force_no_wrap_single_region = False

    if force_no_wrap_single_region:
        current_font = max(safe_min_font, min(int(seed_font_size), safe_max_font))
        if not adjust_font_size:
            _, required_width, required_height = _measure_unwrapped_required_size(
                clean_text,
                current_font,
                horizontal,
                config=config,
                letter_spacing_multiplier=letter_spacing_multiplier,
            )
            return finish(NoBrLayoutResult(clean_text, current_font, 1, required_width, required_height), "force_no_wrap/no_adjust")
        for _ in range(max(1, int(iterations))):
            _, required_width, required_height = _measure_unwrapped_required_size(
                clean_text,
                current_font,
                horizontal,
                config=config,
                letter_spacing_multiplier=letter_spacing_multiplier,
            )

            if required_width <= 0 or required_height <= 0:
                break

            fit_scale = min(bw / required_width, bh / required_height)
            if not math.isfinite(fit_scale) or fit_scale <= 0:
                fit_scale = 1.0
            next_font = max(safe_min_font, min(int(current_font * fit_scale), safe_max_font))

            if next_font == current_font:
                return finish(NoBrLayoutResult(clean_text, current_font, 1, required_width, required_height), "force_no_wrap/stable")

            current_font = next_font

        _, required_width, required_height = _measure_unwrapped_required_size(
            clean_text,
            current_font,
            horizontal,
            config=config,
            letter_spacing_multiplier=letter_spacing_multiplier,
        )
        return finish(NoBrLayoutResult(clean_text, current_font, 1, required_width, required_height), "force_no_wrap/final")
    try:
        explicit_seed_segments = int(seed_segments)
    except (TypeError, ValueError):
        explicit_seed_segments = 0

    if explicit_seed_segments <= 0:
        for _ in range(max(1, int(iterations))):
            shape_result = _find_best_lines_for_rect_shape(
                clean_text,
                current_font,
                horizontal,
                bw,
                bh,
                target_lang,
                config,
                line_spacing_multiplier,
                letter_spacing_multiplier,
                max_line_budget=max_line_budget,
            )
            if not adjust_font_size:
                return finish(shape_result, "shape/no_adjust")

            fit_scale = min(
                bw / max(shape_result.required_width, 1.0),
                bh / max(shape_result.required_height, 1.0),
            )
            if not math.isfinite(fit_scale) or fit_scale <= 0:
                fit_scale = 1.0
            next_font = max(safe_min_font, min(int(current_font * fit_scale), safe_max_font))
            if next_font == current_font:
                return finish(shape_result, "shape/fit_stable")
            current_font = next_font

        shape_result = _find_best_lines_for_rect_shape(
            clean_text,
            current_font,
            horizontal,
            bw,
            bh,
            target_lang,
            config,
            line_spacing_multiplier,
            letter_spacing_multiplier,
            max_line_budget=max_line_budget,
        )
        return finish(shape_result, "shape/final")

    for _ in range(max(1, int(iterations))):
        lines = _find_best_lines_for_target_segments(
            clean_text,
            current_font,
            horizontal,
            current_segments,
            target_lang,
            config,
            line_spacing_multiplier=line_spacing_multiplier,
            letter_spacing_multiplier=letter_spacing_multiplier,
            max_line_budget=max_line_budget,
            box_width=bw,
            box_height=bh,
        )
        if force_no_wrap_single_region:
            text_with_br = clean_text
        elif lines and len(lines) > 1:
            text_with_br = "[BR]".join(lines)
        elif current_segments > 1:
            text_with_br = _insert_br_by_pixel_budget(clean_text, current_segments, current_font, horizontal, letter_spacing=letter_spacing_multiplier, target_lang=target_lang)
        else:
            text_with_br = clean_text

        n_actual, required_width, required_height = _measure_required_size(
            text_with_br,
            current_font,
            horizontal,
            line_spacing_multiplier,
            target_lang,
            config,
            letter_spacing_multiplier=letter_spacing_multiplier,
        )

        if required_width <= 0 or required_height <= 0:
            break

        next_segments = max(1, min(n_actual, text_len))
        if not adjust_font_size:
            if next_segments == current_segments:
                return finish(NoBrLayoutResult(text_with_br, current_font, n_actual, required_width, required_height), "no_adjust/stable")
            current_segments = next_segments
            continue

        fit_scale = min(bw / required_width, bh / required_height)
        if not math.isfinite(fit_scale) or fit_scale <= 0:
            fit_scale = 1.0
        next_font = max(safe_min_font, min(int(current_font * fit_scale), safe_max_font))

        if next_font == current_font and next_segments == current_segments:
            return finish(NoBrLayoutResult(text_with_br, current_font, n_actual, required_width, required_height), "fit/stable")

        current_font = next_font
        current_segments = next_segments

    final_lines = _find_best_lines_for_target_segments(
        clean_text,
        current_font,
        horizontal,
        current_segments,
        target_lang,
        config,
        line_spacing_multiplier=line_spacing_multiplier,
        letter_spacing_multiplier=letter_spacing_multiplier,
        max_line_budget=max_line_budget,
        box_width=bw,
        box_height=bh,
    )
    if force_no_wrap_single_region:
        final_text = clean_text
    elif final_lines and len(final_lines) > 1:
        final_text = "[BR]".join(final_lines)
    elif current_segments > 1:
        final_text = _insert_br_by_pixel_budget(clean_text, current_segments, current_font, horizontal, letter_spacing=letter_spacing_multiplier, target_lang=target_lang)
    else:
        final_text = clean_text

    n_final, required_width, required_height = _measure_required_size(
        final_text,
        current_font,
        horizontal,
        line_spacing_multiplier,
        target_lang,
        config,
        letter_spacing_multiplier=letter_spacing_multiplier,
    )
    return finish(NoBrLayoutResult(final_text, current_font, n_final, required_width, required_height), "final")
def _solve_unified_no_br_layout(
    text: str,
    render_horizontally: bool,
    target_font_size: int,
    bubble_width: float,
    bubble_height: float,
    layout_min_font_size: int,
    line_spacing_multiplier: float,
    letter_spacing_multiplier: float,
    config: Config = None,
    target_lang: str = None,
    max_font_size: Optional[int] = None,
) -> str:
    """Run rectangle-shape selection while preserving the line-one special case."""
    seed_segments = 0

    safe_target_font_size = max(int(target_font_size), int(layout_min_font_size), 1)
    safe_max_font_size = max(
        safe_target_font_size,
        int(max_font_size) if isinstance(max_font_size, (int, float)) else safe_target_font_size,
    )
    safe_bubble_width = float(bubble_width) if isinstance(bubble_width, (int, float)) and bubble_width > 0 else 1.0
    safe_bubble_height = float(bubble_height) if isinstance(bubble_height, (int, float)) and bubble_height > 0 else 1.0

    return solve_no_br_layout(
        text=text,
        horizontal=render_horizontally,
        seed_segments=seed_segments,
        seed_font_size=safe_target_font_size,
        bubble_width=safe_bubble_width,
        bubble_height=safe_bubble_height,
        min_font_size=layout_min_font_size,
        max_font_size=safe_max_font_size,
        line_spacing_multiplier=line_spacing_multiplier,
        letter_spacing_multiplier=letter_spacing_multiplier,
        target_lang=target_lang,
        config=config,
        adjust_font_size=False,
        debug_context="rect_shape",
    ).text_with_br
