"""纯色气泡填色与逐块修复辅助。"""
import logging
import os
from typing import Dict, List, Tuple

import cv2
import numpy as np

from ..rendering.ballon_extractor import enlarge_window
from ..utils.bubble import calc_bbox_mask_overlap_ratio

logger = logging.getLogger(__name__)


MODEL_BUBBLE_SHRINK_RATIO = 0.02

# 检测框常常只是一条细长笔画时，比例外扩几乎不涨；额外补足绝对边距，
# 否则裁窗落在气泡内部、看不到闭合边界，轮廓推导必然失败
LOCAL_BALLOON_MIN_PAD = 48
LOCAL_BALLOON_PAD_RATIO = 0.8
# 背景纯度阈值：非文字像素相对中位色的最大通道标准差
UNIFORM_STD_THRESHOLD = 7.0
UNIFORM_STD_THRESHOLD_NOISE = 10.0
# 太小的连通块不值得单独推导气泡（噪点、标点）
MIN_BALLOON_FILL_AREA = 12


def _balloon_window(x1: int, y1: int, x2: int, y2: int, im_w: int, im_h: int):
    """
    局部裁窗：先按比例外扩，再补足绝对边距，保证气泡边界能进画面。
    细长检测框（手写拟声词常被框成一条竖笔画）只靠比例外扩是没用的。
    """
    w, h = x2 - x1, y2 - y1
    pad_x = max(int(round(w * LOCAL_BALLOON_PAD_RATIO)), LOCAL_BALLOON_MIN_PAD)
    pad_y = max(int(round(h * LOCAL_BALLOON_PAD_RATIO)), LOCAL_BALLOON_MIN_PAD)
    return (max(0, x1 - pad_x), max(0, y1 - pad_y),
            min(im_w, x2 + pad_x), min(im_h, y2 + pad_y))


def _dominant_color(rgb_pixels: np.ndarray, bins: int = 8):
    """取主色（量化后出现次数最多的一档），返回 (颜色, 占比)。"""
    quant = (rgb_pixels // bins * bins).astype(np.int16)
    # 三个通道都要先转 int32 再移位：绿色 >=128 时 128<<8 会超出 int16 范围回绕，
    # 不同颜色可能编码成同一个值，主色判错。
    codes = (
        (quant[:, 0].astype(np.int32) << 16)
        | (quant[:, 1].astype(np.int32) << 8)
        | quant[:, 2].astype(np.int32)
    )
    values, counts = np.unique(codes, return_counts=True)
    best = values[int(np.argmax(counts))]
    chosen = codes == best
    return np.median(rgb_pixels[chosen], axis=0), float(counts.max()) / float(codes.size)


def _uniform_region_around_strokes(crop: np.ndarray, msk: np.ndarray,
                                   ring_px: int = 8, edge_px: int = 3,
                                   color_tol: int = 16,
                                   min_dominant_share: float = 0.2,
                                   min_ring_consistency: float = 0.85):
    """
    判断笔画外圈是否有明确底色，并按同色区域生长出“这个气泡的内部”。

    为什么不用 BT 的 Canny 轮廓法：手写拟声词的笔画常常紧贴气泡边缘，
    `canny & ~mask` 会把气泡轮廓切出缺口，闭合轮廓就找不到了。
    这里改成外圈取主色 + 同色连通生长，对黑底白字、白底黑字都成立，
    而且能顺带覆盖同一气泡里**没被检测到**的其他文字。

    Args:
        crop: 局部裁窗（RGB）
        msk: 裁窗坐标下的笔画掩码（>0 为文字）
    Returns:
        (fill_mask, base_color)；外圈没有明确底色时返回 (None, None)
    """
    if msk is None or not np.any(msk > 0):
        return None, None

    binary = np.where(msk > 0, 255, 0).astype(np.uint8)
    inner = cv2.dilate(binary, cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * edge_px + 1, 2 * edge_px + 1)))
    outer = cv2.dilate(binary, cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * ring_px + 1, 2 * ring_px + 1)))
    ring = cv2.bitwise_and(outer, 255 - inner)
    ring_pixels = crop[ring > 0]
    if ring_pixels.size == 0:
        return None, None

    base, share = _dominant_color(ring_pixels)
    if share < min_dominant_share:
        # 外圈颜色很杂，多半是压在画面/网点上的字，交给修复模型
        return None, None

    # 主色占 20% 只说明"有一块明显的颜色"，不代表底色就是它。文字压在黑白两块
    # 背景上时白色常占多数，此时无条件把笔画周围填白会把黑色背景一起涂平，
    # 所以还要看外圈整体是否真的接近这个颜色。
    ring_delta = np.abs(
        ring_pixels.astype(np.int16) - base.astype(np.int16)
    ).max(axis=1)
    consistency = float(np.count_nonzero(ring_delta <= color_tol)) / float(
        ring_pixels.shape[0]
    )
    if consistency < min_ring_consistency:
        return None, None

    diff = np.abs(crop.astype(np.int16) - base.astype(np.int16)).max(axis=2)
    # 边缘当作屏障，否则白底气泡会和画面里的白色区域连成一片，区域一路漏出去
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    edges = cv2.dilate(cv2.Canny(gray, 60, 160, L2gradient=True), np.ones((3, 3), np.uint8))
    similar = np.where((diff <= color_tol) & (edges == 0), 1, 0).astype(np.uint8)
    _, label_map = cv2.connectedComponents(similar, connectivity=8)
    seed_labels = [int(v) for v in np.unique(label_map[ring > 0]) if v != 0]
    if not seed_labels:
        return None, None

    region = np.isin(label_map, seed_labels)
    # 同色区域必须明显大于笔画本身，否则说明只是零星同色像素，
    # 填出来的色块会和周围脱节
    if float(np.count_nonzero(region)) < 0.8 * float(np.count_nonzero(inner)):
        return None, None

    return (region | (inner > 0)), base


