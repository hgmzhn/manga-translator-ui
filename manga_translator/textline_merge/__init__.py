import itertools
import math
import unicodedata
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple

import networkx as nx
import numpy as np
from shapely.geometry import Polygon

from ..utils import Quadrilateral, TextBlock, quadrilateral_can_merge_region
from ..utils.generic import is_single_char_stacked_with_horizontal
from ..utils.log import get_logger

logger = get_logger('textline_merge')

GROUP_BUBBLE_LABELS = {'balloon', 'qipao', 'other'}
GROUP_STRIP_LABELS = {'changfangtiao'}
WRAP_ONLY_LABELS = {'other'}
MODEL_ASSISTED_MIN_FONT_SIZE_RATIO = 0.5
MODEL_ASSISTED_PARTIAL_WRAP_MIN_COVER = 0.3
MODEL_ASSISTED_PARTIAL_WRAP_MIN_AXIS_OVERLAP = 0.3
MODEL_ASSISTED_LARGE_GAP_RATIO = 1.8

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


def _build_text_block_from_txtlns(
    txtlns: List[Quadrilateral],
    fg_color: Tuple[int, int, int],
    bg_color: Tuple[int, int, int],
    config,
    detected_direction: Optional[str] = None,
) -> Optional[TextBlock]:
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

    font_size = int(min([_effective_payload_font_size(txtln, unique_txtlns) for txtln in unique_txtlns]))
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

def _effective_payload_font_size(txtln: Quadrilateral, txtlns: List[Quadrilateral]) -> float:
    base_fs = float(txtln.font_size)
    if txtln.direction == 'v' and len(txtlns) >= 2 and any(
        other is not txtln and is_single_char_stacked_with_horizontal(txtln, other)
        for other in txtlns
    ):
        return max(base_fs, float(txtln.aabb.h))
    return base_fs


def _filter_model_assisted_small_font_payload(txtlns: List[Quadrilateral]) -> List[Quadrilateral]:
    if len(txtlns) <= 1:
        return txtlns

    font_sizes = [_effective_payload_font_size(txtln, txtlns) for txtln in txtlns]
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

def _resolve_group_majority_direction(
    txtlns: List[Quadrilateral],
    min_height_ratio: float = 0.65,
    max_height_ratio: float = 1.35,
    max_y_gap_ratio: float = 0.65,
) -> str:
    if not txtlns:
        return 'h'
    dirs = []
    for box in txtlns:
        if box.direction == 'v' and len(txtlns) >= 2 and any(
            other is not box
            and is_single_char_stacked_with_horizontal(
                box,
                other,
                min_height_ratio=min_height_ratio,
                max_height_ratio=max_height_ratio,
                max_y_gap_ratio=max_y_gap_ratio,
            )
            for other in txtlns
        ):
            dirs.append('h')
        else:
            dirs.append(box.direction)
    majority_dir_top_2 = Counter(dirs).most_common(2)
    if len(majority_dir_top_2) == 1:
        return majority_dir_top_2[0][0]
    if majority_dir_top_2[0][1] == majority_dir_top_2[1][1]:
        max_aspect_ratio = -100.0
        majority_dir = majority_dir_top_2[0][0]
        for box in txtlns:
            ar = box.aspect_ratio
            if np.isfinite(ar) and ar > max_aspect_ratio:
                max_aspect_ratio = ar
                majority_dir = box.direction
            inv = 1.0 / ar if ar > 0 else float('inf')
            if np.isfinite(inv) and inv > max_aspect_ratio:
                max_aspect_ratio = inv
                majority_dir = box.direction
        return majority_dir
    return majority_dir_top_2[0][0]


