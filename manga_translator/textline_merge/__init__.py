import itertools
import math
import unicodedata
from collections import Counter
from copy import copy
from typing import Dict, Iterator, List, Optional, Set, Tuple

import networkx as nx
import numpy as np
from shapely.geometry import Polygon

from ..utils import (
    ROW_ANGLE_TOLERANCE,
    ROW_HEIGHT_RATIO,
    ROW_MIN_OVERLAP,
    TEXTLINE_ASPECT,
    Quadrilateral,
    TextBlock,
    horizontal_row_distance,
    is_compact_textline,
    quadrilateral_can_merge_region,
)
from ..utils.log import get_logger

logger = get_logger('textline_merge')

GROUP_BUBBLE_LABELS = {'balloon', 'qipao', 'other'}
GROUP_STRIP_LABELS = {'changfangtiao'}
WRAP_ONLY_LABELS = {'other'}
WRAPPED_TEXT_LABELS = (GROUP_STRIP_LABELS | GROUP_BUBBLE_LABELS | {None}) - WRAP_ONLY_LABELS
MODEL_ASSISTED_MIN_FONT_SIZE_RATIO = 0.5
DEFAULT_MERGE_GAMMA = 0.8
CLIPPED_ROW_MIN_COVER = 0.5  # at least half the edge row must share its neighbor's wrapper
SINGLE_LETTER_WORDS = frozenset(('I', 'A', 'a'))

_SMALL_KANA_CHARS = frozenset('ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ')
_CJK_PUNCT_EXTRA = frozenset('…―—～〜・ー')


def _effective_char_units(text: str) -> float:
    """估算文本沿阅读方向的有效字符单元数（全角方块字≈1.0，半角拉丁≈0.55）。"""
    if not text:
        return 0.0
    total = 0.0
    for ch in text:
        if ch in ('\r', '\n', '\t'):
            continue
        if ch == ' ':
            total += 0.30
        elif ch == '\u3000':
            total += 0.50
        elif ch in _SMALL_KANA_CHARS:
            total += 0.90
        elif ch in _CJK_PUNCT_EXTRA or ('\u3001' <= ch <= '\u303f') or ('\uff01' <= ch <= '\uff0f') or ('\uff1a' <= ch <= '\uff20') or ('\uff3b' <= ch <= '\uff40') or ('\uff5b' <= ch <= '\uff65'):
            total += 0.75
        elif unicodedata.east_asian_width(ch) in ('W', 'F'):
            total += 1.0
        elif ch.isalnum():
            total += 0.55
        else:
            total += 0.45
    return total