def solid_fill_uniform_balloons(
    img: np.ndarray,
    remaining_mask: np.ndarray,
    mask_tight: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, int]:
    """
    气泡模型未命中时的兜底：按待修复蒙版的连通块逐个裁窗，判断笔画外圈是否为纯色，
    是就直接用底色填掉（含同一气泡里漏检的文字），完全跳过修复模型。

    这一路专门解决“气泡内原文擦掉后还留黑色残影”：反色气泡（黑底白字）、
    手写拟声词这类位置，精修蒙版往往只盖住笔画中心，交给 LaMa 会把周围的黑/白
    继续抹进洞里，于是留下鬼影。纯色填充没有这个问题，而且不花显存。

    Returns:
        (filled_img, remaining_mask, filled_region_count)
    """
    filled = img.copy()
    rgb = filled[:, :, :3] if filled.ndim == 3 and filled.shape[2] == 4 else filled
    remaining = remaining_mask.copy()
    im_h, im_w = rgb.shape[:2]
    tight_bin = np.where(mask_tight >= 127, 255, 0).astype(np.uint8)
    filled_count = 0

    # 按连通块处理：一个检测框可能横跨好几个气泡（手写拟声词常被并成一框）
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(
        np.where(remaining > 0, 1, 0).astype(np.uint8), connectivity=8)

    for idx in range(1, num_labels):
        x1, y1, w, h, area = [int(v) for v in stats[idx]]
        if area < MIN_BALLOON_FILL_AREA or w <= 0 or h <= 0:
            continue
        x2, y2 = x1 + w, y1 + h

        ex1, ey1, ex2, ey2 = _balloon_window(x1, y1, x2, y2, im_w, im_h)
        if ex2 <= ex1 or ey2 <= ey1:
            continue
        crop = rgb[ey1:ey2, ex1:ex2]
        msk = np.zeros(crop.shape[:2], dtype=np.uint8)
        msk[y1 - ey1:y2 - ey1, x1 - ex1:x2 - ex1] = tight_bin[y1:y2, x1:x2]
        if not np.any(msk > 0):
            continue

        fill_sel, base = _uniform_region_around_strokes(crop, msk)
        if fill_sel is None:
            logger.debug("[balloon-fill] block %s window=%s -> surroundings not uniform, leave to model",
                         (x1, y1, x2, y2), crop.shape[:2])
            continue

        crop[fill_sel] = np.clip(np.round(base), 0, 255).astype(np.uint8)
        rem_win = remaining[ey1:ey2, ex1:ex2]
        rem_win[fill_sel] = 0
        filled_count += 1

    return filled, remaining, filled_count