def _resolve_horizontal_override_direction(txtlns: List[Quadrilateral]) -> Optional[str]:
    """仅当横排多字行合并了紧贴上/下方的单字符竖形框时显式返回 'h'，
    避免如 "I"(44x48)+"GO"(64x32) 因单字框面积更大被 TextBlock.direction 误判为 'v'，
    同时不干扰日漫竖排混合短框的原有最大面积方向判定。
    """
    if len(txtlns) < 2 or len({box.direction for box in txtlns}) <= 1:
        return None
    has_stacked_single_char = any(
        is_single_char_stacked_with_horizontal(
            a,
            b,
            min_height_ratio=0.55,
            max_height_ratio=1.65,
            max_y_gap_ratio=0.75,
        )
        for a, b in itertools.combinations(txtlns, 2)
    )
    if not has_stacked_single_char:
        return None
    majority_dir = _resolve_group_majority_direction(
        txtlns,
        min_height_ratio=0.55,
        max_height_ratio=1.65,
        max_y_gap_ratio=0.75,
    )
    return 'h' if majority_dir == 'h' else None


def _sort_group_textlines(txtlns: List[Quadrilateral]) -> List[Quadrilateral]:
    """
    对特殊预合并分组内文本线做稳定排序，避免 set 导致的随机顺序。
    规则与原合并流程保持一致：横排按 y 从上到下，竖排按 x 从右到左。
    """
    if len(txtlns) <= 1:
        return txtlns

    majority_dir = _resolve_group_majority_direction(txtlns)
    if majority_dir == 'h':
        return sorted(txtlns, key=lambda x: x.centroid[1])
    if majority_dir == 'v':
        return sorted(txtlns, key=lambda x: -x.centroid[0])
    return sorted(txtlns, key=lambda x: (x.centroid[1], x.centroid[0]))


def _union_aabb(txtlns: List[Quadrilateral]) -> Tuple[float, float, float, float]:
    bounds = [_aabb_bounds(t) for t in txtlns]
    return (
        min(b[0] for b in bounds),
        min(b[1] for b in bounds),
        max(b[2] for b in bounds),
        max(b[3] for b in bounds),
    )


def _aabb_overlap_over_box(box: Quadrilateral, region_bounds: Tuple[float, float, float, float]) -> float:
    bx1, by1, bx2, by2 = _aabb_bounds(box)
    box_area = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    if box_area <= 0.0:
        return 0.0
    rx1, ry1, rx2, ry2 = region_bounds
    iw = max(0.0, min(bx2, rx2) - max(bx1, rx1))
    ih = max(0.0, min(by2, ry2) - max(by1, ry1))
    return (iw * ih) / box_area


def _has_partial_wrap_cross_axis_overlap(
    cand: Quadrilateral,
    member: Quadrilateral,
    group_dir: str,
    min_ratio: float = MODEL_ASSISTED_PARTIAL_WRAP_MIN_AXIS_OVERLAP,
) -> bool:
    """边缘部分包裹恢复要求与邻行沿堆叠副轴有足够投影重叠（横排看 X、竖排看 Y），
    避免把对角相接的独立子气泡误吸入主气泡。
    """
    cx1, cy1, cx2, cy2 = _aabb_bounds(cand)
    mx1, my1, mx2, my2 = _aabb_bounds(member)
    if group_dir == 'h':
        min_w = min(cx2 - cx1, mx2 - mx1)
        if min_w <= 0.0:
            return False
        x_ov = max(0.0, min(cx2, mx2) - max(cx1, mx1))
        return (x_ov / min_w) >= min_ratio
    if group_dir == 'v':
        min_h = min(cy2 - cy1, my2 - my1)
        if min_h <= 0.0:
            return False
        y_ov = max(0.0, min(cy2, my2) - max(cy1, my1))
        return (y_ov / min_h) >= min_ratio
    return False


