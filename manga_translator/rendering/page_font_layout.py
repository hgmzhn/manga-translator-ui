"""
页级字号一致性与气泡逐行适配排版模块（借鉴 Koharu placement/size.rs 思路）。

核心规则（保持与 MTU 现有矩形渲染器、富文本、手动编辑器完全兼容）：
1. 页级基准字号（page_size）：仅统计本页气泡内常规对白在保留安全留白下的可容纳字号中位数，
   并锚定在检测原文字号中位数附近，避免短译文反向吹大或超大标题拉偏整页；
2. 逐行/逐列气泡蒙版适配：用每行/每列的实际绘制框（而非整块外接大矩形四顶点）结合气泡距离场
   检验留白，彻底消除椭圆气泡因短尾列空白角撞墙导致的无端缩字；
3. 大字强调/标题保护（EMPTY）与气泡内 SFX 保护：原文字号显著大于页级基准且气泡显得空荡时保留大字感，
   气泡内免过滤拟声词（SFX）尊重自身较小字号不强行拉大，常规气泡对白统一向页级基准靠拢；
4. 严格气泡外边界与不对称气泡锚点回退：所有行严格守在 bubble_mask 内（不压出人物画面）；
   气泡下缘遮挡导致居中字号低于 0.9 * page_size 时尝试切换 top 锚点在气泡内寻优；宽敞独立气泡在保留
   0.45em 留白下温和补满至最多 1.08 * page_size；
5. 全页逐行碰撞与出界回退（clear）：按 SFX → 自由文字 → 气泡对白的优先级消除重叠；
6. 连体气泡兄弟齐平（together, ALIKE=0.85）：在碰撞清完后对齐同一连体气泡内原文字号接近的多段对白。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from ..config import Config
from ..utils import TextBlock, get_logger, rotate_polygons
from . import text_render
from .rich_text import ensure_rich_text_document, is_rich_text_document

logger = get_logger("render")

# 与 Koharu placement/size.rs 对齐的经验常数
_NEAR_PAGE_RATIO = 0.90  # 气泡内低于 0.9 * page_size 时尝试切换锚点（center/top）以贴合不对称气泡
_ALIKE_SOURCE_RATIO = 0.85  # 同连体气泡内源字号比值 >= 0.85 视为同类对白需齐平
_OVERSIZE_SOURCE_RATIO = 1.22  # 原文字号 > 1.22 * page_size 视为潜在大字/标题
_EMPTY_FILL_RATIO = 0.52  # 按 page_size 排布后横向/纵向占比 < 0.52 视为气泡空荡，豁免抬回原字号
_IN_BUBBLE_OCR_SHARE = 0.65  # OCR 框落入气泡蒙版占比 >= 65% 视为气泡内对白
_PAGE_SIZE_MIN_MULT = 0.85  # page_size 相对原文字号中位数的下限倍率
_PAGE_SIZE_MAX_MULT = 1.25  # page_size 相对原文字号中位数的上限倍率（补齐墨水宽→em 偏差，防止宽敞气泡页整体虚高）
_PAGE_SIZE_PROBE_MULT = 2.0  # 统计页级舒适容量中位数时的二分探测上限倍率
_PAGE_SIZE_PROBE_MARGIN_EM = 0.85  # 统计页级基准时的宽裕留白（对齐 Koharu MARGINS=[1.0,0.875,0.75]，防大气泡虚高）
_ROOMY_MAX_MULT = 1.08  # 宽敞独立气泡在保留宽裕留白下允许温和上浮上限（避免大椭圆显空）
_ROOMY_MARGIN_EM = 0.45  # 允许温和上浮时必须保持的宽裕留白（em）
_COMFORT_MARGINS_EM = (0.35, 0.18, 0.0)  # 气泡逐级收紧的安全留白（em），严格不越出 bubble_mask 外轮廓
_TOGETHER_MIN_PAGE_RATIO = 0.85  # 连体兄弟齐平时，避免被某侧异常死板断行/极窄角把主气泡拖得过小
_FREE_TEXT_ALIKE_LOW = 0.80  # 自由文字源字号与 page_size 接近区间下限
_FREE_TEXT_ALIKE_HIGH = 1.15  # 自由文字源字号与 page_size 接近区间上限
_FREE_TEXT_BOX_SLACK = 1.08  # 自由文字允许略微超出 OCR 框 8% 避免压碎
_COLLISION_INFLATE_EM = 0.08  # 碰撞检测给每行外扩 0.08em 描边呼吸空间
_MIN_FONT_SIZE = 8
_HARD_MIN_FONT_SIZE = 1


@dataclass
class BubbleMaskCrop:
    """单个气泡的紧凑局部蒙版（脱离整页缓冲区的独立副本），避免按块保留整页蒙版占用大量内存。"""

    x0: int
    y0: int
    mask: np.ndarray  # uint8 (h, w), 非零像素为气泡内部


def extract_bubble_mask_crop(mask: Optional[np.ndarray]) -> Optional[BubbleMaskCrop]:
    """将整页单块气泡蒙版裁剪为脱离原数组的最小外接局部副本。"""
    if mask is None or mask.size == 0:
        return None
    nz = cv2.findNonZero(mask)
    if nz is None:
        return None
    x0, y0, w, h = cv2.boundingRect(nz)
    if w <= 0 or h <= 0:
        return None
    crop = np.ascontiguousarray(mask[y0 : y0 + h, x0 : x0 + w], dtype=np.uint8).copy()
    return BubbleMaskCrop(x0=int(x0), y0=int(y0), mask=crop)


def _coerce_bubble_crop(region_mask: Optional[object]) -> Optional[BubbleMaskCrop]:
    if region_mask is None:
        return None
    if isinstance(region_mask, BubbleMaskCrop):
        if region_mask.mask is None or region_mask.mask.size == 0:
            return None
        return region_mask
    if isinstance(region_mask, np.ndarray):
        return extract_bubble_mask_crop(region_mask)
    return None


@dataclass
class _BubbleDistanceField:
    """单个气泡房间的紧凑距离场（欧氏距离，单位像素），供 O(1) 多档边距判定。"""

    x0: int
    y0: int
    w: int
    h: int
    dist: np.ndarray  # float32 (h, w), 气泡外为 0，气泡内为到最近边界的像素距离


@dataclass
class _RegionPlan:
    index: int
    region: TextBlock
    render_value: object
    is_horizontal: bool
    alignment: str
    line_spacing: float
    letter_spacing: float
    stroke_width: float
    effect_padding_fn: Callable[[int], float]
    own_font_size: float
    box_w: float
    box_h: float
    in_bubble: bool
    is_sfx: bool
    balloon_group_id: int
    bubble_field: Optional[_BubbleDistanceField]
    anchor_mode: str
    bubble_crop: Optional[BubbleMaskCrop] = None
    ocr_polygon: Optional[np.ndarray] = None
    bubble_local_center: Optional[Tuple[float, float]] = None
    center_override: Optional[Tuple[float, float]] = None
    chosen_font_size: int = 12
    chosen_dst_points: Optional[np.ndarray] = None
    line_polygons: List[np.ndarray] = field(default_factory=list)


def _median(values: List[float]) -> Optional[float]:
    """标准中位数（偶数项取中间两项均值，避免仅 2 个气泡的页面被较大值带偏）。"""
    valid = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) > 0.0]
    if not valid:
        return None
    valid.sort()
    mid = len(valid) // 2
    if len(valid) % 2 == 1:
        return valid[mid]
    return 0.5 * (valid[mid - 1] + valid[mid])


def _build_bubble_distance_field(crop: Optional[BubbleMaskCrop]) -> Optional[_BubbleDistanceField]:
    if crop is None or crop.mask is None or crop.mask.size == 0:
        return None
    h, w = crop.mask.shape[:2]
    if w <= 0 or h <= 0:
        return None
    bin_crop = (crop.mask > 0).astype(np.uint8)
    if not np.any(bin_crop):
        return None
    # 四周补 1px 零边，确保触及画幅边缘的气泡也能正确测距（画面边缘本身也算边界）
    padded = cv2.copyMakeBorder(bin_crop, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    dist = cv2.distanceTransform(padded, cv2.DIST_L2, 5)[1:-1, 1:-1]
    return _BubbleDistanceField(x0=int(crop.x0), y0=int(crop.y0), w=int(w), h=int(h), dist=dist)


def _masks_same_binary(a: np.ndarray, b: np.ndarray) -> bool:
    if a is b:
        return True
    if a.shape != b.shape:
        return False
    if a.dtype == b.dtype and np.array_equal(a, b):
        return True
    return bool(np.array_equal(a > 0, b > 0))


def _get_or_build_crop_distance_field(
    crop: Optional[BubbleMaskCrop],
    cache: Dict[Tuple[int, int, int, int], List[Tuple[np.ndarray, Optional[_BubbleDistanceField]]]],
) -> Optional[_BubbleDistanceField]:
    """按裁剪框范围与二值掩码复用距离场，避免同一原始气泡内多个文字块重复测距与拷贝数组。"""
    if crop is None or crop.mask is None or crop.mask.size == 0:
        return None
    h, w = crop.mask.shape[:2]
    if w <= 0 or h <= 0:
        return None
    key = (int(crop.x0), int(crop.y0), int(h), int(w))
    bucket = cache.get(key)
    if bucket is not None:
        for cached_mask, cached_field in bucket:
            if _masks_same_binary(cached_mask, crop.mask):
                return cached_field
    field = _build_bubble_distance_field(crop)
    if bucket is None:
        cache[key] = [(crop.mask, field)]
    else:
        bucket.append((crop.mask, field))
    return field


def _build_conjoined_balloon_groups(bubble_mask: Optional[np.ndarray]) -> Optional[np.ndarray]:
    """仅用于无显式切缝记录时的连体兄弟归属 ID 识别（together 向下齐平），绝不放宽气泡安全边界。"""
    if bubble_mask is None or bubble_mask.size == 0:
        return None
    img_h, img_w = bubble_mask.shape[:2]
    if img_h <= 0 or img_w <= 0:
        return None
    bin_u8 = (bubble_mask > 0).astype(np.uint8)
    if not np.any(bin_u8):
        return None
    seam_px = max(2, int(round(float(max(img_h, img_w)) / 1024.0 * 2.0)))
    bridge_r = max(2, seam_px // 2 + 3)
    ksize = 2 * bridge_r + 1
    bridged = (
        cv2.boxFilter(bin_u8, cv2.CV_32S, (ksize, ksize), normalize=False, borderType=cv2.BORDER_CONSTANT) > 0
    ).astype(np.uint8)
    _, group_labels = cv2.connectedComponents(bridged, connectivity=8)
    return group_labels


def _build_unsplit_bubble_components(
    bubble_mask: Optional[np.ndarray],
    bubble_seams: Optional[List[Tuple[int, int, np.ndarray]]],
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    """仅恢复检测器显式记录的连体人工切缝像素，还原未切缝前的真实气泡轮廓，绝不填平真实缺口或边框。"""
    if bubble_mask is None or bubble_mask.size == 0 or not bubble_seams:
        return None, None
    img_h, img_w = bubble_mask.shape[:2]
    if img_h <= 0 or img_w <= 0:
        return None, None
    unsplit = (bubble_mask > 0).astype(np.uint8)
    restored_any = False
    for sx, sy, smask in bubble_seams:
        if smask is None or smask.size == 0:
            continue
        sh, sw = smask.shape[:2]
        ix0 = max(0, int(sx))
        iy0 = max(0, int(sy))
        ix1 = min(img_w, int(sx) + sw)
        iy1 = min(img_h, int(sy) + sh)
        if ix1 <= ix0 or iy1 <= iy0:
            continue
        sub = smask[iy0 - int(sy) : iy1 - int(sy), ix0 - int(sx) : ix1 - int(sx)] > 0
        if np.any(sub):
            unsplit[iy0:iy1, ix0:ix1][sub] = 1
            restored_any = True
    if not restored_any or not np.any(unsplit):
        return None, None
    _, labels, stats, _ = cv2.connectedComponentsWithStats(unsplit, connectivity=8)
    return labels, stats


def _extract_group_bubble_crop(
    group_id: int,
    group_labels: np.ndarray,
    group_stats: np.ndarray,
) -> Optional[BubbleMaskCrop]:
    """按连通域统计框 O(1) 局部切片提取单个还原后的真实气泡蒙版，避免按块分配整页数组。"""
    if group_id <= 0 or group_id >= len(group_stats):
        return None
    x0 = int(group_stats[group_id, cv2.CC_STAT_LEFT])
    y0 = int(group_stats[group_id, cv2.CC_STAT_TOP])
    w = int(group_stats[group_id, cv2.CC_STAT_WIDTH])
    h = int(group_stats[group_id, cv2.CC_STAT_HEIGHT])
    if w <= 0 or h <= 0:
        return None
    sub = np.where(group_labels[y0 : y0 + h, x0 : x0 + w] == group_id, np.uint8(255), np.uint8(0))
    return BubbleMaskCrop(x0=x0, y0=y0, mask=np.ascontiguousarray(sub))


def _lookup_balloon_group_id(
    crop: Optional[BubbleMaskCrop],
    group_labels: Optional[np.ndarray],
    region: TextBlock,
) -> int:
    if group_labels is None:
        return 0
    img_h, img_w = group_labels.shape[:2]
    if crop is not None and crop.mask is not None and crop.mask.size > 0:
        ch, cw = crop.mask.shape[:2]
        ix0 = max(0, int(crop.x0))
        iy0 = max(0, int(crop.y0))
        ix1 = min(img_w, int(crop.x0) + cw)
        iy1 = min(img_h, int(crop.y0) + ch)
        if ix1 > ix0 and iy1 > iy0:
            sub_mask = crop.mask[iy0 - crop.y0 : iy1 - crop.y0, ix0 - crop.x0 : ix1 - crop.x0] > 0
            vals = group_labels[iy0:iy1, ix0:ix1][sub_mask]
            vals = vals[vals > 0]
            if vals.size > 0:
                return int(np.bincount(vals).argmax())
    cx = int(np.clip(round(float(region.center[0])), 0, max(img_w - 1, 0)))
    cy = int(np.clip(round(float(region.center[1])), 0, max(img_h - 1, 0)))
    return int(group_labels[cy, cx])


def _ocr_box_bubble_coverage(
    region: TextBlock,
    crop: Optional[BubbleMaskCrop],
    img_shape: Tuple[int, int],
) -> float:
    if crop is None or crop.mask is None or crop.mask.size == 0:
        return 0.0
    img_h, img_w = int(img_shape[0]), int(img_shape[1])
    if img_h <= 0 or img_w <= 0:
        return 0.0
    pts = np.asarray(region.min_rect, dtype=np.int32).reshape(-1, 2).copy()
    if pts.shape[0] < 3:
        return 0.0
    pts[:, 0] = np.clip(pts[:, 0], 0, max(img_w - 1, 0))
    pts[:, 1] = np.clip(pts[:, 1], 0, max(img_h - 1, 0))
    x, y, w, h = cv2.boundingRect(pts)
    if w <= 0 or h <= 0:
        return 0.0
    poly = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(poly, [pts - (x, y)], 255)
    mask_poly = poly > 0
    total = int(np.count_nonzero(mask_poly))
    if total <= 0:
        return 0.0
    ch, cw = crop.mask.shape[:2]
    ix0 = max(x, int(crop.x0))
    iy0 = max(y, int(crop.y0))
    ix1 = min(x + w, int(crop.x0) + cw)
    iy1 = min(y + h, int(crop.y0) + ch)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    sub_poly = mask_poly[iy0 - y : iy1 - y, ix0 - x : ix1 - x]
    sub_mask = crop.mask[iy0 - crop.y0 : iy1 - crop.y0, ix0 - crop.x0 : ix1 - crop.x0] > 0
    inside = int(np.count_nonzero(sub_mask & sub_poly))
    return float(inside) / float(total)


def _bubble_crop_center(crop: Optional[BubbleMaskCrop]) -> Optional[Tuple[float, float]]:
    """计算单个气泡裁剪掩码的前景质心（世界坐标），避免细长对话尾巴拉偏中心。"""
    if crop is None or crop.mask is None or crop.mask.size == 0:
        return None
    moments = cv2.moments((crop.mask > 0).astype(np.uint8), binaryImage=True)
    m00 = float(moments["m00"])
    if m00 <= 0.0:
        return None
    return (float(crop.x0) + float(moments["m10"]) / m00, float(crop.y0) + float(moments["m01"]) / m00)


def _plan_ocr_polygon(region: TextBlock) -> Optional[np.ndarray]:
    """提取区域原始 OCR 框的 (N, 2) float32 凸多边形，供偏移平移前的碰撞防护使用。"""
    try:
        min_rect = getattr(region, "min_rect", None)
        if min_rect is not None:
            pts = np.asarray(min_rect, dtype=np.float32).reshape(-1, 2)
            if pts.shape[0] >= 3 and np.all(np.isfinite(pts)):
                return pts
    except (TypeError, ValueError):
        pass
    try:
        xyxy = getattr(region, "xyxy", None)
        if xyxy is not None and len(xyxy) == 4:
            x0, y0, x1, y1 = map(float, xyxy)
            if x1 > x0 and y1 > y0:
                return np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
    except (TypeError, ValueError):
        pass
    return None


def _measure_world_geometry(
    plan: _RegionPlan,
    font_size: int,
    config: Config,
    resolve_center_fn: Callable[..., tuple],
) -> Tuple[Optional[np.ndarray], List[np.ndarray], float, float]:
    """按给定字号计算世界坐标下的总渲染框 dst_points 与逐行/逐列多边形。

    返回 (dst_points, line_polygons, req_width, req_height)。
    """
    fs = max(1, int(font_size))
    region = plan.region
    config._current_region = region
    region_font_family = getattr(region, "font_family", "") or ""
    default_font_family = str(getattr(getattr(config, "render", None), "font_family", None) or "").strip()
    text_render.set_font(region_font_family, fallback=default_font_family)

    metrics = text_render.measure_rich_text_line_boxes(
        fs,
        plan.render_value,
        plan.is_horizontal,
        plan.line_spacing,
        alignment=plan.alignment,
        config=config,
        stroke_width=plan.stroke_width,
        letter_spacing=plan.letter_spacing,
    )
    base_w = float(metrics["width"])
    base_h = float(metrics["height"])
    if base_w <= 0.0 or base_h <= 0.0:
        return None, [], 0.0, 0.0

    req_w = float(math.ceil(base_w))
    req_h = float(math.ceil(base_h))
    body_x, body_y = float(metrics["body_center"][0]), float(metrics["body_center"][1])
    raw_boxes = list(metrics["line_boxes"])

    effect_pad = 0.0 if plan.is_horizontal else float(plan.effect_padding_fn(fs))
    if effect_pad > 0.0:
        pad_total = float(int(effect_pad * 2.0))
        half_pad = pad_total / 2.0
        req_w += pad_total
        req_h += pad_total
        body_x += half_pad
        body_y += half_pad
        shifted_boxes = [
            (x0 + half_pad - effect_pad, y0 + half_pad - effect_pad, x1 + half_pad + effect_pad, y1 + half_pad + effect_pad)
            for (x0, y0, x1, y1) in raw_boxes
        ]
    else:
        shifted_boxes = raw_boxes

    if plan.center_override is not None:
        anchor = (float(plan.center_override[0]), float(plan.center_override[1]))
    else:
        anchor = resolve_center_fn(
            region=region,
            font_size=fs,
            render_horizontally=plan.is_horizontal,
            line_spacing_multiplier=plan.line_spacing,
            letter_spacing_multiplier=plan.letter_spacing,
            config=config,
            anchor_mode=plan.anchor_mode,
            render_value=plan.render_value,
        )
    cx, cy = float(anchor[0]), float(anchor[1])
    half_w = req_w / 2.0
    half_h = req_h / 2.0

    unrot_outer = np.array(
        [
            [cx - half_w, cy - half_h],
            [cx + half_w, cy - half_h],
            [cx + half_w, cy + half_h],
            [cx - half_w, cy + half_h],
        ],
        dtype=np.float32,
    )
    unrot_body = np.array([[cx - half_w + body_x, cy - half_h + body_y]] * 4, dtype=np.float32)

    angle = float(region.angle or 0.0)
    if angle != 0.0:
        dst_points = rotate_polygons(anchor, unrot_outer.reshape(1, -1), -angle, to_int=False).reshape(-1, 4, 2)
        rot_body = rotate_polygons(anchor, unrot_body.reshape(1, -1), -angle, to_int=False).reshape(-1, 4, 2)
        body_world = (float(rot_body[0, 0, 0]), float(rot_body[0, 0, 1]))
    else:
        dst_points = unrot_outer.reshape(-1, 4, 2)
        body_world = (float(unrot_body[0, 0]), float(unrot_body[0, 1]))

    delta_x = cx - body_world[0] if plan.anchor_mode != "center_box" else 0.0
    delta_y = cy - body_world[1] if plan.anchor_mode != "center_box" else 0.0
    if delta_x or delta_y:
        dst_points = dst_points + np.array([delta_x, delta_y], dtype=dst_points.dtype)

    line_polys: List[np.ndarray] = []
    if not shifted_boxes:
        line_polys.append(dst_points[0].astype(np.float32))
    else:
        origin_x = cx - half_w
        origin_y = cy - half_h
        for x0, y0, x1, y1 in shifted_boxes:
            quad = np.array(
                [
                    [origin_x + x0, origin_y + y0],
                    [origin_x + x1, origin_y + y0],
                    [origin_x + x1, origin_y + y1],
                    [origin_x + x0, origin_y + y1],
                ],
                dtype=np.float32,
            )
            if angle != 0.0:
                quad = rotate_polygons(anchor, quad.reshape(1, -1), -angle, to_int=False).reshape(4, 2)
            if delta_x or delta_y:
                quad = quad + np.array([delta_x, delta_y], dtype=np.float32)
            line_polys.append(quad)

    return dst_points, line_polys, req_w, req_h


def _line_polygons_bubble_stats(
    line_polys: List[np.ndarray],
    field: _BubbleDistanceField,
) -> Tuple[float, float]:
    """返回 (所有行像素到气泡边界的最小距离 min_dist, 落在气泡内部的像素占比 inside_share)。"""
    if not line_polys:
        return 0.0, 0.0
    fx0, fy0, fw, fh = field.x0, field.y0, field.w, field.h
    dist_map = field.dist
    min_dist = float("inf")
    total_px = 0
    inside_px = 0

    for poly in line_polys:
        pts = np.round(poly).astype(np.int32)
        if pts.shape[0] < 3:
            continue
        bx, by, bw, bh = cv2.boundingRect(pts)
        if bw <= 0 or bh <= 0:
            continue
        # 局部栅格化每行多边形（通常只有几百像素，极快）
        poly_mask = np.zeros((bh, bw), dtype=np.uint8)
        cv2.fillPoly(poly_mask, [pts - (bx, by)], 255)
        pm = poly_mask > 0
        cnt = int(np.count_nonzero(pm))
        if cnt <= 0:
            continue
        total_px += cnt

        ix0 = max(bx, fx0)
        iy0 = max(by, fy0)
        ix1 = min(bx + bw, fx0 + fw)
        iy1 = min(by + bh, fy0 + fh)
        if ix1 <= ix0 or iy1 <= iy0:
            return 0.0, 0.0

        # 若多边形有任何像素越出气泡外接框，则 min_dist = 0
        if ix0 > bx or iy0 > by or ix1 < bx + bw or iy1 < by + bh:
            min_dist = 0.0
            sub_pm = pm[iy0 - by : iy1 - by, ix0 - bx : ix1 - bx]
            sub_d = dist_map[iy0 - fy0 : iy1 - fy0, ix0 - fx0 : ix1 - fx0][sub_pm]
            inside_px += int(np.count_nonzero(sub_d > 0.0))
        else:
            sub_d = dist_map[iy0 - fy0 : iy1 - fy0, ix0 - fx0 : ix1 - fx0][pm]
            if sub_d.size > 0:
                cur_min = float(sub_d.min())
                if cur_min < min_dist:
                    min_dist = cur_min
                inside_px += int(np.count_nonzero(sub_d > 0.0))

    if total_px <= 0:
        return 0.0, 0.0
    if not math.isfinite(min_dist):
        min_dist = 0.0
    return min_dist, float(inside_px) / float(total_px)


def _polys_in_bubble_strict(line_polys: List[np.ndarray], field: _BubbleDistanceField) -> bool:
    min_dist, inside_share = _line_polygons_bubble_stats(line_polys, field)
    return inside_share >= 0.9999 and min_dist > 0.0


def _lines_fit_bubble(
    plan: _RegionPlan,
    font_size: int,
    margin_em: float,
    config: Config,
    resolve_center_fn: Callable[..., tuple],
) -> Tuple[bool, Optional[np.ndarray], List[np.ndarray]]:
    dst_points, line_polys, _, _ = _measure_world_geometry(plan, font_size, config, resolve_center_fn)
    if dst_points is None or plan.bubble_field is None:
        return False, dst_points, line_polys
    req_dist = max(0.0, float(margin_em) * float(font_size))
    if req_dist <= 0.0:
        return _polys_in_bubble_strict(line_polys, plan.bubble_field), dst_points, line_polys
    min_dist, _ = _line_polygons_bubble_stats(line_polys, plan.bubble_field)
    return min_dist >= req_dist, dst_points, line_polys


def _binary_search_bubble_font(
    plan: _RegionPlan,
    lo_fs: int,
    hi_fs: int,
    margin_em: float,
    config: Config,
    resolve_center_fn: Callable[..., tuple],
) -> Tuple[Optional[int], Optional[np.ndarray], List[np.ndarray]]:
    lo = max(1, int(lo_fs))
    hi = int(hi_fs)
    if hi < lo:
        return None, None, []
    best_fs: Optional[int] = None
    best_dst: Optional[np.ndarray] = None
    best_polys: List[np.ndarray] = []

    while lo <= hi:
        mid = (lo + hi) // 2
        fits, dst_points, line_polys = _lines_fit_bubble(plan, mid, margin_em, config, resolve_center_fn)
        if fits:
            best_fs = mid
            best_dst = dst_points
            best_polys = line_polys
            lo = mid + 1
        else:
            hi = mid - 1
    return best_fs, best_dst, best_polys


def _binary_search_box_font(
    plan: _RegionPlan,
    lo_fs: int,
    hi_fs: int,
    max_w: float,
    max_h: float,
    config: Config,
    resolve_center_fn: Callable[..., tuple],
) -> Tuple[int, Optional[np.ndarray], List[np.ndarray]]:
    lo = max(1, int(lo_fs))
    hi = max(lo, int(hi_fs))
    best_fs = lo
    best_dst: Optional[np.ndarray] = None
    best_polys: List[np.ndarray] = []

    while lo <= hi:
        mid = (lo + hi) // 2
        dst_points, line_polys, req_w, req_h = _measure_world_geometry(plan, mid, config, resolve_center_fn)
        if dst_points is not None and req_w <= max_w and req_h <= max_h:
            best_fs = mid
            best_dst = dst_points
            best_polys = line_polys
            lo = mid + 1
        else:
            hi = mid - 1

    if best_dst is None:
        best_dst, best_polys, _, _ = _measure_world_geometry(plan, best_fs, config, resolve_center_fn)
    return best_fs, best_dst, best_polys


def _inflate_poly(poly: np.ndarray, pad: float) -> np.ndarray:
    if pad <= 0.0 or poly.shape[0] < 3:
        return poly
    center = poly.mean(axis=0, keepdims=True)
    vecs = poly - center
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    safe_norms = np.where(norms > 1e-6, norms, 1.0)
    return (poly + vecs / safe_norms * float(pad)).astype(np.float32)


def _polys_overlap(polys_a: List[np.ndarray], polys_b: List[np.ndarray], pad: float = 0.0) -> bool:
    for pa in polys_a:
        qa = _inflate_poly(pa, pad) if pad > 0.0 else pa
        ax0, ay0 = float(qa[:, 0].min()), float(qa[:, 1].min())
        ax1, ay1 = float(qa[:, 0].max()), float(qa[:, 1].max())
        for pb in polys_b:
            qb = _inflate_poly(pb, pad) if pad > 0.0 else pb
            if (
                float(qb[:, 0].max()) <= ax0
                or float(qb[:, 0].min()) >= ax1
                or float(qb[:, 1].max()) <= ay0
                or float(qb[:, 1].min()) >= ay1
            ):
                continue
            try:
                area, _ = cv2.intersectConvexConvex(qa.astype(np.float32), qb.astype(np.float32))
            except cv2.error:
                continue
            if float(area) > 0.5:
                return True
    return False


def _polys_within_page(polys: List[np.ndarray], img_w: int, img_h: int, margin: float = 2.0) -> bool:
    for p in polys:
        if (
            float(p[:, 0].min()) < margin
            or float(p[:, 1].min()) < margin
            or float(p[:, 0].max()) > float(img_w) - margin
            or float(p[:, 1].max()) > float(img_h) - margin
        ):
            return False
    return True


def _bubble_fill_extent_ratio(plan: _RegionPlan, line_polys: List[np.ndarray]) -> float:
    """估算当前字号排版沿垂直于行方向占气泡/OCR 框的比例（对齐 Koharu size::empty）。"""
    if not line_polys:
        return 1.0
    all_pts = np.concatenate(line_polys, axis=0)
    if plan.is_horizontal:
        text_span = float(all_pts[:, 1].max() - all_pts[:, 1].min())
        room_span = float(plan.bubble_field.h) if plan.bubble_field is not None else float(plan.box_h)
    else:
        text_span = float(all_pts[:, 0].max() - all_pts[:, 0].min())
        room_span = float(plan.bubble_field.w) if plan.bubble_field is not None else float(plan.box_w)
    if room_span <= 1.0:
        return 1.0
    return text_span / room_span


def _is_tiny_noise_plan(plan: _RegionPlan, candidates: List[_RegionPlan]) -> bool:
    """识别明显退化的极小检测残片；仅当同页存在明显更大的非 SFX 块时返回 True。"""
    max_dim = max(plan.box_w, plan.box_h)
    area = plan.box_w * plan.box_h
    if not (plan.own_font_size < 10.0 or max_dim < 16.0 or area < 225.0):
        return False
    ref_max_fs = max((p.own_font_size for p in candidates if p is not plan), default=0.0)
    return ref_max_fs >= max(16.0, plan.own_font_size * 2.0)


def _search_clear_font(
    plan: _RegionPlan,
    hi_fs: int,
    lo_fs: int,
    config: Config,
    resolve_center_fn: Callable[..., tuple],
    is_clear_fn: Callable[[List[np.ndarray], float], bool],
    *,
    try_hi_first: bool = False,
) -> Tuple[Optional[int], Optional[np.ndarray], List[np.ndarray]]:
    """在 [lo_fs, hi_fs] 内二分查找满足 is_clear_fn 的最大字号与几何框。"""
    if hi_fs < lo_fs:
        return None, None, []
    if try_hi_first:
        dst_hi, polys_hi, _, _ = _measure_world_geometry(plan, hi_fs, config, resolve_center_fn)
        if dst_hi is not None and is_clear_fn(polys_hi, float(hi_fs) * _COLLISION_INFLATE_EM):
            return int(hi_fs), dst_hi, polys_hi
        hi_fs -= 1
        if hi_fs < lo_fs:
            return None, None, []

    best_fs: Optional[int] = None
    best_dst: Optional[np.ndarray] = None
    best_polys: List[np.ndarray] = []
    lo, hi = lo_fs, hi_fs
    while lo <= hi:
        mid = (lo + hi) // 2
        dst_m, polys_m, _, _ = _measure_world_geometry(plan, mid, config, resolve_center_fn)
        if dst_m is not None and is_clear_fn(polys_m, float(mid) * _COLLISION_INFLATE_EM):
            best_fs = mid
            best_dst = dst_m
            best_polys = polys_m
            lo = mid + 1
        else:
            hi = mid - 1
    return best_fs, best_dst, best_polys


def plan_page_font_layout(
    *,
    img_shape: Tuple[int, int],
    text_regions: List[Optional[TextBlock]],
    region_bubble_masks: List[Optional[object]],
    global_bubble_mask: Optional[np.ndarray],
    bubble_seams: Optional[List[Tuple[int, int, np.ndarray]]] = None,
    anchor_modes: List[Optional[str]],
    dst_points_list: list,
    config: Config,
    render_value_fn: Callable[[TextBlock], object],
    resolve_horizontal_fn: Callable[[TextBlock], bool],
    resolve_line_spacing_fn: Callable[[TextBlock, Config], float],
    resolve_letter_spacing_fn: Callable[[TextBlock, Config], float],
    resolve_stroke_width_fn: Callable[[TextBlock, Config], float],
    effect_padding_fn: Callable[[int, Config, float], float],
    resolve_center_fn: Callable[..., tuple],
) -> None:
    """原地更新本页所有文本块的 font_size / anchor_modes / dst_points_list。"""
    img_h, img_w = int(img_shape[0]), int(img_shape[1])
    if img_h <= 0 or img_w <= 0 or not text_regions:
        return

    unsplit_labels, unsplit_stats = _build_unsplit_bubble_components(global_bubble_mask, bubble_seams)
    group_labels = unsplit_labels if unsplit_labels is not None else _build_conjoined_balloon_groups(global_bubble_mask)
    unsplit_crop_cache: Dict[int, Optional[BubbleMaskCrop]] = {}
    unsplit_field_cache: Dict[int, Optional[_BubbleDistanceField]] = {}
    crop_field_cache: Dict[
        Tuple[int, int, int, int], List[Tuple[np.ndarray, Optional[_BubbleDistanceField]]]
    ] = {}
    plans: List[_RegionPlan] = []

    for idx, region in enumerate(text_regions):
        if region is None or idx >= len(anchor_modes) or anchor_modes[idx] in (None, "center_box"):
            continue
        rv = render_value_fn(region)
        if not rv or (isinstance(rv, str) and not rv.strip()):
            continue
        if is_rich_text_document(rv):
            rv = ensure_rich_text_document(rv)

        own_fs = float(getattr(region, "original_font_size", 0) or getattr(region, "font_size", 0) or 0)
        if own_fs <= 0.0:
            own_fs = max(12.0, float(round((img_h + img_w) / 200.0)))

        box_w, box_h = region.unrotated_size
        if not (isinstance(box_w, (int, float)) and math.isfinite(float(box_w)) and float(box_w) > 0.0):
            box_w = float(max(region.xywh[2], 1))
        if not (isinstance(box_h, (int, float)) and math.isfinite(float(box_h)) and float(box_h) > 0.0):
            box_h = float(max(region.xywh[3], 1))

        rmask_raw = region_bubble_masks[idx] if idx < len(region_bubble_masks) else None
        rcrop = _coerce_bubble_crop(rmask_raw)
        if unsplit_labels is not None and unsplit_stats is not None and rcrop is not None:
            uid = _lookup_balloon_group_id(rcrop, unsplit_labels, region)
            if uid > 0:
                if uid not in unsplit_crop_cache:
                    unsplit_crop_cache[uid] = _extract_group_bubble_crop(uid, unsplit_labels, unsplit_stats)
                ucrop = unsplit_crop_cache[uid]
            else:
                ucrop = None
            effective_crop = ucrop or rcrop
            coverage = _ocr_box_bubble_coverage(region, effective_crop, (img_h, img_w))
            if coverage >= _IN_BUBBLE_OCR_SHARE:
                if uid > 0 and ucrop is not None:
                    if uid not in unsplit_field_cache:
                        unsplit_field_cache[uid] = _build_bubble_distance_field(ucrop)
                    bfield = unsplit_field_cache[uid]
                else:
                    bfield = _get_or_build_crop_distance_field(effective_crop, crop_field_cache)
            else:
                bfield = None
        else:
            coverage = _ocr_box_bubble_coverage(region, rcrop, (img_h, img_w))
            bfield = (
                _get_or_build_crop_distance_field(rcrop, crop_field_cache)
                if coverage >= _IN_BUBBLE_OCR_SHARE
                else None
            )
        in_bubble = bfield is not None
        bubble_local_center = _bubble_crop_center(rcrop) if in_bubble else None
        group_id = _lookup_balloon_group_id(rcrop, group_labels, region) if in_bubble else 0
        is_sfx = str(getattr(region, "det_label", "") or "").lower() == "onomatopoeia"

        # 气泡内统一居中锚点（对齐 Koharu Anchor::Center，避免顶对齐在椭圆气泡上角撞墙缩字）
        eff_anchor = "center" if in_bubble else str(anchor_modes[idx] or "top")
        sw = float(resolve_stroke_width_fn(region, config))

        def _make_pad_fn(stroke_w: float) -> Callable[[int], float]:
            return lambda fs_val: float(effect_padding_fn(fs_val, config, stroke_w))

        plans.append(
            _RegionPlan(
                index=idx,
                region=region,
                render_value=rv,
                is_horizontal=bool(resolve_horizontal_fn(region)),
                alignment=str(getattr(region, "alignment", "left") or "left"),
                line_spacing=float(resolve_line_spacing_fn(region, config)),
                letter_spacing=float(resolve_letter_spacing_fn(region, config)),
                stroke_width=sw,
                effect_padding_fn=_make_pad_fn(sw),
                own_font_size=own_fs,
                box_w=float(box_w),
                box_h=float(box_h),
                in_bubble=in_bubble,
                is_sfx=is_sfx,
                balloon_group_id=group_id,
                bubble_field=bfield,
                anchor_mode=eff_anchor,
                bubble_crop=rcrop if in_bubble else None,
                ocr_polygon=_plan_ocr_polygon(region),
                bubble_local_center=bubble_local_center,
            )
        )

    unsplit_crop_cache.clear()
    unsplit_field_cache.clear()
    crop_field_cache.clear()

    if not plans:
        return

    # 共享气泡防吸附护栏：若某块用于计算 bubble_local_center 的气泡掩码内还包含其他文本块
    # （例如相邻椭圆气泡与白方框在二值 bubble_mask 中粘连，或侧框边角蹭到主气泡粗掩码），
    # 则该掩码质心属于共享区域而非本块独享中心，禁止向其平移，避免吸附重叠到隔壁对白上。
    for p in plans:
        if p.bubble_local_center is None or p.bubble_crop is None:
            continue
        for other in plans:
            if other.index == p.index:
                continue
            if _ocr_box_bubble_coverage(other.region, p.bubble_crop, (img_h, img_w)) >= 0.20:
                p.bubble_local_center = None
                break

    # ------------------------------------------------------------------
    # Step 1: 计算页级基准字号 page_size（仅统计气泡内常规对白，无气泡时回退全部非 SFX 文本）
    # ------------------------------------------------------------------
    non_sfx = [p for p in plans if not p.is_sfx]
    clean_non_sfx = [p for p in non_sfx if not _is_tiny_noise_plan(p, non_sfx)] or non_sfx
    dialogue = [p for p in clean_non_sfx if p.in_bubble] or clean_non_sfx or plans

    source_median = _median([p.own_font_size for p in dialogue])
    if source_median is None:
        source_median = max(12.0, float(round((img_h + img_w) / 200.0)))

    probe_cap = max(_HARD_MIN_FONT_SIZE, int(round(source_median * _PAGE_SIZE_PROBE_MULT)))
    held_sizes: List[float] = []
    for p in dialogue:
        if p.in_bubble and p.bubble_field is not None:
            best_fs, _, _ = _binary_search_bubble_font(
                p,
                _HARD_MIN_FONT_SIZE,
                probe_cap,
                _PAGE_SIZE_PROBE_MARGIN_EM,
                config,
                resolve_center_fn,
            )
            if best_fs is not None and best_fs > 0:
                held_sizes.append(float(best_fs))
        else:
            fit_fs, _, _ = _binary_search_box_font(
                p,
                _HARD_MIN_FONT_SIZE,
                probe_cap,
                p.box_w * _FREE_TEXT_BOX_SLACK,
                p.box_h * _FREE_TEXT_BOX_SLACK,
                config,
                resolve_center_fn,
            )
            held_sizes.append(float(fit_fs))

    held_median = _median(held_sizes)
    if held_median is not None:
        page_size_f = min(
            max(held_median, source_median * _PAGE_SIZE_MIN_MULT),
            source_median * _PAGE_SIZE_MAX_MULT,
        )
    else:
        page_size_f = source_median
    page_size = max(_HARD_MIN_FONT_SIZE, int(round(page_size_f)))

    logger.debug(
        f"[PAGE_FONT] source_median={source_median:.1f}, held_median={held_median}, "
        f"page_size={page_size} (dialogue={len(dialogue)}/{len(plans)})"
    )

    # ------------------------------------------------------------------
    # Step 2: 逐块定字号（气泡内向 page_size 锚定 + 大字豁免 + NEAR=0.9 软下限；自由字不乱吹大）
    # ------------------------------------------------------------------
    for p in plans:
        if p.in_bubble and p.bubble_field is not None:
            target_fs = page_size
            margins = _COMFORT_MARGINS_EM

            # 拟声词（气泡内免过滤 SFX）：尊重其自身小字号，不强行拉大到 page_size；
            # 气泡内常规对白一律向 page_size 对齐（对齐 Koharu placement/mod.rs），避免省略号/窄假名
            # 检测字号偏低时把整格正常对白压成蚂蚁字。
            if p.is_sfx:
                target_fs = max(_HARD_MIN_FONT_SIZE, int(round(min(p.own_font_size, float(page_size)))))

            # 常规对白先按 page_size 逐级收紧留白试排
            fitted_fs: Optional[int] = None
            fitted_dst: Optional[np.ndarray] = None
            fitted_polys: List[np.ndarray] = []

            for margin_em in margins:
                ok, dst_pts, polys = _lines_fit_bubble(p, target_fs, margin_em, config, resolve_center_fn)
                if ok:
                    fitted_fs = target_fs
                    fitted_dst = dst_pts
                    fitted_polys = polys
                    break

            # 大字/标题豁免（对齐 Koharu size::lift）：
            # 若原文字号显著大于 page_size，且按 page_size 排布后占比 < EMPTY，抬回原字号
            if (
                not p.is_sfx
                and p.own_font_size > float(page_size) * _OVERSIZE_SOURCE_RATIO
                and fitted_fs is not None
                and _bubble_fill_extent_ratio(p, fitted_polys) < _EMPTY_FILL_RATIO
            ):
                own_cap = max(target_fs, int(round(p.own_font_size)))
                lifted_fs, lifted_dst, lifted_polys = _binary_search_bubble_font(
                    p, target_fs, own_cap, 0.125, config, resolve_center_fn
                )
                if lifted_fs is not None and lifted_fs > fitted_fs:
                    fitted_fs = lifted_fs
                    fitted_dst = lifted_dst
                    fitted_polys = lifted_polys
            # 宽敞独立气泡温和补满（对齐 Koharu PathFit::Best + inset 约束）：
            # 在保持宽裕留白（0.45em）下允许最多上浮至 1.08 * page_size，消除大椭圆发空感
            elif (
                not p.is_sfx
                and fitted_fs is not None
            ):
                roomy_cap = max(target_fs, int(round(float(page_size) * _ROOMY_MAX_MULT)))
                if roomy_cap > fitted_fs:
                    roomy_fs, roomy_dst, roomy_polys = _binary_search_bubble_font(
                        p, fitted_fs, roomy_cap, _ROOMY_MARGIN_EM, config, resolve_center_fn
                    )
                    if roomy_fs is not None and roomy_fs > fitted_fs and roomy_dst is not None:
                        fitted_fs = roomy_fs
                        fitted_dst = roomy_dst
                        fitted_polys = roomy_polys

            if fitted_fs is not None and fitted_dst is not None:
                p.chosen_font_size = int(fitted_fs)
                p.chosen_dst_points = fitted_dst
                p.line_polygons = fitted_polys
                continue

            # 放不下 target_fs：严格守住 bubble_mask 外轮廓，搜索下探至 1px（对齐旧版气泡最小字号）
            held_fs, held_dst, held_polys = _binary_search_bubble_font(
                p, _HARD_MIN_FONT_SIZE, target_fs, 0.0, config, resolve_center_fn
            )
            fitted_in_bubble = held_fs is not None and held_dst is not None

            # 若气泡下缘被遮挡/不对称（居中放不下或远低于 0.9 * target_fs），尝试切换 top 锚点在气泡内寻优
            near_floor = max(_HARD_MIN_FONT_SIZE, int(round(float(target_fs) * _NEAR_PAGE_RATIO)))
            if p.anchor_mode == "center" and (not fitted_in_bubble or int(held_fs) < near_floor):
                p.anchor_mode = "top"
                top_lo = (int(held_fs) + 1) if fitted_in_bubble else _HARD_MIN_FONT_SIZE
                top_fs, top_dst, top_polys = _binary_search_bubble_font(
                    p, top_lo, target_fs, 0.0, config, resolve_center_fn
                )
                min_gain = 0 if (not fitted_in_bubble or int(held_fs) < _MIN_FONT_SIZE) else 2
                if top_fs is not None and top_dst is not None and (not fitted_in_bubble or top_fs > int(held_fs) + min_gain):
                    held_fs, held_dst, held_polys = top_fs, top_dst, top_polys
                    fitted_in_bubble = True
                else:
                    p.anchor_mode = "center"

            # 若仍远低于 0.9 * target_fs（如气泡掩码在分格线处单侧截断导致 OCR 中心偏离掩码中心），
            # 再尝试以本块气泡掩码中心（优先仅做垂直于行方向的平移）在气泡内重新寻优。
            if p.bubble_local_center is not None and (not fitted_in_bubble or int(held_fs) < near_floor):
                base_cx, base_cy = float(p.region.center[0]), float(p.region.center[1])
                mcx, mcy = p.bubble_local_center
                raw_candidates = (
                    [(base_cx, mcy), (mcx, mcy)] if p.is_horizontal else [(mcx, base_cy), (mcx, mcy)]
                )
                candidates: List[Tuple[float, float]] = []
                for cand in raw_candidates:
                    if math.hypot(cand[0] - base_cx, cand[1] - base_cy) < 1.0:
                        continue
                    if any(math.hypot(cand[0] - prev[0], cand[1] - prev[1]) < 1.0 for prev in candidates):
                        continue
                    candidates.append(cand)

                prev_anchor = p.anchor_mode
                best_center: Optional[Tuple[float, float]] = None
                for cand in candidates:
                    if fitted_in_bubble and int(held_fs) >= target_fs:
                        break
                    p.anchor_mode = "center"
                    p.center_override = cand
                    try:
                        cand_lo = (int(held_fs) + 1) if fitted_in_bubble else _HARD_MIN_FONT_SIZE
                        cand_fs, cand_dst, cand_polys = _binary_search_bubble_font(
                            p, cand_lo, target_fs, 0.0, config, resolve_center_fn
                        )
                    finally:
                        p.anchor_mode = prev_anchor
                        p.center_override = best_center
                    min_gain = 0 if (not fitted_in_bubble or int(held_fs) < _MIN_FONT_SIZE) else 2
                    if (
                        cand_fs is not None
                        and cand_dst is not None
                        and cand_polys
                        and (not fitted_in_bubble or cand_fs > int(held_fs) + min_gain)
                    ):
                        # 禁止平移后的文本与同页其他区域的已排多边形或原始 OCR 框发生碰撞
                        cand_pad = float(cand_fs) * _COLLISION_INFLATE_EM
                        collides_peer = False
                        for other in plans:
                            if other.index == p.index:
                                continue
                            peer_polys = other.line_polygons or (
                                [other.ocr_polygon] if other.ocr_polygon is not None else []
                            )
                            if peer_polys and _polys_overlap(cand_polys, peer_polys, pad=cand_pad):
                                collides_peer = True
                                break
                        if collides_peer:
                            continue
                        old_fs = held_fs
                        held_fs, held_dst, held_polys = cand_fs, cand_dst, cand_polys
                        fitted_in_bubble = True
                        best_center = cand
                        logger.debug(
                            f"[PAGE_FONT] bubble-center region={p.index}: "
                            f"({base_cx:.1f},{base_cy:.1f})->({cand[0]:.1f},{cand[1]:.1f}), {old_fs} -> {cand_fs}"
                        )
                if best_center is not None:
                    p.anchor_mode = "center"
                    p.center_override = best_center

            if not fitted_in_bubble or held_fs is None or held_dst is None:
                # 极端退化情况（例如气泡掩码极端狭窄或锚点偏移出掩码）：以 1px 最小化越界
                held_fs = _HARD_MIN_FONT_SIZE
                held_dst, held_polys, _, _ = _measure_world_geometry(p, held_fs, config, resolve_center_fn)

            p.chosen_font_size = int(held_fs)
            p.chosen_dst_points = held_dst
            p.line_polygons = held_polys
        else:
            # 自由文字 / 拟声词（气泡外）：
            # 源字号接近 page_size 时向 page_size 靠拢，否则尊重自身源字号（绝不把短词吹到撑爆）
            if (
                not p.is_sfx
                and float(page_size) * _FREE_TEXT_ALIKE_LOW <= p.own_font_size <= float(page_size) * _FREE_TEXT_ALIKE_HIGH
            ):
                desired_fs = page_size
            else:
                desired_fs = max(_HARD_MIN_FONT_SIZE, int(round(p.own_font_size)))

            fit_fs, fit_dst, fit_polys = _binary_search_box_font(
                p,
                _HARD_MIN_FONT_SIZE,
                desired_fs,
                p.box_w * _FREE_TEXT_BOX_SLACK,
                p.box_h * _FREE_TEXT_BOX_SLACK,
                config,
                resolve_center_fn,
            )
            p.chosen_font_size = int(fit_fs)
            p.chosen_dst_points = fit_dst
            p.line_polygons = fit_polys

    # ------------------------------------------------------------------
    # Step 3: 全页逐行防重叠与防出界 clear()（先清碰撞再做 together 齐平，对齐 Koharu placement/mod.rs）
    # ------------------------------------------------------------------
    def _rank(plan: _RegionPlan) -> Tuple[int, float]:
        # 0: SFX, 1: 气泡外自由文字, 2: 气泡内对白（按面积大者先退让）
        tier = 0 if plan.is_sfx else (1 if not plan.in_bubble else 2)
        area = sum(
            float(cv2.contourArea(poly.astype(np.float32))) for poly in plan.line_polygons if poly.shape[0] >= 3
        )
        return (tier, -area)

    order = sorted(range(len(plans)), key=lambda i: _rank(plans[i]))
    for pi in order:
        p = plans[pi]
        if not p.line_polygons:
            continue
        pad = float(p.chosen_font_size) * _COLLISION_INFLATE_EM
        require_bubble_fit = (
            p.in_bubble
            and p.bubble_field is not None
            and _polys_in_bubble_strict(p.line_polygons, p.bubble_field)
        )
        # 气泡距离场本身已包含画幅零边约束；贴边出血气泡无需再叠加 2px 页边留白。
        base_page_margin = 0.0 if require_bubble_fit else 2.0

        def _make_clear_check(page_margin: float) -> Callable[[List[np.ndarray], float], bool]:
            def _check(polys: List[np.ndarray], cur_pad: float) -> bool:
                if not _polys_within_page(polys, img_w, img_h, margin=page_margin):
                    return False
                if require_bubble_fit and p.bubble_field is not None and not _polys_in_bubble_strict(polys, p.bubble_field):
                    return False
                for oi, other in enumerate(plans):
                    if oi == pi or not other.line_polygons:
                        continue
                    if _polys_overlap(polys, other.line_polygons, pad=cur_pad):
                        return False
                return True

            return _check

        is_clear_base = _make_clear_check(base_page_margin)
        if is_clear_base(p.line_polygons, pad):
            continue

        orig_anchor = p.anchor_mode
        orig_fs = p.chosen_font_size
        orig_center_override = p.center_override

        # 二分下限放开至 1px：始终找到最大的无重叠/不出界字号，避免卡在半字号导致直接保留越界原字号
        best_fs, best_dst, best_polys = _search_clear_font(
            p, orig_fs - 1, _HARD_MIN_FONT_SIZE, config, resolve_center_fn, is_clear_base
        )
        best_anchor = orig_anchor
        best_center_override = orig_center_override

        # 若当前块使用了 bubble-center 平移却引发碰撞，尝试撤回中心偏移回到原 OCR 框中心避让
        if orig_center_override is not None:
            p.center_override = None
            revert_candidates = (orig_anchor, "top") if orig_anchor == "center" else (orig_anchor, "center")
            try:
                for rev_anchor in revert_candidates:
                    p.anchor_mode = rev_anchor
                    r_fs, r_dst, r_polys = _search_clear_font(
                        p,
                        orig_fs,
                        _HARD_MIN_FONT_SIZE,
                        config,
                        resolve_center_fn,
                        is_clear_base,
                        try_hi_first=True,
                    )
                    if r_fs is not None and r_dst is not None and (best_fs is None or r_fs >= best_fs):
                        best_fs, best_dst, best_polys = r_fs, r_dst, r_polys
                        best_anchor = rev_anchor
                        best_center_override = None
                if best_fs is None and require_bubble_fit:
                    # 极端情况：原 OCR 中心略偏出截断气泡边缘，且在偏移中心无法无碰撞缩字；
                    # 宁可放宽严格气泡内约束回到原 OCR 中心，也绝不留在偏移位置叠压邻居。
                    def _is_clear_no_bubble(polys: List[np.ndarray], cur_pad: float) -> bool:
                        if not _polys_within_page(polys, img_w, img_h, margin=0.0):
                            return False
                        for oi, other in enumerate(plans):
                            if oi == pi or not other.line_polygons:
                                continue
                            if _polys_overlap(polys, other.line_polygons, pad=cur_pad):
                                return False
                        return True

                    for rev_anchor in revert_candidates:
                        p.anchor_mode = rev_anchor
                        r_fs, r_dst, r_polys = _search_clear_font(
                            p,
                            orig_fs,
                            _HARD_MIN_FONT_SIZE,
                            config,
                            resolve_center_fn,
                            _is_clear_no_bubble,
                            try_hi_first=True,
                        )
                        if r_fs is not None and r_dst is not None and (best_fs is None or r_fs > best_fs):
                            best_fs, best_dst, best_polys = r_fs, r_dst, r_polys
                            best_anchor = rev_anchor
                            best_center_override = None
            finally:
                p.anchor_mode = orig_anchor
                p.center_override = orig_center_override

        # 自由文字/SFX 在 top 锚点下若因贴顶边或紧贴上方文字被迫大幅缩字，尝试切换 center 锚点以保留可读字号
        center_trigger = max(_MIN_FONT_SIZE, int(round(float(orig_fs) * 0.75)))
        if (
            not p.in_bubble
            and orig_anchor == "top"
            and (best_fs is None or best_fs < center_trigger)
        ):
            p.anchor_mode = "center"
            try:
                c_fs, c_dst, c_polys = _search_clear_font(
                    p,
                    orig_fs,
                    _HARD_MIN_FONT_SIZE,
                    config,
                    resolve_center_fn,
                    is_clear_base,
                    try_hi_first=True,
                )
            finally:
                p.anchor_mode = orig_anchor
            if c_fs is not None and c_dst is not None and (best_fs is None or c_fs > best_fs):
                best_fs, best_dst, best_polys = c_fs, c_dst, c_polys
                best_anchor = "center"

        # 若仍仅因 2px 页边留白导致自由文字/SFX 被压到一半以下（如紧贴边缘的旋转框），放宽页边至 0px 重试
        tight_trigger = max(_MIN_FONT_SIZE, int(round(float(orig_fs) * 0.5)))
        if (
            not p.in_bubble
            and base_page_margin > 0.0
            and (best_fs is None or best_fs < tight_trigger)
        ):
            is_clear_tight = _make_clear_check(0.0)
            candidate_anchors = ("top", "center") if orig_anchor == "top" else (orig_anchor,)
            for cand_anchor in candidate_anchors:
                p.anchor_mode = cand_anchor
                try:
                    t_fs, t_dst, t_polys = _search_clear_font(
                        p,
                        orig_fs,
                        _HARD_MIN_FONT_SIZE,
                        config,
                        resolve_center_fn,
                        is_clear_tight,
                        try_hi_first=True,
                    )
                finally:
                    p.anchor_mode = orig_anchor
                if t_fs is not None and t_dst is not None and (best_fs is None or t_fs > best_fs):
                    best_fs, best_dst, best_polys = t_fs, t_dst, t_polys
                    best_anchor = cand_anchor

        if best_fs is not None and best_dst is not None:
            if best_center_override != orig_center_override:
                logger.debug(
                    f"[PAGE_FONT] clear region={p.index}: reverted center_override, "
                    f"anchor {orig_anchor}->{best_anchor}, {orig_fs} -> {best_fs}"
                )
            elif best_anchor != orig_anchor:
                logger.debug(
                    f"[PAGE_FONT] clear region={p.index}: anchor {orig_anchor}->{best_anchor}, {orig_fs} -> {best_fs}"
                )
            else:
                logger.debug(f"[PAGE_FONT] clear region={p.index}: {orig_fs} -> {best_fs}")
            p.anchor_mode = best_anchor
            p.center_override = best_center_override
            p.chosen_font_size = int(best_fs)
            p.chosen_dst_points = best_dst
            p.line_polygons = best_polys

    # ------------------------------------------------------------------
    # Step 4: 同连体气泡兄弟对齐 together()（在 clear 之后执行，确保因避让缩小的连体兄弟同步齐平）
    # ------------------------------------------------------------------
    groups: Dict[int, List[_RegionPlan]] = {}
    for p in plans:
        if p.in_bubble and not p.is_sfx and p.balloon_group_id > 0:
            groups.setdefault(p.balloon_group_id, []).append(p)

    for gid, members in groups.items():
        if len(members) < 2:
            continue
        for p in members:
            alike_sizes = [
                other.chosen_font_size
                for other in members
                if min(p.own_font_size, other.own_font_size)
                >= _ALIKE_SOURCE_RATIO * max(p.own_font_size, other.own_font_size)
            ]
            if not alike_sizes:
                continue
            least_fs = min(alike_sizes)
            # 防止同组中某侧因异常死板断行被压到极小而把旁边正常主气泡一起拖垮
            together_floor = max(_HARD_MIN_FONT_SIZE, int(round(float(page_size) * _TOGETHER_MIN_PAGE_RATIO)))
            target_align_fs = max(least_fs, min(p.chosen_font_size, together_floor))
            if p.chosen_font_size > target_align_fs:
                new_dst, new_polys, _, _ = _measure_world_geometry(p, target_align_fs, config, resolve_center_fn)
                if new_dst is not None and (
                    p.bubble_field is None or _polys_in_bubble_strict(new_polys, p.bubble_field)
                ):
                    logger.debug(
                        f"[PAGE_FONT] together group={gid} region={p.index}: {p.chosen_font_size} -> {target_align_fs}"
                    )
                    p.chosen_font_size = int(target_align_fs)
                    p.chosen_dst_points = new_dst
                    p.line_polygons = new_polys

    # ------------------------------------------------------------------
    # Step 5: 写回 region.font_size / anchor_modes / dst_points_list
    # ------------------------------------------------------------------
    for p in plans:
        if p.center_override is not None:
            p.region._page_font_center_override = p.center_override
        elif hasattr(p.region, "_page_font_center_override"):
            delattr(p.region, "_page_font_center_override")
        p.region.font_size = int(max(1, p.chosen_font_size))
        anchor_modes[p.index] = p.anchor_mode
        if p.chosen_dst_points is not None:
            dst_points_list[p.index] = p.chosen_dst_points