def solid_fill_pure_bubbles(
    img: np.ndarray,
    mask: np.ndarray,
    text_regions: List,
    mask_tight: np.ndarray,
    bubble_mask: np.ndarray,
    overlap_threshold: float,
) -> Tuple[np.ndarray, np.ndarray, int]:
    """
    对匹配的纯色气泡，只在修复蒙版与气泡蒙版的交集内直接用背景中位色填充，避免覆盖修复蒙版之外的气泡内容。

    Args:
        img: RGB 或 RGBA 工作图
        mask: 精修（膨胀）后的修复掩码，与 img 同高宽；填色区域会从中清零
        text_regions: 文本区域列表，用现有模型气泡重叠逻辑选择对应气泡
        mask_tight: 膨胀后的原始文字蒙版，仅用于从气泡中扣除文字像素、采样背景色
        bubble_mask: 已按比例内缩的气泡模型输出蒙版，用于识别匹配的气泡连通块
        overlap_threshold: 文本框位于模型气泡内的最小重叠率

    Returns:
        (filled_img, remaining_mask, filled_region_count)，不修改输入。
    """
    filled_img = img.copy()
    remaining_mask = mask.copy()
    rgb = filled_img[:, :, :3] if filled_img.ndim == 3 and filled_img.shape[2] == 4 else filled_img
    tight_bin = np.where(mask_tight >= 127, 255, 0).astype(np.uint8)
    bubble_bin = np.where(bubble_mask > 0, 255, 0).astype(np.uint8)
    if not np.any(bubble_bin):
        return filled_img, remaining_mask, 0

    num_labels, label_map = cv2.connectedComponents(
        np.where(bubble_bin > 0, 1, 0).astype(np.uint8),
        connectivity=8,
    )
    overlap_threshold = max(0.0, min(float(overlap_threshold), 1.0))

    region_bboxes = []
    for region in text_regions:
        try:
            x1, y1, x2, y2 = [int(round(float(v))) for v in region.xyxy]
        except Exception:
            continue
        if x2 > x1 and y2 > y1:
            region_bboxes.append((x1, y1, x2 - x1, y2 - y1))

    filled_regions = set()
    for label_idx in range(1, num_labels):
        region_bubble = np.where(label_map == label_idx, 255, 0).astype(np.uint8)
        matched_regions = {
            idx for idx, bbox in enumerate(region_bboxes)
            if calc_bbox_mask_overlap_ratio(bbox, region_bubble) >= overlap_threshold
        }
        if not matched_regions:
            continue

        non_text_mask = cv2.bitwise_and(region_bubble, 255 - tight_bin)
        non_text_px = rgb[non_text_mask > 0]
        if not non_text_px.size:
            continue
        average_bg_color = np.median(non_text_px, axis=0)
        std_rgb = np.std(non_text_px - average_bg_color, axis=0)
        inpaint_thresh = 7 if np.std(std_rgb) > 1 else 10
        if np.max(std_rgb) >= inpaint_thresh:
            continue

        # 气泡蒙版只负责识别候选气泡；实际填色严格限制在修复蒙版内。
        fill_region = (region_bubble > 0) & (mask > 0)
        if not np.any(fill_region):
            continue
        rgb[fill_region] = np.clip(np.round(average_bg_color), 0, 255).astype(np.uint8)
        remaining_mask[fill_region] = 0
        filled_regions.update(matched_regions)

    return filled_img, remaining_mask, len(filled_regions)


# 逐块修复的固定画布尺寸桶。
# 每个裁窗按最近的桶补成正方形，把模型输入张量尺寸收敛到常数个。
# 原因：ROCm/MIOpen 每遇到一个新的输入尺寸都要重新 autotune 并编译卷积算子，
# 实测每个新尺寸约 8s；不设桶时一页 12 个连通块就是 12 种尺寸，逐块修复
# 反而比整页一次推理慢数倍。CUDA 上同样受益（cudnn plan 数量收敛）。
INPAINT_CANVAS_BUCKETS = (256, 384, 512, 768, 1024)