def _group_overlaps_excluded_wrapped_lines(
    payload_txtlns: List[Quadrilateral],
    group_others: List[Quadrilateral],
    excluded_txtlns: List[Quadrilateral],
    wrap_eps: float = 1.0,
) -> bool:
    """检查当前阶段生成的 payload 是否在物理空间上包住/交错穿过了同一 other 内被排除的文本行。"""
    if not payload_txtlns or not group_others or not excluded_txtlns:
        return False
    payload_bounds = _union_aabb(payload_txtlns)
    for other_box in group_others:
        for excluded in excluded_txtlns:
            if not _is_special_wrap_related(excluded, other_box, 'other', wrap_eps):
                continue
            if _aabb_overlap_over_box(excluded, payload_bounds) > 0.2:
                return True
    return False


def _split_special_group_by_large_gaps(
    payload_txtlns: List[Quadrilateral],
    gap_ratio_threshold: float = MODEL_ASSISTED_LARGE_GAP_RATIO,
) -> List[List[Quadrilateral]]:
    """当单个 other 误把双连气泡包在一起时，在沿堆叠轴的明显大空白断层处拆回独立子组。"""
    if len(payload_txtlns) <= 1:
        return [payload_txtlns]

    majority_dir = _resolve_group_majority_direction(payload_txtlns)
    if majority_dir == 'h':
        ordered = sorted(payload_txtlns, key=lambda t: (_aabb_bounds(t)[1], _aabb_bounds(t)[3]))
        intervals = [(_aabb_bounds(t)[1], _aabb_bounds(t)[3]) for t in ordered]
        line_sizes = [max(float(t.font_size), iv[1] - iv[0]) for t, iv in zip(ordered, intervals)]
    elif majority_dir == 'v':
        ordered = sorted(payload_txtlns, key=lambda t: (_aabb_bounds(t)[0], _aabb_bounds(t)[2]))
        intervals = [(_aabb_bounds(t)[0], _aabb_bounds(t)[2]) for t in ordered]
        line_sizes = [max(float(t.font_size), iv[1] - iv[0]) for t, iv in zip(ordered, intervals)]
    else:
        return [payload_txtlns]

    n = len(ordered)
    prefix_max_end = [0.0] * n
    prefix_max_end_size = [0.0] * n
    cur_max = -float('inf')
    cur_size = 0.0
    for idx in range(n):
        if intervals[idx][1] > cur_max:
            cur_max = intervals[idx][1]
            cur_size = line_sizes[idx]
        elif intervals[idx][1] == cur_max:
            cur_size = max(cur_size, line_sizes[idx])
        prefix_max_end[idx] = cur_max
        prefix_max_end_size[idx] = cur_size

    median_size = float(np.median(line_sizes)) if line_sizes else 0.0
    subgroups: List[List[Quadrilateral]] = []
    start = 0
    for idx in range(n - 1):
        blank_gap = intervals[idx + 1][0] - prefix_max_end[idx]
        ref_size = max(prefix_max_end_size[idx], line_sizes[idx + 1], median_size)
        if ref_size > 0.0 and blank_gap > gap_ratio_threshold * ref_size:
            subgroups.append(_sort_group_textlines(ordered[start:idx + 1]))
            start = idx + 1
    subgroups.append(_sort_group_textlines(ordered[start:]))
    return subgroups

