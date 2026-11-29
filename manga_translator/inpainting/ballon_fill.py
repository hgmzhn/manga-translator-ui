"""纯色气泡填色与逐块修复辅助。"""
from typing import Dict, List, Tuple

import cv2
import numpy as np

from ..rendering.ballon_extractor import enlarge_window
from ..utils.bubble import calc_bbox_mask_overlap_ratio


MODEL_BUBBLE_SHRINK_RATIO = 0.02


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
        msk = cv2.resize(msk, (nw, nh), interpolation=cv2.INTER_NEAREST)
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
                                    inpaint_fn, text_regions=None) -> Tuple[np.ndarray, int]:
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
        result[ey1:ey2, ex1:ex2] = patch
        for label_idx in members:
            x1, y1, w, h, _ = map(int, stats[label_idx])
            remaining_view = remaining_mask[y1:y1 + h, x1:x1 + w]
            remaining_view[labels[y1:y1 + h, x1:x1 + w] == label_idx] = 0
        count += 1
    return result, count