def _canvas_bucket(longest_side: int) -> int:
    for size in INPAINT_CANVAS_BUCKETS:
        if longest_side <= size:
            return size
    return INPAINT_CANVAS_BUCKETS[-1]


def _pad_to_square(crop: np.ndarray, msk: np.ndarray, canvas: int):
    """
    把裁窗塞进 canvas×canvas：超出的等比缩小，剩余部分反射补齐（不做无谓放大）。

    返回 (crop_sq, msk_sq, content_h, content_w)，content_* 是缩小后的有效内容尺寸，
    贴回时用它裁掉补边。
    """
    ch, cw = crop.shape[:2]
    longest = max(ch, cw)
    if longest > canvas:
        scale = canvas / float(longest)
        nw = max(1, int(round(cw * scale)))
        nh = max(1, int(round(ch * scale)))
        crop = cv2.resize(crop, (nw, nh), interpolation=cv2.INTER_AREA)
        # 掩码缩小不能丢笔画：最近邻会整行整列跳过，1px 竖线可能直接消失，
        # 而 remaining_mask 仍按原标签清除，于是字留下来却被标记成已修复。
        # 面积平均后取 >0，任何原本是白的像素都会保留。
        msk = np.where(
            cv2.resize(msk, (nw, nh), interpolation=cv2.INTER_AREA) > 0, 255, 0
        ).astype(np.uint8)
        ch, cw = nh, nw

    pad_bottom, pad_right = canvas - ch, canvas - cw
    # 掩码同步反射：镜像出来的文字没有掩码，模型会照着镜像把文字原样画回来
    mode_y = cv2.BORDER_REFLECT_101 if pad_bottom < ch else cv2.BORDER_REPLICATE
    mode_x = cv2.BORDER_REFLECT_101 if pad_right < cw else cv2.BORDER_REPLICATE
    crop_sq = cv2.copyMakeBorder(crop, 0, pad_bottom, 0, 0, mode_y)
    crop_sq = cv2.copyMakeBorder(crop_sq, 0, 0, 0, pad_right, mode_x)
    msk_sq = cv2.copyMakeBorder(np.ascontiguousarray(msk), 0, pad_bottom, 0, 0, mode_y)
    msk_sq = cv2.copyMakeBorder(msk_sq, 0, 0, 0, pad_right, mode_x)
    return crop_sq, msk_sq, ch, cw


def _group_components_by_region(labels: np.ndarray, stats: np.ndarray,
                               text_regions, expand_ratio: float = 0.15) -> Dict[int, int]:
    """
    把落在同一个文本框（外扩 expand_ratio）里的连通块归到一组，等价于
    BallonsTranslator 按 text block 分块：一个气泡里的多行文字共用一次上下文，
    既少调用几次模型，也让模型看到同一气泡的完整背景。
    返回 {label_idx: group_id}，未命中的连通块各自成组。
    """
    group_of: Dict[int, int] = {}
    num_labels = len(stats)
    if text_regions:
        for region in text_regions:
            try:
                x1, y1, x2, y2 = [float(v) for v in region.xyxy]
            except Exception:
                continue
            if x2 <= x1 or y2 <= y1:
                continue
            ex = (x2 - x1) * expand_ratio
            ey = (y2 - y1) * expand_ratio
            rx1, ry1, rx2, ry2 = x1 - ex, y1 - ey, x2 + ex, y2 + ey
            members = []
            for idx in range(1, num_labels):
                sx, sy, sw, sh, area = stats[idx]
                if area <= 0:
                    continue
                cx, cy = sx + sw / 2.0, sy + sh / 2.0
                if rx1 <= cx <= rx2 and ry1 <= cy <= ry2:
                    members.append(idx)
            if len(members) > 1:
                group_id = min(members)
                for idx in members:
                    group_of.setdefault(idx, group_id)
                for idx in members:
                    if group_of[idx] != group_id:
                        group_of[idx] = group_id
    return group_of