def split_text_region(
        bboxes: List[Quadrilateral],
        connected_region_indices: Set[int],
        width,
        height,
        gamma = 0.8,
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

        dist = bboxes[connected_region_indices[0]].distance(bboxes[connected_region_indices[1]])
        angle_diff = abs(bboxes[connected_region_indices[0]].angle - bboxes[connected_region_indices[1]].angle)

        if dist < (1 + gamma) * fs and angle_diff < 0.2 * np.pi:
            return [set(connected_region_indices)]
        else:
            return [set([connected_region_indices[0]]), set([connected_region_indices[1]])]

    # case 3
    G = nx.Graph()
    for idx in connected_region_indices:
        G.add_node(idx)
    for (u, v) in itertools.combinations(connected_region_indices, 2):
        dist = bboxes[u].distance(bboxes[v])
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
        gamma = 0.8 if cfg_gamma is None else float(cfg_gamma)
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
    G = nx.Graph()
    for i, box in enumerate(bboxes):
        G.add_node(i, box=box)

    # 记录边缘距离
    edge_distances = {}
    edge_count = 0
    for ((u, ubox), (v, vbox)) in itertools.combinations(enumerate(bboxes), 2):
        # if quadrilateral_can_merge_region_coarse(ubox, vbox):
        can_merge = quadrilateral_can_merge_region(ubox, vbox, aspect_ratio_tol=1.3, font_size_ratio_tol=2,
                                          char_gap_tolerance=1, char_gap_tolerance2=3, debug=debug)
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

        # majority vote for direction
        majority_dir = _resolve_group_majority_direction(list(txtlns))

        # sort textlines
        if majority_dir == 'h':
            nodes = sorted(nodes, key=lambda x: bboxes[x].centroid[1])
        elif majority_dir == 'v':
            nodes = sorted(nodes, key=lambda x: -bboxes[x].centroid[0])
        txtlns = np.array(bboxes)[nodes]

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
    main_textlines = list(textlines)
    auxiliary_other_textlines = list(model_assisted_other_textlines or [])

    # 先做标签预合并（已合并的框不再参与后续原始合并）
    id_to_idx = {id(txtln): i for i, txtln in enumerate(main_textlines)}
    consumed_indices = set()
    skipped_other_ids: Set[int] = set()
    deferred_singleton_ids: Set[int] = set()

    def _run_special_stage(target_labels: Set[str]) -> None:
        candidate_indices = []
        excluded_main_txtlns = []
        has_target_label = False

        for i, txtln in enumerate(main_textlines):
            if i in consumed_indices:
                continue
            det_label = _get_det_label(txtln)
            if det_label == 'other' and id(txtln) in skipped_other_ids:
                continue
            if det_label in target_labels:
                has_target_label = True
                candidate_indices.append(i)
            elif det_label == 'other':
                # other 作为“完全包裹关系”的桥接框参与特殊分组
                candidate_indices.append(i)
            elif det_label is None:
                # 无标签与目标标签同级参与
                candidate_indices.append(i)
            else:
                excluded_main_txtlns.append(txtln)

        if not has_target_label or not candidate_indices:
            return

        candidates = [main_textlines[i] for i in candidate_indices]
        # other 仅作为辅助包裹关系输入，不进入主输入序列
        if auxiliary_other_textlines:
            candidates.extend(
                other_box
                for other_box in auxiliary_other_textlines
                if id(other_box) not in skipped_other_ids
            )
        candidate_groups = _group_by_full_wrap(candidates, wrap_eps=1.0)

        # 记录所有包裹辅助框与已在有效分组中被占用的非 other 候选索引，供边缘部分包裹恢复避让
        all_other_candidates = [c for c in candidates if _get_det_label(c) in WRAP_ONLY_LABELS]
        grouped_non_other_cidxs: Set[int] = set()
        for ns in candidate_groups:
            if len(ns) >= 2:
                ns_labels = {
                    lbl for lbl in (_get_det_label(candidates[ci]) for ci in ns)
                    if lbl is not None
                }
                if not (ns_labels & target_labels):
                    continue
                for ci in ns:
                    if _get_det_label(candidates[ci]) not in WRAP_ONLY_LABELS:
                        grouped_non_other_cidxs.add(ci)

        for node_set in candidate_groups:
            # 特殊预合并严格要求完全包裹关系，单框不算“合并”
            if len(node_set) < 2:
                continue

            group_txtlns = [candidates[i] for i in node_set]
            group_txtlns = _sort_group_textlines(group_txtlns)
            group_others = [t for t in group_txtlns if _get_det_label(t) in WRAP_ONLY_LABELS]
            labels_in_region = set()
            for txtln in group_txtlns:
                lbl = _get_det_label(txtln)
                if lbl is not None:
                    labels_in_region.add(lbl)

            # 至少包含一个目标标签框才作为该组产物
            if not (labels_in_region & target_labels):
                continue

            # other 仅用于包裹关系辅助，不参与实际文本块几何合并
            payload_txtlns = [
                txtln for txtln in group_txtlns
                if _get_det_label(txtln) not in WRAP_ONLY_LABELS
            ]

            # 若 other 顶/底边略裁切首尾行（覆盖率未达 90% 但 >= 30%），且该行与组内行副轴投影对齐、
            # 紧贴可合并、不被其他有效 other 框更紧地覆盖、且在组外不存在明显更近的归属行，则一并收回
            newly_recovered_cidxs: Set[int] = set()
            if group_others and payload_txtlns:
                recovered = True
                while recovered:
                    recovered = False
                    group_dir = _resolve_group_majority_direction(payload_txtlns)
                    active_others = [o for o in all_other_candidates if id(o) not in skipped_other_ids]
                    payload_ids = {id(m) for m in payload_txtlns}
                    for ci, cand in enumerate(candidates):
                        if ci in grouped_non_other_cidxs or ci in newly_recovered_cidxs:
                            continue
                        if _get_det_label(cand) in WRAP_ONLY_LABELS:
                            continue
                        group_best_cover = max(
                            _wrapped_cover_ratio(cand, other_box, eps=1.0)
                            for other_box in group_others
                        )
                        if group_best_cover < MODEL_ASSISTED_PARTIAL_WRAP_MIN_COVER:
                            continue
                        overall_best_cover = max(
                            (_wrapped_cover_ratio(cand, other_box, eps=1.0) for other_box in active_others),
                            default=group_best_cover,
                        )
                        if overall_best_cover > group_best_cover + 1e-6:
                            continue
                        matching_members = [
                            member
                            for member in payload_txtlns
                            if _has_partial_wrap_cross_axis_overlap(
                                cand,
                                member,
                                'h' if is_single_char_stacked_with_horizontal(cand, member) else group_dir,
                            )
                            and quadrilateral_can_merge_region(
                                cand,
                                member,
                                aspect_ratio_tol=1.3,
                                font_size_ratio_tol=2,
                                char_gap_tolerance=1,
                                char_gap_tolerance2=3,
                            )
                            and cand.polygon.distance(member.polygon)
                            <= 0.6 * min(
                                _effective_payload_font_size(cand, [cand, member]),
                                _effective_payload_font_size(member, [cand, member]),
                            )
                        ]
                        if not matching_members:
                            continue
                        best_group_poly, best_group_quad = min(
                            (cand.polygon.distance(member.polygon), cand.distance(member))
                            for member in matching_members
                        )
                        has_closer_outside_owner = False
                        for other_line in main_textlines:
                            if other_line is cand or id(other_line) in payload_ids:
                                continue
                            if _get_det_label(other_line) in WRAP_ONLY_LABELS:
                                continue
                            out_poly = cand.polygon.distance(other_line.polygon)
                            if out_poly > best_group_poly + 2.0:
                                continue
                            if not _has_partial_wrap_cross_axis_overlap(
                                cand,
                                other_line,
                                'h' if is_single_char_stacked_with_horizontal(cand, other_line) else group_dir,
                            ):
                                continue
                            if not quadrilateral_can_merge_region(
                                cand,
                                other_line,
                                aspect_ratio_tol=1.3,
                                font_size_ratio_tol=2,
                                char_gap_tolerance=1,
                                char_gap_tolerance2=3,
                            ):
                                continue
                            if out_poly < best_group_poly - 2.0 or cand.distance(other_line) < best_group_quad * 0.75:
                                has_closer_outside_owner = True
                                break
                        if has_closer_outside_owner:
                            continue
                        payload_txtlns.append(cand)
                        payload_ids.add(id(cand))
                        newly_recovered_cidxs.add(ci)
                        recovered = True

            payload_txtlns = _sort_group_textlines(payload_txtlns)
            if not payload_txtlns:
                # 仅有包裹辅助框时，不产出文本块；但会在 consumed 中移除，避免后续误合并
                for txtln in group_txtlns:
                    idx = id_to_idx.get(id(txtln))
                    if idx is not None and _get_det_label(txtln) in WRAP_ONLY_LABELS:
                        consumed_indices.add(idx)
                continue

            # 防撕裂：若本阶段分组包住/交错穿过了同一 other 内被排除的文本行，放弃该 other 桥接，
            # 交回后续常规几何合并统一处理，避免生成重叠或隔行交错文本框。
            if _group_overlaps_excluded_wrapped_lines(payload_txtlns, group_others, excluded_main_txtlns, wrap_eps=1.0):
                for other_box in group_others:
                    skipped_other_ids.add(id(other_box))
                continue

            grouped_non_other_cidxs.update(newly_recovered_cidxs)

            # 若单个 other 把存在大空白断层的双连气泡粘在了一起，按断层拆回独立子组；
            # 小字号过滤放在拆分之后按独立子组执行，避免上气泡大字号误伤下气泡正常字号。
            sub_payloads = (
                _split_special_group_by_large_gaps(payload_txtlns)
                if group_others and len(payload_txtlns) >= 2
                else [payload_txtlns]
            )
            was_split = len(sub_payloads) > 1
            emitted_any = False

            for sub_payload in sub_payloads:
                sub_payload = _filter_model_assisted_small_font_payload(sub_payload)
                if not sub_payload:
                    continue
                # 拆分后产生的孤立单行不提前消费，留给后续几何合并保留合并机会（并防止后续特殊阶段抢先单发）
                if was_split and len(sub_payload) < 2:
                    deferred_singleton_ids.add(id(sub_payload[0]))
                    continue
                if len(sub_payload) == 1 and id(sub_payload[0]) in deferred_singleton_ids:
                    continue

                fg_r = round(np.mean([box.fg_r for box in sub_payload]))
                fg_g = round(np.mean([box.fg_g for box in sub_payload]))
                fg_b = round(np.mean([box.fg_b for box in sub_payload]))
                bg_r = round(np.mean([box.bg_r for box in sub_payload]))
                bg_g = round(np.mean([box.bg_g for box in sub_payload]))
                bg_b = round(np.mean([box.bg_b for box in sub_payload]))

                resolved_dir = _resolve_horizontal_override_direction(sub_payload)

                region = _build_text_block_from_txtlns(
                    sub_payload,
                    (fg_r, fg_g, fg_b),
                    (bg_r, bg_g, bg_b),
                    config,
                    detected_direction=resolved_dir,
                )
                if region is not None:
                    text_regions.append(region)
                    emitted_any = True
                    for txtln in sub_payload:
                        idx = id_to_idx.get(id(txtln))
                        if idx is not None:
                            consumed_indices.add(idx)

            if emitted_any:
                for other_box in group_others:
                    idx = id_to_idx.get(id(other_box))
                    if idx is not None:
                        consumed_indices.add(idx)

    if enable_model_assisted_merge:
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
        for txtlns, fg_color, bg_color in merge_bboxes_text_region(
            remaining_textlines,
            width,
            height,
            debug=debug,
            edge_ratio_threshold=edge_ratio_threshold,
            config=config,
            gamma=merge_gamma,
            sigma=merge_sigma,
        ):
            txtlns_list = list(txtlns)
            resolved_dir = _resolve_horizontal_override_direction(txtlns_list)
            region = _build_text_block_from_txtlns(
                txtlns_list,
                fg_color,
                bg_color,
                config,
                detected_direction=resolved_dir,
            )
            if region is not None:
                text_regions.append(region)

    _align_single_char_square_regions_with_page_direction(text_regions, config)
    return text_regions
