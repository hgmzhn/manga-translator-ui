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


def _canvas_bucket(longest_side: int, size_limit: int = 0) -> int:
    """
    选不小于 longest_side 的最小桶。

    size_limit 是用户的 inpainting_size，作为硬上限：逐块修复不能绕过它
    用更大的画布，否则设置里的「修复大小」在逐块模式下失效。
    """
    limit = int(size_limit) if size_limit and size_limit > 0 else 0
    buckets = [b for b in INPAINT_CANVAS_BUCKETS if not limit or b <= limit]
    if not buckets:
        # 上限比最小桶还小：直接把上限当画布，由 _pad_to_square 等比缩小
        return max(1, limit)
    for size in buckets:
        if longest_side <= size:
            return size
    return buckets[-1]


def _pad_to_square(crop: np.ndarray, msk: np.ndarray, canvas: int,
                   touch_edge: bool = False):
    """
    把裁窗塞进 canvas×canvas：超出的等比缩小，剩余部分补齐（不做无谓放大）。

    补齐方式按裁窗形状选：
    - 普通裁窗用 REFLECT_101 镜像，纹理连续、补出去的内容和边界接得上；
    - 小裁窗（短边不足画布 1/4）或裁窗已经贴住图像边缘时改用复制边缘
      （BORDER_REPLICATE）。这两种情况下镜像会把同一条笔画重复成多条平行
      笔画，模型会把重复出来的笔触当成真实网点/文字画进结果；复制只是把
      边缘背景延出去，不会凭空造出新笔画。
    掩码必须用同一模式同步补齐：填充区里的笔画如果没有掩码，模型会把它
    当成背景原样保留下来。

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
        # 缩小掩码不能丢笔画：最近邻会整行整列跳过，1px 竖线可能直接消失，
        # 而 remaining_mask 仍按原标签清除，于是字留下来却被标记成已修复。
        # 面积平均后取 >0 保住任何非零覆盖；必须先转 float32：uint8 下 OpenCV
        # 会对结果做整数舍入，2048→64 这种倍率里单个白像素的均值约 0.25，
        # 直接舍入成 0，后面的 >0 就再也捞不回来。
        msk = np.where(
            cv2.resize(msk.astype(np.float32), (nw, nh), interpolation=cv2.INTER_AREA) > 0,
            255, 0,
        ).astype(np.uint8)
        ch, cw = nh, nw

    pad_bottom, pad_right = canvas - ch, canvas - cw
    small = min(ch, cw) * 4 <= canvas
    mode = cv2.BORDER_REPLICATE if (small or touch_edge) else cv2.BORDER_REFLECT_101
    crop_sq = cv2.copyMakeBorder(crop, 0, pad_bottom, 0, 0, mode)
    crop_sq = cv2.copyMakeBorder(crop_sq, 0, 0, 0, pad_right, mode)
    msk_sq = cv2.copyMakeBorder(np.ascontiguousarray(msk), 0, pad_bottom, 0, 0, mode)
    msk_sq = cv2.copyMakeBorder(msk_sq, 0, 0, 0, pad_right, mode)
    return crop_sq, msk_sq, ch, cw


def _group_components_by_region(labels: np.ndarray, stats: np.ndarray,
                               text_regions, expand_ratio: float = 0.15) -> Dict[int, int]:
    """
    把落在同一个文本框（外扩 expand_ratio）里的连通块归到一组，等价于
    BallonsTranslator 按 text block 分块：一个气泡里的多行文字共用一次上下文，
    既少调用几次模型，也让模型看到同一气泡的完整背景。

    用并查集合并，而不是给每个连通块直接写一个组号：文本框可能互相重叠
    （外扩 15% 后更容易重叠），直接覆盖会让后一个框把前一个框已分好的块
    抢走——轻则分组抖动，重则两个不相干的气泡被并进同一组，裁窗暴涨、
    只能整体缩小，正好抵消逐块修复的收益。重叠框若指向同一处文字，
    并查集会把两组并起来，这才是正确语义。

    返回 {label_idx: group_id}，只包含成组的连通块；未命中的各自成组。
    组号取组内最小 label，保证结果与文本框遍历顺序无关。
    """
    num_labels = len(stats)
    parent = list(range(num_labels))

    def find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        # 小 label 当根，组号稳定
        if ra < rb:
            parent[rb] = ra
        else:
            parent[ra] = rb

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
            for idx in members[1:]:
                union(members[0], idx)

    group_of: Dict[int, int] = {}
    for idx in range(1, num_labels):
        root = find(idx)
        if root != idx:
            group_of[idx] = root
    return group_of


async def inpaint_regions_per_block(img: np.ndarray, remaining_mask: np.ndarray,
                                    inpaint_fn, text_regions=None,
                                    size_limit: int = 0) -> Tuple[np.ndarray, int]:
    """
    逐块修复：将填色后优化蒙版的每个孤立连通块，
    按自身外接框裁 2 倍窗口单独修复再贴回。

    与整页修复的差异：
    - 逐块小窗口内掩码占比大，LaMa 修复质量远好于整页长条掩码（整页会留文字鬼影）
    - 每次只传入当前连通块的优化蒙版，不受文本行框和邻近蒙版影响
    - 图与掩码一起补齐成正方形：给模型足够上下文；掩码同步补齐，
      否则补出来的文字没有掩码，模型会照着补边内容把文字原样画回来
    - 同一文本框内的多行连通块合为一组（BT 的按 text block 分块）
    - 所有裁窗补到固定尺寸桶后再推理，避免逐块产生几十种张量尺寸

    Args:
        inpaint_fn: async (crop, mask) -> inpainted crop
        text_regions: 可选，用于把同一气泡内的连通块合并
        size_limit: 可选，用户的 inpainting_size，作为画布硬上限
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
        canvas = _canvas_bucket(max(ex2 - ex1, ey2 - ey1), size_limit)
        # enlarge_window 把端点夹在 0..im_w-1 / 0..im_h-1，右边和下边要按 -1 判断
        touch_edge = ex1 <= 0 or ey1 <= 0 or ex2 >= im_w - 1 or ey2 >= im_h - 1
        blocks.append((canvas, (ex1, ey1, ex2, ey2), members, touch_edge))
    blocks.sort(key=lambda item: item[0])

    count = 0
    for canvas, (ex1, ey1, ex2, ey2), members, touch_edge in blocks:
        block_sel = np.isin(labels[ey1:ey2, ex1:ex2], members)
        msk = np.where(block_sel, 255, 0).astype(np.uint8)
        crop = result[ey1:ey2, ex1:ex2].copy()
        crop_sq, msk_sq, ch, cw = _pad_to_square(crop, msk, canvas, touch_edge)
        out = await inpaint_fn(crop_sq, msk_sq)
        patch = out[:ch, :cw]
        if patch.shape[:2] != crop.shape[:2]:
            patch = cv2.resize(patch, (crop.shape[1], crop.shape[0]), interpolation=cv2.INTER_LINEAR)
        # 只回写本组选中的像素。整块贴回会把未选中背景也过一遍缩放重采样，
        # 裁窗超过画布桶时线稿和网点会被磨糊；重叠裁窗还会覆盖别组已修好的结果。
        target = result[ey1:ey2, ex1:ex2]
        target[block_sel] = patch[block_sel]
        for label_idx in members:
            x1, y1, w, h, _ = map(int, stats[label_idx])
            remaining_view = remaining_mask[y1:y1 + h, x1:x1 + w]
            remaining_view[labels[y1:y1 + h, x1:x1 + w] == label_idx] = 0
        count += 1
    return result, count