async def inpaint_regions_per_block(img: np.ndarray, remaining_mask: np.ndarray,
                                    inpaint_fn, text_regions=None,
                                    max_canvas: int = 0) -> Tuple[np.ndarray, int]:
    """
    逐块修复：将填色后优化蒙版的每个孤立连通块，
    按自身外接框裁 2 倍窗口单独修复再贴回。

    与整页修复的差异：
    - 逐块小窗口内掩码占比大，LaMa 修复质量远好于整页长条掩码（整页会留文字鬼影）
    - 每次只传入当前连通块的优化蒙版，不受文本行框和邻近蒙版影响
    - 图与掩码一起反射补成正方形：给模型足够上下文；掩码同步反射，
      否则镜像出来的文字没有掩码，模型会照着镜像把文字原样画回来
    - 同一文本框内的多行连通块合为一组（BT 的按 text block 分块）
    - 所有裁窗补到固定尺寸桶后再推理，避免逐块产生几十种张量尺寸

    Args:
        inpaint_fn: async (crop, mask) -> inpainted crop
        text_regions: 可选，用于把同一气泡内的连通块合并
    Returns:
        (result_img, inpainted_block_count)。img 不被修改；
        remaining_mask 会被原地清零已修复连通块。
    """
    result = img.copy()
    im_h, im_w = result.shape[:2]
    mask_bin = np.where(remaining_mask > 0, 255, 0).astype(np.uint8)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask_bin, connectivity=8)
    if num_labels <= 1:
        return result, 0

    group_of = _group_components_by_region(labels, stats, text_regions)
    groups: Dict[int, list] = {}
    for label_idx in range(1, num_labels):
        if stats[label_idx][4] <= 0:
            continue
        groups.setdefault(group_of.get(label_idx, label_idx), []).append(label_idx)

    # 按画布桶排序：同尺寸的调用连在一起，MIOpen/cuDNN 计划只编译一次
    blocks = []
    for members in groups.values():
        xs1 = min(int(stats[i][0]) for i in members)
        ys1 = min(int(stats[i][1]) for i in members)
        xs2 = max(int(stats[i][0]) + int(stats[i][2]) for i in members)
        ys2 = max(int(stats[i][1]) + int(stats[i][3]) for i in members)
        ex1, ey1, ex2, ey2 = enlarge_window([xs1, ys1, xs2, ys2], im_w, im_h, ratio=2.0)
        if ex2 <= ex1 or ey2 <= ey1:
            continue
        canvas = _canvas_bucket(max(ex2 - ex1, ey2 - ey1))
        if max_canvas and canvas > max_canvas:
            canvas = max_canvas
        blocks.append((canvas, (ex1, ey1, ex2, ey2), members))
    blocks.sort(key=lambda item: item[0])

    count = 0
    for canvas, (ex1, ey1, ex2, ey2), members in blocks:
        block_sel = np.isin(labels[ey1:ey2, ex1:ex2], members)
        msk = np.where(block_sel, 255, 0).astype(np.uint8)
        crop = result[ey1:ey2, ex1:ex2].copy()
        crop_sq, msk_sq, ch, cw = _pad_to_square(crop, msk, canvas)
        out = await inpaint_fn(crop_sq, msk_sq)
        patch = out[:ch, :cw]
        if patch.shape[:2] != crop.shape[:2]:
            patch = cv2.resize(patch, (crop.shape[1], crop.shape[0]), interpolation=cv2.INTER_LINEAR)
        # 只回写本组选中的像素。整块贴回会把未选中背景也过一遍缩放重采样，
        # 裁窗长边超过画布上限时线稿和网点会被磨糊。
        target = result[ey1:ey2, ex1:ex2]
        target[block_sel] = patch[block_sel]
        for label_idx in members:
            x1, y1, w, h, _ = map(int, stats[label_idx])
            remaining_view = remaining_mask[y1:y1 + h, x1:x1 + w]
            remaining_view[labels[y1:y1 + h, x1:x1 + w] == label_idx] = 0
        count += 1
    return result, count