def estimate_block_line_count_from_text_geometry(
    txtln: Quadrilateral,
    region: Optional[TextBlock],
    proj_est_lines: int,
) -> Tuple[int, Optional[int]]:
    """OCR 完成后对整块检测框（is_block_box）用「文本长度 × 框宽高比」做行/列数几何下限校核。

    即使检测阶段因振假名粘连、轻微倾斜或低对比度导致像素投影把多列气泡错估成 1 行，
    只要 OCR 文本长度与框几何比例在物理上不可能排成单行，即可兜底修正行数与虚高字号。
    返回 (refined_line_count, refined_font_size_or_None)。
    """
    base_est = max(1, int(proj_est_lines or 1))
    text = getattr(txtln, 'text', None) or (getattr(region, 'text', None) if region is not None else '') or ''
    if not isinstance(text, str) or not text.strip():
        return base_est, None

    explicit_lines = len([ln for ln in text.splitlines() if ln.strip()])
    base_est = max(base_est, explicit_lines)

    # 拟声词（SFX）常为大角度倾斜手写体，轴对齐外接框宽高比失真大，不做几何下限抬升
    if _get_det_label(txtln) == 'onomatopoeia':
        return base_est, None

    pts = np.asarray(txtln.pts, dtype=np.float64).reshape(-1, 2)
    if pts.shape[0] < 3:
        return base_est, None
    if pts.shape[0] == 4:
        # 优先使用旋转框未旋转边长（对轴对齐框与 AABB 等价），防止倾斜单列/单行框的 AABB 膨胀误判为多列
        p_top = 0.5 * (pts[0] + pts[1])
        p_bot = 0.5 * (pts[2] + pts[3])
        p_right = 0.5 * (pts[1] + pts[2])
        p_left = 0.5 * (pts[3] + pts[0])
        bw = float(np.linalg.norm(p_right - p_left))
        bh = float(np.linalg.norm(p_bot - p_top))
    else:
        bw = float(np.max(pts[:, 0]) - np.min(pts[:, 0]))
        bh = float(np.max(pts[:, 1]) - np.min(pts[:, 1]))
    if bw < 4.0 or bh < 4.0:
        return base_est, None

    direction = None
    for candidate in (
        getattr(region, 'detected_direction', None) if region is not None else None,
        getattr(txtln, 'detected_direction', None),
        getattr(txtln, 'assigned_direction', None),
        getattr(txtln, 'direction', None),
    ):
        if isinstance(candidate, str) and candidate.lower() in ('h', 'v', 'horizontal', 'vertical'):
            direction = 'h' if candidate.lower().startswith('h') else 'v'
            break
    if direction is None:
        direction = 'v' if bh >= bw else 'h'

    cross_side, along_side = (bw, bh) if direction == 'v' else (bh, bw)
    l_eff = _effective_char_units(text)
    if l_eff < 3.5:
        return base_est, None

    # 无量纲排布比 r = L_eff * (跨行边 / 行进边)：
    # 真单行（含单侧振假名）r 通常在 0.7~1.75；>= 2.15 在几何上必然为多行/多列。
    geom_ratio = l_eff * (cross_side / along_side)
    if geom_ratio < 2.15:
        return base_est, None

    geom_est = max(2, int(round(math.sqrt(geom_ratio / 1.05))))
    max_by_box = max(2, int(cross_side // 8.0))
    max_by_text = max(2, int(math.floor(l_eff / 1.5)))
    geom_est = min(geom_est, max_by_box, max_by_text, 12)
    if geom_est <= base_est:
        return base_est, None

    current_fs = int(getattr(region, 'font_size', 0) or 0) if region is not None else int(round(getattr(txtln, 'font_size', 0) or 0))
    if base_est <= 1:
        refined_lines = geom_est
        refined_fs: Optional[int] = None
        # 当像素投影坍塌为 1 行时，估计字号常被粘连多列撑大；若明显超出合理单列宽度则回调至几何估算值
        if current_fs > int(round((cross_side / float(refined_lines)) * 1.05)):
            refined_fs = max(8, int(round(cross_side / ((refined_lines - 1) * 1.15 + 1.0))))
        logger.info(
            f"[Block Line Count] Refined estimated_line_count: {base_est} -> {refined_lines} "
            f"(dir={direction}, geom_ratio={geom_ratio:.2f}, l_eff={l_eff:.1f}"
            + (f", font_size={current_fs}->{refined_fs}" if refined_fs is not None else "")
            + ")"
        )
        return refined_lines, refined_fs

    # 投影已检出 >=2 行但局部列粘连偏少时，结合已测字号做受控抬升
    if current_fs > 0:
        max_by_fs = max(base_est, int(round(cross_side / max(0.85 * float(current_fs), 1.0))))
        refined_lines = max(base_est, min(geom_est, max_by_fs))
    else:
        refined_lines = geom_est
    if refined_lines > base_est:
        logger.info(
            f"[Block Line Count] Upgraded estimated_line_count: {base_est} -> {refined_lines} "
            f"(dir={direction}, geom_ratio={geom_ratio:.2f}, l_eff={l_eff:.1f})"
        )
    return refined_lines, None

def _get_det_label(txtln: Quadrilateral) -> Optional[str]:
    label = getattr(txtln, 'det_label', None)
    if label is None:
        label = getattr(txtln, 'yolo_label', None)
    if isinstance(label, str):
        label = label.strip().lower()
        if label:
            return label
    return None

def _resolve_block_det_label(txtlns: List[Quadrilateral]) -> Optional[str]:
    """聚合文本块内各检测框的 det_label，供后续排版区分拟声词（onomatopoeia）等类别。"""
    labels = [_get_det_label(txtln) for txtln in txtlns]
    non_empty = [lbl for lbl in labels if lbl]
    if not non_empty:
        return None
    unique_labels = set(non_empty)
    if len(unique_labels) == 1:
        only_label = next(iter(unique_labels))
        # 仅当构成该文本块的全部检测框均为 onomatopoeia 时才标为拟声词，避免混入未标正文的块被误判
        if only_label == 'onomatopoeia' and any(lbl is None for lbl in labels):
            return None
        return only_label
    # 混合标签时按非拟声词面积加权取主标签，避免对话混入 SFX 框后被当作拟声词限制字号
    area_by_label: Dict[str, float] = {}
    for txtln, lbl in zip(txtlns, labels):
        if lbl and lbl != 'onomatopoeia':
            area_by_label[lbl] = area_by_label.get(lbl, 0.0) + max(float(getattr(txtln, 'area', 0.0) or 0.0), 1.0)
    if area_by_label:
        return max(area_by_label.items(), key=lambda kv: kv[1])[0]
    return None


def _build_text_block_from_txtlns(txtlns: List[Quadrilateral], fg_color: Tuple[int, int, int], bg_color: Tuple[int, int, int], config) -> Optional[TextBlock]:
    unique_txtlns = []
    seen_coords = set()
    for txtln in txtlns:
        coords_tuple = tuple(txtln.pts.reshape(-1))
        if coords_tuple not in seen_coords:
            seen_coords.add(coords_tuple)
            unique_txtlns.append(txtln)

    if not unique_txtlns:
        return None

    total_area = sum([txtln.area for txtln in unique_txtlns])
    if total_area <= 0:
        return None

    total_logprobs = 0
    for txtln in unique_txtlns:
        total_logprobs += np.log(txtln.prob) * txtln.area
    total_logprobs /= total_area

    font_size = int(min([txtln.font_size for txtln in unique_txtlns]))
    angle = np.rad2deg(np.mean([txtln.angle for txtln in unique_txtlns])) - 90
    original_angles_deg = [np.rad2deg(txtln.angle) for txtln in unique_txtlns]
    has_near_90_degree = any(abs(orig_angle - 90.0) <= 1.0 for orig_angle in original_angles_deg)
    if has_near_90_degree or abs(angle) < 3:
        angle = 0

    lines = [txtln.pts for txtln in unique_txtlns]
    texts = [txtln.text for txtln in unique_txtlns]
    stroke_width = 0.07
    line_spacing = 1.0
    letter_spacing = 1.0
    if config and hasattr(config, 'render'):
        render_cfg = config.render
        stroke_width_val = getattr(render_cfg, 'stroke_width', None)
        if stroke_width_val is not None:
            stroke_width = stroke_width_val
        line_spacing_val = getattr(render_cfg, 'line_spacing', None)
        if line_spacing_val is not None:
            line_spacing = float(line_spacing_val)
        letter_spacing_val = getattr(render_cfg, 'letter_spacing', None)
        if letter_spacing_val is not None:
            letter_spacing = float(letter_spacing_val)

    det_label = _resolve_block_det_label(unique_txtlns)
    detected_direction = (_group_direction(unique_txtlns) if len(unique_txtlns) > 1
                          else getattr(unique_txtlns[0], 'detected_direction', None))
    return TextBlock(
        lines,
        texts,
        font_size=font_size,
        angle=angle,
        prob=np.exp(total_logprobs),
        fg_color=fg_color,
        bg_color=bg_color,
        line_spacing=line_spacing,
        letter_spacing=letter_spacing,
        default_stroke_width=stroke_width,
        det_label=det_label,
        detected_direction=detected_direction,
    )

def _filter_model_assisted_small_font_payload(txtlns: List[Quadrilateral]) -> List[Quadrilateral]:
    if len(txtlns) <= 1:
        return txtlns

    font_sizes = [float(txtln.font_size) for txtln in txtlns]
    max_font_size = max(font_sizes, default=0.0)
    if max_font_size <= 0:
        return txtlns

    min_font_size = max_font_size * MODEL_ASSISTED_MIN_FONT_SIZE_RATIO
    # Keep the special pre-merge no more permissive than the normal 2x font-size tolerance.
    return [
        txtln
        for txtln, font_size in zip(txtlns, font_sizes)
        if font_size >= min_font_size
    ]

def _is_fully_wrapped(inner: Quadrilateral, outer: Quadrilateral, eps: float = 1.0) -> bool:
    inner_x1, inner_y1 = np.min(inner.pts[:, 0]), np.min(inner.pts[:, 1])
    inner_x2, inner_y2 = np.max(inner.pts[:, 0]), np.max(inner.pts[:, 1])
    outer_x1, outer_y1 = np.min(outer.pts[:, 0]), np.min(outer.pts[:, 1])
    outer_x2, outer_y2 = np.max(outer.pts[:, 0]), np.max(outer.pts[:, 1])
    return (
        inner_x1 >= outer_x1 - eps and
        inner_y1 >= outer_y1 - eps and
        inner_x2 <= outer_x2 + eps and
        inner_y2 <= outer_y2 + eps
    )

def _wrapped_cover_ratio(inner: Quadrilateral, outer: Quadrilateral, eps: float = 1.0) -> float:
    inner_x1, inner_y1 = np.min(inner.pts[:, 0]), np.min(inner.pts[:, 1])
    inner_x2, inner_y2 = np.max(inner.pts[:, 0]), np.max(inner.pts[:, 1])
    outer_x1, outer_y1 = np.min(outer.pts[:, 0]), np.min(outer.pts[:, 1])
    outer_x2, outer_y2 = np.max(outer.pts[:, 0]), np.max(outer.pts[:, 1])

    inner_w = max(0.0, inner_x2 - inner_x1)
    inner_h = max(0.0, inner_y2 - inner_y1)
    inner_area = inner_w * inner_h
    if inner_area <= 0:
        return 0.0

    inter_x1 = max(inner_x1, outer_x1 - eps)
    inter_y1 = max(inner_y1, outer_y1 - eps)
    inter_x2 = min(inner_x2, outer_x2 + eps)
    inter_y2 = min(inner_y2, outer_y2 + eps)
    inter_w = max(0.0, inter_x2 - inter_x1)
    inter_h = max(0.0, inter_y2 - inter_y1)
    return (inter_w * inter_h) / inner_area

def _is_special_wrap_related(
    inner: Quadrilateral,
    outer: Quadrilateral,
    outer_label: Optional[str],
    eps: float = 1.0,
    other_cover_threshold: float = 0.9,
) -> bool:
    if _is_fully_wrapped(inner, outer, eps):
        return True
    if outer_label in WRAP_ONLY_LABELS:
        return _wrapped_cover_ratio(inner, outer, eps) > other_cover_threshold
    return False

def _aabb_bounds(txtln: Quadrilateral) -> Tuple[float, float, float, float]:
    x1, y1 = np.min(txtln.pts[:, 0]), np.min(txtln.pts[:, 1])
    x2, y2 = np.max(txtln.pts[:, 0]), np.max(txtln.pts[:, 1])
    return float(x1), float(y1), float(x2), float(y2)

def _aabb_area(txtln: Quadrilateral) -> float:
    x1, y1, x2, y2 = _aabb_bounds(txtln)
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)

def _required_uniform_shrink_scale(inner: Quadrilateral, outer: Quadrilateral, eps: float = 1.0) -> float:
    """
    返回 outer 围绕中心等比例缩小时，仍能包裹 inner 所需的最小 scale（越小越“抗缩”）。
    若 outer 退化（宽/高为 0），返回 inf。
    """
    inner_x1, inner_y1, inner_x2, inner_y2 = _aabb_bounds(inner)
    outer_x1, outer_y1, outer_x2, outer_y2 = _aabb_bounds(outer)

    cx = (outer_x1 + outer_x2) / 2.0
    cy = (outer_y1 + outer_y2) / 2.0
    half_w = (outer_x2 - outer_x1) / 2.0
    half_h = (outer_y2 - outer_y1) / 2.0
    if half_w <= 0 or half_h <= 0:
        return float('inf')

    need_left = (cx - inner_x1 - eps) / half_w
    need_right = (inner_x2 - cx - eps) / half_w
    need_top = (cy - inner_y1 - eps) / half_h
    need_bottom = (inner_y2 - cy - eps) / half_h

    return max(0.0, need_left, need_right, need_top, need_bottom)


def _stacked_rows(first: Quadrilateral, second: Quadrilateral, gamma: float, *, shared_wrapper: bool = False) -> bool:
    """Use the same center spacing limit as the two-line geometric split."""
    # Let ordinary rows in the same bubble reach the geometric merge's 2x
    # font-size check. Keep the tighter limit for ambiguous glyphs and loose rows.
    height_ratio = ROW_HEIGHT_RATIO
    if shared_wrapper and not is_compact_textline(first) and not is_compact_textline(second):
        height_ratio = 1 / MODEL_ASSISTED_MIN_FONT_SIZE_RATIO
    distance = horizontal_row_distance(first, second, max_height_ratio=height_ratio)
    return distance is not None and distance < (1 + gamma) * max(first.oriented_size[1], second.oriented_size[1])


def _column_gap(token: Quadrilateral, column: Quadrilateral) -> Optional[float]:
    """A neighboring column must overlap the glyph and be within one character width."""
    x1, y1, x2, y2 = token.xyxy
    left, top, right, bottom = column.xyxy
    overlap = min(bottom, y2) - max(top, y1)
    gap = max(left - x2, x1 - right)
    if (overlap >= ROW_MIN_OVERLAP * (y2 - y1) and 0 <= gap <= column.font_size
            and token.font_size >= MODEL_ASSISTED_MIN_FONT_SIZE_RATIO * column.font_size):
        return float(gap)
    return None


def _explicit_vertical(line: Quadrilateral) -> bool:
    return line.explicit_direction == 'v' or getattr(line, 'detected_direction', None) == 'v'


def _resolve_short_rows(lines: List[Quadrilateral], gamma: float) -> List[Quadrilateral]:
    """Resolve ambiguous OCR crops locally, without changing the detector's boxes."""
    payload = {i: line for i, line in enumerate(lines) if _get_det_label(line) not in ('other', 'onomatopoeia')
               and not getattr(line, 'is_block_box', False)}
    rows = [line for line in payload.values() if line.direction == 'h' and not _explicit_vertical(line)
            and line.aspect_ratio >= TEXTLINE_ASPECT]
    columns = [line for line in payload.values() if line.direction == 'v' and line.explicit_direction != 'h'
               and line.aspect_ratio <= 1 / TEXTLINE_ASPECT]
    resolved = list(lines)
    for index, line in payload.items():
        if _explicit_vertical(line):
            if line.direction == 'v':
                continue
            direction = 'v'
        elif line.direction == 'v':
            if (line.text or '').strip() not in SINGLE_LETTER_WORDS:
                continue
            if any(_column_gap(line, column) is not None for column in columns):
                # A horizontal OCR majority must not change the distance axis
                # for a glyph that belongs to the neighboring vertical column.
                if line.explicit_direction or line.ocr_direction != 'h':
                    continue
                direction = 'v'
            elif any(_stacked_rows(line, row, gamma) for row in rows):
                direction = 'h'
            else:
                continue
        else:
            if not is_compact_textline(line):
                continue
            if line.assigned_direction != 'v' and (
                not any(_column_gap(line, column) is not None for column in columns)
                or any(row is not line and _stacked_rows(line, row, gamma) for row in rows)
            ):
                continue
            direction = 'v'
        token = copy(line)
        token.direction = token.assigned_direction = token.detected_direction = direction
        if direction == 'h':
            token.font_size = line.oriented_size[1]
        resolved[index] = token
    return resolved


def _horizontal_wrap_groups(
    lines: List[Quadrilateral], helpers: List[Quadrilateral], gamma: float,
) -> Iterator[List[int]]:
    """Keep one common wrapper per contiguous run, even when a nested box covers a subset.

    A clipped edge can borrow a fully wrapped neighbor's owner, but cannot relay it
    to more clipped rows. A wide horizontal anchor disambiguates short CJK columns.
    """
    owners = {}
    for index, row in enumerate(lines):
        if row.direction != 'h' or _explicit_vertical(row) or getattr(row, 'is_block_box', False):
            continue
        if _get_det_label(row) not in WRAPPED_TEXT_LABELS:
            continue
        owners[index] = {helper for helper in helpers if _is_special_wrap_related(row, helper, 'other')}

    stacks = nx.Graph()
    stacks.add_nodes_from(owners)
    for first, second in itertools.combinations(owners, 2):
        shared_wrapper = not owners[first].isdisjoint(owners[second])
        if _stacked_rows(lines[first], lines[second], gamma, shared_wrapper=shared_wrapper):
            stacks.add_edge(first, second)

    for indices in nx.connected_components(stacks):
        if len(indices) == 1 and all(is_compact_textline(lines[i]) for i in indices):
            continue
        run = []
        common = set()
        normal = _row_normal([lines[index] for index in indices])
        for index in sorted(indices, key=lambda idx: lines[idx].centroid @ normal):
            eligible = owners[index] or {
                helper for neighbor in stacks[index] for helper in owners[neighbor]
                if _wrapped_cover_ratio(lines[index], helper) >= CLIPPED_ROW_MIN_COVER
            }
            shared = common & eligible
            if run and not shared:
                yield run
                run = []
            if eligible:
                common = shared if run else eligible
                run.append(index)
        if run:
            yield run


def _interleaved_columns(
    lines: List[Quadrilateral], helpers: List[Quadrilateral], consumed: Set[int],
) -> Iterator[List[int]]:
    """Only bypass caption priority when it would skip a column inside a vertical stack."""
    columns = [
        index for index, line in enumerate(lines)
        if index not in consumed and line.direction == 'v' and not getattr(line, 'is_block_box', False)
        and _get_det_label(line) in WRAPPED_TEXT_LABELS
    ]
    page_labels = {_get_det_label(lines[index]) for index in columns}
    if not (page_labels & GROUP_STRIP_LABELS and page_labels & GROUP_BUBBLE_LABELS):
        return
    candidates = [lines[index] for index in columns] + helpers
    for group in _group_by_full_wrap(candidates):
        if not any(index >= len(columns) for index in group):
            continue
        indices = [columns[index] for index in group if index < len(columns)]
        payload = set(_filter_model_assisted_small_font_payload([lines[index] for index in indices]))
        indices = [index for index in indices if lines[index] in payload]
        if len(indices) < 3 or not any(_get_det_label(lines[index]) in GROUP_STRIP_LABELS for index in indices):
            continue
        if max(lines[index].xyxy[1] for index in indices) >= min(lines[index].xyxy[3] for index in indices):
            continue
        indices.sort(key=lambda index: lines[index].centroid[0])
        labels = [_get_det_label(lines[index]) for index in indices]
        known = [label in GROUP_BUBBLE_LABELS for label in labels if label is not None]
        if sum(left != right for left, right in itertools.pairwise(known)) > 1:
            yield indices
        else:
            # Caption priority must not claim an unlabeled column flanked by dialogue.
            dialogue = [i for i, label in enumerate(labels) if label in GROUP_BUBBLE_LABELS]
            if dialogue and None in labels[dialogue[0]:dialogue[-1]]:
                yield indices[dialogue[0]:dialogue[-1] + 1]


def _group_by_full_wrap(candidates: List[Quadrilateral], wrap_eps: float = 1.0) -> List[Set[int]]:
    """
    使用“完全包裹”关系分组：只有存在 A 包裹 B 或 B 包裹 A 才连接。
    对同一个非 other 框，如果被多个 other 包裹，只保留一个 other 连接：
    以“outer 等比例缩小时仍可包裹 inner 的最小所需 scale”作为主判据（越小越优）。
    这样可避免 one-to-many 的 other 占用把多个 other 粘成同一连通组。
    其中 other 作为包裹辅助框时，允许对 inner 的 AABB 覆盖率 > 90%。
    """
    node_count = len(candidates)
    labels = [_get_det_label(txtln) for txtln in candidates]
    edge_set = set()
    for i, j in itertools.combinations(range(len(candidates)), 2):
        if labels[i] in WRAP_ONLY_LABELS and labels[j] in WRAP_ONLY_LABELS:
            # 包裹辅助框之间不互相连边，避免 helper 之间形成无意义连通桥。
            continue
        if (
            _is_special_wrap_related(candidates[i], candidates[j], labels[j], wrap_eps)
            or _is_special_wrap_related(candidates[j], candidates[i], labels[i], wrap_eps)
        ):
            edge_set.add((i, j))

    # 同一 inner 被多个 other 包裹时，裁剪为“单一 other 归属”
    for inner_idx, inner_txtln in enumerate(candidates):
        if labels[inner_idx] in WRAP_ONLY_LABELS:
            continue

        wrapped_by_other = []
        for other_idx, other_txtln in enumerate(candidates):
            if inner_idx == other_idx:
                continue
            if labels[other_idx] not in WRAP_ONLY_LABELS:
                continue
            if not _is_special_wrap_related(inner_txtln, other_txtln, labels[other_idx], wrap_eps):
                continue

            min_scale = _required_uniform_shrink_scale(inner_txtln, other_txtln, eps=wrap_eps)
            other_area = _aabb_area(other_txtln)
            wrapped_by_other.append((min_scale, other_area, other_idx))

        if len(wrapped_by_other) <= 1:
            continue

        wrapped_by_other.sort(key=lambda x: (x[0], x[1], x[2]))
        for _, _, other_idx in wrapped_by_other[1:]:
            edge = (min(inner_idx, other_idx), max(inner_idx, other_idx))
            edge_set.discard(edge)

    G = nx.Graph()
    G.add_nodes_from(range(node_count))
    G.add_edges_from(edge_set)
    return list(nx.algorithms.components.connected_components(G))

def _group_direction(lines: List[Quadrilateral]) -> str:
    """Use the reading-order vote for rendering too. Break ties by elongation."""
    votes = Counter(line.direction for line in lines).most_common(2)
    if len(votes) == 1 or votes[0][1] > votes[1][1]:
        return votes[0][0]
    return max(lines, key=lambda line: max(line.oriented_size) / min(line.oriented_size)
               if min(line.oriented_size) > 0 else 0).direction


def _row_normal(lines: List[Quadrilateral]) -> np.ndarray:
    angle = np.mean([line.angle for line in lines])
    return np.array([np.cos(angle), np.sin(angle)])


def _sort_group_textlines(txtlns: List[Quadrilateral]) -> List[Quadrilateral]:
    if len(txtlns) <= 1:
        return txtlns
    if _group_direction(txtlns) == 'v':
        return sorted(txtlns, key=lambda line: -line.centroid[0])
    normal = _row_normal(txtlns)
    return sorted(txtlns, key=lambda line: line.centroid @ normal)


def _line_distance(first: Quadrilateral, second: Quadrilateral) -> float:
    if first.direction == second.direction == 'h':
        distance = horizontal_row_distance(first, second)
        if distance is not None:
            return distance
    elif first.direction == second.direction == 'v' and max(first.aspect_ratio, second.aspect_ratio) >= 1:
        token, column = sorted((first, second), key=lambda line: -line.aspect_ratio)
        gap = _column_gap(token, column)
        if gap is not None:
            # A two-digit inset occupies one slot in the column, not two font sizes.
            return gap + max(token.font_size, column.font_size)
    return first.distance(second)


def split_text_region(
        bboxes: List[Quadrilateral],
        connected_region_indices: Set[int],
        width,
        height,
        gamma = DEFAULT_MERGE_GAMMA,
        sigma = 2.5,
        debug = False
    ) -> List[Set[int]]:

    connected_region_indices = list(connected_region_indices)

    # case 1
    if len(connected_region_indices) == 1:
        return [set(connected_region_indices)]

    # case 2
    if len(connected_region_indices) == 2:
        fs1 = bboxes[connected_region_indices[0]].font_size
        fs2 = bboxes[connected_region_indices[1]].font_size
        fs = max(fs1, fs2)

        dist = _line_distance(bboxes[connected_region_indices[0]], bboxes[connected_region_indices[1]])
        angle_diff = abs(bboxes[connected_region_indices[0]].angle - bboxes[connected_region_indices[1]].angle)

        if dist < (1 + gamma) * fs and angle_diff < ROW_ANGLE_TOLERANCE:
            return [set(connected_region_indices)]
        else:
            return [set([connected_region_indices[0]]), set([connected_region_indices[1]])]

    # case 3
    G = nx.Graph()
    for idx in connected_region_indices:
        G.add_node(idx)
    for (u, v) in itertools.combinations(connected_region_indices, 2):
        dist = _line_distance(bboxes[u], bboxes[v])
        G.add_edge(u, v, weight=dist)

    # Get distances from neighbouring bboxes
    edges = nx.algorithms.tree.minimum_spanning_edges(G, algorithm='kruskal', data=True)
    edges = sorted(edges, key=lambda a: a[2]['weight'], reverse=True)
    distances_sorted = [a[2]['weight'] for a in edges]
    fontsize = np.mean([bboxes[idx].font_size for idx in connected_region_indices])
    distances_std = np.std(distances_sorted)
    distances_mean = np.mean(distances_sorted)
    std_threshold = max(0.3 * fontsize + 5, 5)

    b1, b2 = bboxes[edges[0][0]], bboxes[edges[0][1]]
    max_poly_distance = Polygon(b1.pts).distance(Polygon(b2.pts))
    max_centroid_alignment = min(abs(b1.centroid[0] - b2.centroid[0]), abs(b1.centroid[1] - b2.centroid[1]))

    if (distances_sorted[0] <= distances_mean + distances_std * sigma \
            or distances_sorted[0] <= fontsize * (1 + gamma)) \
            and (distances_std < std_threshold \
            or max_poly_distance == 0 and max_centroid_alignment < 5):
        return [set(connected_region_indices)]
    else:
        # (split_u, split_v, _) = edges[0]
        # print(f'split between "{bboxes[split_u].pts}", "{bboxes[split_v].pts}"')
        G = nx.Graph()
        for idx in connected_region_indices:
            G.add_node(idx)
        # Split out the most deviating bbox
        for edge in edges[1:]:
            G.add_edge(edge[0], edge[1])
        ans = []
        for node_set in nx.algorithms.components.connected_components(G):
            ans.extend(split_text_region(bboxes, node_set, width, height, gamma, sigma, debug))
        return ans

# def get_mini_boxes(contour):
#     bounding_box = cv2.minAreaRect(contour)
#     points = sorted(list(cv2.boxPoints(bounding_box)), key=lambda x: x[0])

#     index_1, index_2, index_3, index_4 = 0, 1, 2, 3
#     if points[1][1] > points[0][1]:
#         index_1 = 0
#         index_4 = 1
#     else:
#         index_1 = 1
#         index_4 = 0
#     if points[3][1] > points[2][1]:
#         index_2 = 2
#         index_3 = 3
#     else:
#         index_2 = 3
#         index_3 = 2

#     box = [points[index_1], points[index_2], points[index_3], points[index_4]]
#     box = np.array(box)
#     startidx = box.sum(axis=1).argmin()
#     box = np.roll(box, 4 - startidx, 0)
#     box = np.array(box)
#     return box

def merge_bboxes_text_region(
    bboxes: List[Quadrilateral],
    width,
    height,
    debug=False,
    edge_ratio_threshold=0.0,
    config=None,
    gamma: Optional[float] = None,
    sigma: Optional[float] = None,
):
    ocr_cfg = getattr(config, 'ocr', None) if config is not None else None
    if gamma is None:
        cfg_gamma = getattr(ocr_cfg, 'merge_gamma', None) if ocr_cfg is not None else None
        gamma = DEFAULT_MERGE_GAMMA if cfg_gamma is None else float(cfg_gamma)
    else:
        gamma = float(gamma)

    if sigma is None:
        cfg_sigma = getattr(ocr_cfg, 'merge_sigma', None) if ocr_cfg is not None else None
        sigma = 2.5 if cfg_sigma is None else float(cfg_sigma)
    else:
        sigma = float(sigma)
    # step 0: merge quadrilaterals that belong to the same textline
    # u = 0
    # removed_counter = 0
    # while u < len(bboxes) - 1 - removed_counter:
    #     v = u
    #     while v < len(bboxes) - removed_counter:
    #         if quadrilateral_can_merge_region(bboxes[u], bboxes[v], aspect_ratio_tol=1.1, font_size_ratio_tol=1,
    #                                         char_gap_tolerance=1, char_gap_tolerance2=3, discard_connection_gap=0) \
    #            and abs(bboxes[u].centroid[0] - bboxes[v].centroid[0]) < 5 or abs(bboxes[u].centroid[1] - bboxes[v].centroid[1]) < 5:
    #                 bboxes[u] = merge_quadrilaterals(bboxes[u], bboxes[v])
    #                 removed_counter += 1
    #                 bboxes.pop(v)
    #         else:
    #             v += 1
    #     u += 1

    # step 1: divide into multiple text region candidates
    bboxes = _resolve_short_rows(bboxes, gamma)
    G = nx.Graph()
    for i, box in enumerate(bboxes):
        G.add_node(i, box=box)

    # 记录边缘距离
    edge_distances = {}
    edge_count = 0
    for ((u, ubox), (v, vbox)) in itertools.combinations(enumerate(bboxes), 2):
        if ubox.direction != vbox.direction:
            row = ubox if ubox.direction == 'h' else vbox
            if not is_compact_textline(row) or row.aspect_ratio >= TEXTLINE_ASPECT:
                continue
        horizontal = ubox.direction == vbox.direction == 'h'
        if horizontal and min(ubox.aspect_ratio, vbox.aspect_ratio) < 1:
            can_merge = _stacked_rows(ubox, vbox, gamma)
        elif ubox.direction == vbox.direction == 'v' and max(ubox.aspect_ratio, vbox.aspect_ratio) >= 1:
            # Compare a locally resolved wide glyph with its column before the
            # generic aspect-ratio veto can reject the original crop shape.
            token, column = sorted((ubox, vbox), key=lambda line: -line.aspect_ratio)
            can_merge = _column_gap(token, column) is not None
        else:
            can_merge = quadrilateral_can_merge_region(
                ubox, vbox, aspect_ratio_tol=1.3, font_size_ratio_tol=2,
                char_gap_tolerance=1, char_gap_tolerance2=3, debug=debug,
            )
            if (not can_merge and horizontal and min(ubox.aspect_ratio, vbox.aspect_ratio) >= TEXTLINE_ASPECT
                    and _get_det_label(ubox) != 'onomatopoeia' and _get_det_label(vbox) != 'onomatopoeia'):
                can_merge = _stacked_rows(ubox, vbox, gamma)
        if can_merge:
            # 计算边缘距离
            poly_dist = ubox.poly_distance(vbox)
            G.add_edge(u, v, distance=poly_dist)
            edge_distances[(u, v)] = poly_dist
            edge_count += 1

    # step 1.5: 边缘距离比例检测 - 断开距离差异过大的连接
    if edge_ratio_threshold > 0 and len(bboxes) > 2:
        edges_to_remove = []
        for node in G.nodes():
            neighbors = list(G.neighbors(node))
            if len(neighbors) >= 2:
                # 获取该节点到所有邻居的距离
                neighbor_distances = []
                for neighbor in neighbors:
                    edge = (min(node, neighbor), max(node, neighbor))
                    dist = edge_distances.get(edge, 0)
                    neighbor_distances.append((neighbor, dist))

                # 按距离排序
                neighbor_distances.sort(key=lambda x: x[1])

                # 检查最小距离和其他距离的比例
                min_dist = neighbor_distances[0][1]
                if min_dist > 0:  # 避免除以0
                    for neighbor, dist in neighbor_distances[1:]:
                        ratio = dist / min_dist
                        if ratio > edge_ratio_threshold:
                            edge_to_remove = (min(node, neighbor), max(node, neighbor))
                            if edge_to_remove not in edges_to_remove:
                                edges_to_remove.append(edge_to_remove)

        # 移除边
        for edge in edges_to_remove:
            if G.has_edge(edge[0], edge[1]):
                G.remove_edge(edge[0], edge[1])

    # step 2: postprocess - further split each region
    region_indices: List[Set[int]] = []
    connected_components = list(nx.algorithms.components.connected_components(G))

    for node_set in connected_components:
        split_result = split_text_region(
            bboxes,
            node_set,
            width,
            height,
            gamma=gamma,
            sigma=sigma,
            debug=debug,
        )
        region_indices.extend(split_result)

    # step 3: return regions
    for node_set in region_indices:
    # for node_set in nx.algorithms.components.connected_components(G):
        nodes = list(node_set)
        txtlns: List[Quadrilateral] = np.array(bboxes)[nodes]

        # calculate average fg and bg color
        fg_r = round(np.mean([box.fg_r for box in txtlns]))
        fg_g = round(np.mean([box.fg_g for box in txtlns]))
        fg_b = round(np.mean([box.fg_b for box in txtlns]))
        bg_r = round(np.mean([box.bg_r for box in txtlns]))
        bg_g = round(np.mean([box.bg_g for box in txtlns]))
        bg_b = round(np.mean([box.bg_b for box in txtlns]))

        txtlns = np.array(_sort_group_textlines(list(txtlns)))

        # yield overall bbox and sorted indices
        yield txtlns, (fg_r, fg_g, fg_b), (bg_r, bg_g, bg_b)

def _is_cjk_ideograph_or_kana(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3040 <= code <= 0x30FF  # Hiragana & Katakana
        or 0x3400 <= code <= 0x4DBF  # CJK Extension A
        or 0x4E00 <= code <= 0x9FFF  # CJK Unified Ideographs
    )


def _is_single_char_square_cjk_region(region: TextBlock) -> bool:
    lines = getattr(region, 'lines', None)
    if lines is None or len(lines) != 1:
        return False
    raw_dir = getattr(region, '_direction', 'auto')
    raw_dir_val = raw_dir.value if hasattr(raw_dir, 'value') else raw_dir
    if isinstance(raw_dir_val, str) and raw_dir_val.strip().lower() not in ('', 'auto'):
        return False
    text_clean = "".join(ch for ch in (getattr(region, 'text', '') or '').strip() if not ch.isspace())
    if len(text_clean) != 1 or not _is_cjk_ideograph_or_kana(text_clean):
        return False
    pts = np.asarray(lines[0], dtype=np.float32).reshape(-1, 2)
    if pts.shape[0] < 3:
        return False
    bw = float(pts[:, 0].max() - pts[:, 0].min())
    bh = float(pts[:, 1].max() - pts[:, 1].min())
    if bw <= 0.0 or bh <= 0.0:
        return False
    ratio = bh / bw
    return 0.85 <= ratio <= 1.15


def _align_single_char_square_regions_with_page_direction(
    text_regions: List[TextBlock],
    config,
) -> None:
    """Align near-square single-char CJK boxes with a clearly vertical-majority page."""
    if len(text_regions) < 3:
        return
    render_cfg = getattr(config, 'render', None) if config is not None else None
    forced_dir = getattr(render_cfg, 'direction', 'auto') if render_cfg is not None else 'auto'
    forced_dir_val = forced_dir.value if hasattr(forced_dir, 'value') else forced_dir
    if isinstance(forced_dir_val, str) and forced_dir_val.strip().lower() not in ('', 'auto'):
        return

    candidates: List[TextBlock] = []
    v_count = 0
    h_count = 0
    for region in text_regions:
        if _is_single_char_square_cjk_region(region):
            if region.direction == 'h':
                candidates.append(region)
            continue
        rdir = region.direction
        if rdir == 'v':
            v_count += 1
        elif rdir == 'h':
            h_count += 1

    if not candidates:
        return
    total_decided = v_count + h_count
    if v_count < 2 or total_decided == 0 or (v_count / total_decided) < 0.75:
        return

    for region in candidates:
        region.detected_direction = 'v'
        logger.debug(
            f"[Direction Align] Single-char square region '{(region.text or '').strip()}' "
            f"aligned h -> v (page v={v_count}, h={h_count})"
        )


async def dispatch(
    textlines: List[Quadrilateral],
    width: int,
    height: int,
    config,
    verbose: bool = False,
    model_assisted_other_textlines: Optional[List[Quadrilateral]] = None
) -> List[TextBlock]:
    # 启用调试模式 (临时)
    debug = verbose
    ocr_cfg = getattr(config, 'ocr', None) if config is not None else None
    # 获取合并容忍度与边缘距离比例阈值
    merge_gamma = getattr(ocr_cfg, 'merge_gamma', None) if ocr_cfg is not None else None
    merge_sigma = getattr(ocr_cfg, 'merge_sigma', None) if ocr_cfg is not None else None
    edge_ratio_threshold = getattr(ocr_cfg, 'merge_edge_ratio_threshold', 0.0) if ocr_cfg is not None else 0.0
    enable_model_assisted_merge = bool(getattr(ocr_cfg, 'merge_special_require_full_wrap', True)) if ocr_cfg is not None else True
    text_regions: List[TextBlock] = []
    if merge_gamma is None:
        merge_gamma = DEFAULT_MERGE_GAMMA
    main_textlines = [line for line in textlines if line.font_size > 0 and line.area > 0]
    if enable_model_assisted_merge:
        main_textlines = _resolve_short_rows(main_textlines, merge_gamma)
    auxiliary_other_textlines = list(model_assisted_other_textlines or [])

    # 先做标签预合并（已合并的框不再参与后续原始合并）
    id_to_idx = {id(txtln): i for i, txtln in enumerate(main_textlines)}
    consumed_indices = set()

    def _run_special_stage(target_labels: Set[str]) -> None:
        candidate_indices = []
        has_target_label = False

        for i, txtln in enumerate(main_textlines):
            if i in consumed_indices or getattr(txtln, 'is_block_box', False):
                continue
            det_label = _get_det_label(txtln)
            if det_label in target_labels:
                has_target_label = True
                candidate_indices.append(i)
            elif det_label == 'other':
                # other 作为“完全包裹关系”的桥接框参与特殊分组
                candidate_indices.append(i)
            elif det_label is None:
                # 无标签与目标标签同级参与
                candidate_indices.append(i)

        if not has_target_label or not candidate_indices:
            return

        candidates = [main_textlines[i] for i in candidate_indices]
        # other 仅作为辅助包裹关系输入，不进入主输入序列
        if auxiliary_other_textlines:
            candidates.extend(auxiliary_other_textlines)
        candidate_groups = _group_by_full_wrap(candidates, wrap_eps=1.0)
        for node_set in candidate_groups:
            # 特殊预合并严格要求完全包裹关系，单框不算“合并”
            if len(node_set) < 2:
                continue

            group_txtlns = [candidates[i] for i in node_set]
            group_txtlns = _sort_group_textlines(group_txtlns)
            labels_in_region = set()
            for txtln in group_txtlns:
                lbl = _get_det_label(txtln)
                if lbl is not None:
                    labels_in_region.add(lbl)

            # 至少包含一个目标标签框才作为该组产物
            if not (labels_in_region & target_labels):
                continue

            # other 仅用于包裹关系辅助，不参与实际文本块几何合并
            payload_txtlns = []
            for txtln in group_txtlns:
                lbl = _get_det_label(txtln)
                if lbl in WRAP_ONLY_LABELS:
                    continue
                payload_txtlns.append(txtln)
            payload_txtlns = _sort_group_textlines(payload_txtlns)
            payload_txtlns = _filter_model_assisted_small_font_payload(payload_txtlns)
            if not payload_txtlns:
                # 仅有包裹辅助框时，不产出文本块；但会在 consumed 中移除，避免后续误合并
                for txtln in group_txtlns:
                    idx = id_to_idx.get(id(txtln))
                    if idx is not None and _get_det_label(txtln) in WRAP_ONLY_LABELS:
                        consumed_indices.add(idx)
                continue

            fg_r = round(np.mean([box.fg_r for box in payload_txtlns]))
            fg_g = round(np.mean([box.fg_g for box in payload_txtlns]))
            fg_b = round(np.mean([box.fg_b for box in payload_txtlns]))
            bg_r = round(np.mean([box.bg_r for box in payload_txtlns]))
            bg_g = round(np.mean([box.bg_g for box in payload_txtlns]))
            bg_b = round(np.mean([box.bg_b for box in payload_txtlns]))

            region = _build_text_block_from_txtlns(
                payload_txtlns,
                (fg_r, fg_g, fg_b),
                (bg_r, bg_g, bg_b),
                config
            )
            if region is not None:
                text_regions.append(region)
                payload_ids = {id(txtln) for txtln in payload_txtlns}
                for txtln in group_txtlns:
                    idx = id_to_idx.get(id(txtln))
                    if idx is not None and (
                        id(txtln) in payload_ids or _get_det_label(txtln) in WRAP_ONLY_LABELS
                    ):
                        consumed_indices.add(idx)

    def _merge_geometric(rows: List[Quadrilateral]) -> None:
        for txtlns, fg_color, bg_color in merge_bboxes_text_region(
            rows, width, height, debug=debug, edge_ratio_threshold=edge_ratio_threshold,
            config=config, gamma=merge_gamma, sigma=merge_sigma,
        ):
            region = _build_text_block_from_txtlns(list(txtlns), fg_color, bg_color, config)
            if region is not None:
                text_regions.append(region)

    if enable_model_assisted_merge:
        helpers = auxiliary_other_textlines + [line for line in main_textlines if _get_det_label(line) == 'other']
        if helpers:
            for indices in _horizontal_wrap_groups(main_textlines, helpers, merge_gamma):
                _merge_geometric([main_textlines[idx] for idx in indices])
                consumed_indices.update(indices)
            for indices in _interleaved_columns(main_textlines, helpers, consumed_indices):
                _merge_geometric([main_textlines[idx] for idx in indices])
                consumed_indices.update(indices)
        # changfangtiao 独立组优先
        _run_special_stage(GROUP_STRIP_LABELS)
        # balloon/qipao/other 组合并组
        _run_special_stage(GROUP_BUBBLE_LABELS)

    # 剩余框（或禁用模型辅助时的全部框）走原始合并算法；
    # 整块检测器（如 koharu_layout_highres）产出的 is_block_box 框本身已是独立文本块，
    # 直接 1 框 -> 1 TextBlock，避免相邻独立气泡被二次误合并。
    remaining_textlines = []
    for i, txtln in enumerate(main_textlines):
        if i in consumed_indices:
            continue
        lbl = _get_det_label(txtln)
        if lbl in WRAP_ONLY_LABELS:
            continue
        if getattr(txtln, 'is_block_box', False):
            region = _build_text_block_from_txtlns(
                [txtln],
                (int(txtln.fg_r), int(txtln.fg_g), int(txtln.fg_b)),
                (int(txtln.bg_r), int(txtln.bg_g), int(txtln.bg_b)),
                config,
            )
            if region is not None:
                region.is_block_box = True
                subs = getattr(txtln, 'sub_textlines', None) or []
                if len(subs) >= 2:
                    region.sub_lines = [
                        np.asarray(sq.pts, dtype=np.float64).tolist()
                        for sq in subs
                        if getattr(sq, 'pts', None) is not None
                    ]
                detected_dir = getattr(txtln, 'detected_direction', None)
                if detected_dir in ('h', 'v'):
                    region.detected_direction = detected_dir
                est_lines = getattr(txtln, 'estimated_line_count', None)
                proj_est = int(est_lines) if isinstance(est_lines, (int, float)) and int(est_lines) >= 1 else 1
                refined_lines, refined_fs = estimate_block_line_count_from_text_geometry(txtln, region, proj_est)
                region.estimated_line_count = int(refined_lines)
                if refined_fs is not None and refined_fs > 0:
                    region.font_size = int(refined_fs)
                text_regions.append(region)
            continue
        remaining_textlines.append(txtln)
    if remaining_textlines:
        _merge_geometric(remaining_textlines)

    _align_single_char_square_regions_with_page_direction(text_regions, config)
    return text_regions
