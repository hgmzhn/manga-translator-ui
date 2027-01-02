"""纯色气泡填色与逐块修复辅助。"""
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np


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
    if not np.any(bubble_mask > 0):
        return filled_img, remaining_mask, 0

    num_labels, label_map, stats, _ = cv2.connectedComponentsWithStats(
        (bubble_mask > 0).astype(np.uint8),
        connectivity=8,
    )
    overlap_threshold = max(0.0, min(float(overlap_threshold), 1.0))
    img_h, img_w = label_map.shape[:2]

    region_bboxes = []
    for region in text_regions:
        try:
            x1, y1, x2, y2 = [int(round(float(v))) for v in region.xyxy]
        except Exception:
            continue
        if x2 > x1 and y2 > y1:
            clamped_x1 = max(x1, 0)
            clamped_y1 = max(y1, 0)
            clamped_x2 = min(x2, img_w)
            clamped_y2 = min(y2, img_h)
            denom = max(float((x2 - x1) * (y2 - y1)), 1.0)
            region_bboxes.append((clamped_x1, clamped_y1, clamped_x2, clamped_y2, denom))

    filled_regions = set()
    for label_idx in range(1, num_labels):
        lx, ly, lw, lh, area = map(int, stats[label_idx])
        if area <= 0 or lw <= 0 or lh <= 0:
            continue
        lx2, ly2 = lx + lw, ly + lh
        local_bubble = label_map[ly:ly2, lx:lx2] == label_idx

        matched_regions = set()
        for idx, (bx1, by1, bx2, by2, denom) in enumerate(region_bboxes):
            ix1 = max(bx1, lx)
            iy1 = max(by1, ly)
            ix2 = min(bx2, lx2)
            iy2 = min(by2, ly2)
            if ix2 > ix1 and iy2 > iy1:
                overlap = (
                    np.count_nonzero(local_bubble[iy1 - ly:iy2 - ly, ix1 - lx:ix2 - lx])
                    / denom
                )
            else:
                overlap = 0.0
            if overlap >= overlap_threshold:
                matched_regions.add(idx)
        if not matched_regions:
            continue

        local_non_text = local_bubble & (mask_tight[ly:ly2, lx:lx2] < 127)
        rgb_roi = rgb[ly:ly2, lx:lx2]
        non_text_px = rgb_roi[local_non_text]
        if not non_text_px.size:
            continue
        average_bg_color = np.median(non_text_px, axis=0)
        std_rgb = np.std(non_text_px - average_bg_color, axis=0)
        inpaint_thresh = 7 if np.std(std_rgb) > 1 else 10
        if np.max(std_rgb) >= inpaint_thresh:
            continue

        # 气泡蒙版只负责识别候选气泡；实际填色严格限制在修复蒙版内。
        local_fill = local_bubble & (mask[ly:ly2, lx:lx2] > 0)
        if not np.any(local_fill):
            continue
        rgb_roi[local_fill] = np.clip(np.round(average_bg_color), 0, 255).astype(np.uint8)
        remaining_mask[ly:ly2, lx:lx2][local_fill] = 0
        filled_regions.update(matched_regions)

    return filled_img, remaining_mask, len(filled_regions)


# 逐块修复的固定画布尺寸桶（仅在 ROCm 等动态尺寸编译开销极大的后端启用）。
# 原因：ROCm/MIOpen 每遇到一个新的输入尺寸都要重新 autotune 并编译卷积算子，
# 实测每个新尺寸约 8s；不设桶时一页十几个连通块逐块重编译反而比整页慢数倍。
# 桶上限放开至 2048（仍受用户 inpainting_size 约束），避免默认 2048 档位下的
# 高清裁窗被硬压到 1024 再放大变糊。CUDA/MPS/CPU 动态尺寸开销低，保持自然矩形。
INPAINT_CANVAS_BUCKETS = (256, 384, 512, 768, 1024, 1536, 2048)

# 同文本框合并的紧凑度上限：合并后外接框面积不能超过各子块外接框面积和的该倍数，
# 防止把斜向/分散拟声词或纯色填充后留在气泡四角的残余碎块揉成一个超大裁窗。
PER_BLOCK_MERGE_MAX_AREA_BLOAT = 2.5

# 逐块修复上下文与窗口合并预算：
# - 上下文边距按文字块几何均长 sqrt(w*h) 自适应缩放，兼顾低分图（保持掩码占比避免 LaMa 鬼影）
#   与高分图/细长竖排（提供充足真实背景，贴页边/分镜边时不对称砍短另一侧）；
# - 同分镜内重叠裁窗在像素与边长预算内自动合并，减少重复推理并保持邻块背景连贯；
# - 无分镜框时仅合并本体相近的块，避免低分辨率整页退化成整页修复。
PER_BLOCK_CONTEXT_RATIO = 0.5
PER_BLOCK_MIN_CONTEXT_PX = 32
PER_BLOCK_MAX_CONTEXT_PX = 384
PER_BLOCK_LARGE_BLOCK_MIN_PAD_PX = 64
PER_BLOCK_NO_PANEL_MERGE_MAX_GAP_PX = 128
PER_BLOCK_MERGE_BASE_AREA = 1 << 20        # 1 MP 基准合并面积上限（适用于 <=1024 档位）
PER_BLOCK_MERGE_MAX_AREA = 2 * (1 << 20)   # 2 MP 上限（高分图 2048 档位允许邻近行合并）
PER_BLOCK_DEFAULT_MERGE_SIDE_CAP = 2048
PER_BLOCK_MIN_PANEL_AREA_RATIO = 1.5
# 局部 CNN 修复器（LaMa / AOT，训练尺度 512px）的逐块单边上限：
# 4K/5K 原图若按 1:1（1500~2048px）把单个大字洞送入 LaMa，洞宽会超出卷积感受野导致线条模糊/色偏；
# 钳至 768 既保持普通分辨率 1:1 清晰度，又把 5K 大洞落回模型有效感受野，同时大幅提速降显存。
PER_BLOCK_CNN_MAX_SIDE = 768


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


def _downscale_crop_and_mask(
    crop: np.ndarray,
    msk: np.ndarray,
    max_side: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    当裁窗最长边超过 max_side 时等比缩小图像与掩码（不放大）。

    缩小掩码不能丢笔画：最近邻会整行整列跳过，1px 竖线可能直接消失，
    而 remaining_mask 仍按原标签清除，于是字留下来却被标记成已修复。
    面积平均后取 >0 保住任何非零覆盖；必须先转 float32：uint8 下 OpenCV
    会对结果做整数舍入，2048→64 这种倍率里单个白像素的均值约 0.25，
    直接舍入成 0，后面的 >0 就再也捞不回来。
    """
    ch, cw = crop.shape[:2]
    longest = max(ch, cw)
    if max_side <= 0 or longest <= max_side:
        return crop, msk
    scale = max_side / float(longest)
    nw = max(1, int(round(cw * scale)))
    nh = max(1, int(round(ch * scale)))
    crop_small = cv2.resize(crop, (nw, nh), interpolation=cv2.INTER_AREA)
    msk_small = np.where(
        cv2.resize(msk.astype(np.float32), (nw, nh), interpolation=cv2.INTER_AREA) > 0,
        255, 0,
    ).astype(np.uint8)
    return crop_small, msk_small


def _pad_to_square(crop: np.ndarray, msk: np.ndarray, canvas: int):
    """
    把裁窗塞进 canvas×canvas：超出的等比缩小，剩余部分镜像补齐（不做无谓放大）。

    主要用于 ROCm 固定画布桶模式（减少 MIOpen 动态尺寸重编译）：
    - 使用 BORDER_REFLECT 同步补齐图像与掩码，避免单像素边缘被拉成横贯条纹；
    - 与 BORDER_REFLECT_101 不同，BORDER_REFLECT 在宽/高为 1px 时也能安全工作；
    - 掩码同步镜像，避免补边中出现的文字被模型当成背景原样保留。

    返回 (crop_sq, msk_sq, content_h, content_w)，content_* 是缩小后的有效内容尺寸，
    贴回时用它裁掉补边。
    """
    crop, msk = _downscale_crop_and_mask(crop, msk, canvas)
    ch, cw = crop.shape[:2]
    pad_bottom, pad_right = canvas - ch, canvas - cw
    if pad_bottom == 0 and pad_right == 0:
        return crop, np.ascontiguousarray(msk), ch, cw
    crop_sq = cv2.copyMakeBorder(crop, 0, pad_bottom, 0, pad_right, cv2.BORDER_REFLECT)
    msk_sq = cv2.copyMakeBorder(
        np.ascontiguousarray(msk), 0, pad_bottom, 0, pad_right, cv2.BORDER_REFLECT
    )
    return crop_sq, msk_sq, ch, cw


def _normalize_panels(
    panels: Optional[Iterable[Sequence[float]]],
    im_w: int,
    im_h: int,
) -> List[Tuple[int, int, int, int]]:
    """将分镜框规范化为页面内整数 (x1, y1, x2, y2) 并去重。"""
    if not panels or im_w <= 0 or im_h <= 0:
        return []
    seen = set()
    normalized: List[Tuple[int, int, int, int]] = []
    for panel in panels:
        try:
            px1, py1, px2, py2 = [float(v) for v in panel[:4]]
        except Exception:
            continue
        if not np.isfinite([px1, py1, px2, py2]).all():
            continue
        x1 = max(0, min(im_w, int(np.floor(min(px1, px2)))))
        y1 = max(0, min(im_h, int(np.floor(min(py1, py2)))))
        x2 = max(0, min(im_w, int(np.ceil(max(px1, px2)))))
        y2 = max(0, min(im_h, int(np.ceil(max(py1, py2)))))
        if x2 <= x1 or y2 <= y1:
            continue
        rect = (x1, y1, x2, y2)
        if rect not in seen:
            seen.add(rect)
            normalized.append(rect)
    return normalized


def _assign_panel(
    bbox: Tuple[int, int, int, int],
    panels: Sequence[Tuple[int, int, int, int]],
) -> Optional[Tuple[int, int, int, int]]:
    """为文字块选择所属分镜；跨分镜/页边空白或过紧的误检框返回 None（退回整页边界）。"""
    if not panels:
        return None
    x1, y1, x2, y2 = bbox
    block_area = max(1, (x2 - x1) * (y2 - y1))
    cx = (x1 + x2) * 0.5
    cy = (y1 + y2) * 0.5

    best_key = None
    best_panel = None
    for panel in panels:
        px1, py1, px2, py2 = panel
        panel_area = (px2 - px1) * (py2 - py1)
        # 若分镜框面积几乎紧贴文字块本身（如把气泡误检成分镜），跳过以免钳死背景上下文
        if panel_area < block_area * PER_BLOCK_MIN_PANEL_AREA_RATIO:
            continue
        ix1 = max(x1, px1)
        iy1 = max(y1, py1)
        ix2 = min(x2, px2)
        iy2 = min(y2, py2)
        if ix2 <= ix1 or iy2 <= iy1:
            continue
        overlap_ratio = ((ix2 - ix1) * (iy2 - iy1)) / float(block_area)
        center_inside = (px1 <= cx <= px2) and (py1 <= cy <= py2)
        # 跨分镜大字（如 50/50 骑缝拟声词）不应被强行归入单侧分镜，否则越界一侧会丧失背景上下文
        if overlap_ratio < 0.75:
            continue
        # 优先包含中心点、覆盖率更高（>=0.9 视为完整落入，优先面积更小的内嵌分镜）
        overlap_bucket = 1.0 if overlap_ratio >= 0.9 else round(overlap_ratio, 3)
        cand_key = (not center_inside, -overlap_bucket, panel_area, px1, py1, px2, py2)
        if best_key is None or cand_key < best_key:
            best_key = cand_key
            best_panel = panel
    return best_panel


def _axis_context_pad(length: int, size_limit: int, context_px: int) -> int:
    """计算单轴上下文外扩像素：尽量给足 context_px 且在可行范围内不主动触发缩图。"""
    if context_px <= 0:
        return 0
    if size_limit <= 0:
        return context_px
    fit_pad = (size_limit - length) // 2
    min_pad = min(
        context_px,
        max(16, min(size_limit // 8, max(PER_BLOCK_LARGE_BLOCK_MIN_PAD_PX, size_limit // 16))),
    )
    if fit_pad >= context_px:
        return context_px
    if fit_pad >= min_pad:
        return fit_pad
    # 块本身已接近或超出 size_limit（本就会等比缩图），保留保底上下文避免掩码贴死裁窗边缘
    return min(context_px, max(min_pad, int(round(length * 0.1))))


def _default_block_context_px(bw: int, bh: int) -> int:
    """按块尺寸几何均长计算目标上下文边距：自动适配低分小气泡、细长竖排与 5K 大图。"""
    geom_size = float(np.sqrt(max(1, bw) * max(1, bh)))
    raw = int(round(geom_size * PER_BLOCK_CONTEXT_RATIO))
    return max(PER_BLOCK_MIN_CONTEXT_PX, min(PER_BLOCK_MAX_CONTEXT_PX, raw))


def _expand_block_window(
    bbox: Sequence[int],
    im_w: int,
    im_h: int,
    limit_rect: Optional[Tuple[int, int, int, int]] = None,
    size_limit: int = 0,
    context_px: Optional[int] = None,
) -> Tuple[int, int, int, int]:
    """
    为文字块规划含充足背景上下文的裁窗：
    - 默认按块尺寸自适应计算四边外扩量，贴近页边或分镜边时不会把另一侧对称砍短；
    - 外扩部分严格钳制在 limit_rect（分镜或整页）内；
    - 若文字块本身略微越出分镜框，保留完整文字块不被裁断。
    """
    x1 = max(0, min(im_w, int(bbox[0])))
    y1 = max(0, min(im_h, int(bbox[1])))
    x2 = max(0, min(im_w, int(bbox[2])))
    y2 = max(0, min(im_h, int(bbox[3])))
    bw = x2 - x1
    bh = y2 - y1
    if bw <= 0 or bh <= 0 or im_w <= 0 or im_h <= 0:
        return (0, 0, 0, 0)

    ctx = _default_block_context_px(bw, bh) if context_px is None else max(0, int(context_px))

    pad_x = _axis_context_pad(bw, size_limit, ctx)
    pad_y = _axis_context_pad(bh, size_limit, ctx)

    lx1, ly1, lx2, ly2 = limit_rect if limit_rect is not None else (0, 0, im_w, im_h)
    ex1 = max(lx1, x1 - pad_x)
    ey1 = max(ly1, y1 - pad_y)
    ex2 = min(lx2, x2 + pad_x)
    ey2 = min(ly2, y2 + pad_y)

    # 保证文字块本体始终完整落入裁窗内；若某侧已略微越出分镜边界，在该越界侧也保留少量真实上下文避免贴死裁窗边缘
    overflow_pad_x = min(pad_x, PER_BLOCK_LARGE_BLOCK_MIN_PAD_PX)
    overflow_pad_y = min(pad_y, PER_BLOCK_LARGE_BLOCK_MIN_PAD_PX)
    if x1 < lx1:
        ex1 = max(0, min(ex1, x1 - overflow_pad_x))
    else:
        ex1 = max(0, min(ex1, x1))
    if y1 < ly1:
        ey1 = max(0, min(ey1, y1 - overflow_pad_y))
    else:
        ey1 = max(0, min(ey1, y1))
    if x2 > lx2:
        ex2 = min(im_w, max(ex2, x2 + overflow_pad_x))
    else:
        ex2 = min(im_w, max(ex2, x2))
    if y2 > ly2:
        ey2 = min(im_h, max(ey2, y2 + overflow_pad_y))
    else:
        ey2 = min(im_h, max(ey2, y2))
    return (ex1, ey1, ex2, ey2)


def _rects_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _rects_union(
    a: Tuple[int, int, int, int],
    b: Tuple[int, int, int, int],
) -> Tuple[int, int, int, int]:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _rect_gap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> int:
    dx = max(0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0, max(a[1] - b[3], b[1] - a[3]))
    return max(dx, dy)


def _merge_overlapping_windows(
    entries: List[Tuple[Optional[Tuple[int, int, int, int]], Tuple[int, int, int, int], Tuple[int, int, int, int], List[int]]],
    size_limit: int = 0,
) -> List[Tuple[Tuple[int, int, int, int], List[int]]]:
    """
    合并同分镜内重叠且满足尺寸/面积预算的裁窗。

    每个 entry 为 (limit_panel, window_rect, core_bbox, members)：
    - limit_panel 相同才允许合并（绝不跨分镜合并）；
    - 无分镜信息（limit_panel is None）时额外要求本体外接框相近，防止整页串联退化成整页修复；
    - 每轮优先合并并集面积最小的一对，保证结果确定且优先把紧邻文本揉在一起。
    """
    if len(entries) <= 1:
        return [(win, list(members)) for _, win, _, members in entries]

    side_cap = int(size_limit) if size_limit and size_limit > 0 else PER_BLOCK_DEFAULT_MERGE_SIDE_CAP
    area_cap = min(
        PER_BLOCK_MERGE_MAX_AREA,
        max(PER_BLOCK_MERGE_BASE_AREA, (min(side_cap, 2048) ** 2) // 2),
        side_cap * side_cap,
    )

    items = [
        [limit_panel, win, core, list(members)]
        for limit_panel, win, core, members in entries
    ]
    while True:
        best_pair = None
        best_key = None
        n = len(items)
        for i in range(n):
            limit_a, win_a, core_a, _ = items[i]
            for j in range(i + 1, n):
                limit_b, win_b, core_b, _ = items[j]
                if limit_a != limit_b:
                    continue
                if not _rects_overlap(win_a, win_b):
                    continue
                if limit_a is None and _rect_gap(core_a, core_b) > PER_BLOCK_NO_PANEL_MERGE_MAX_GAP_PX:
                    continue
                joined = _rects_union(win_a, win_b)
                jw = joined[2] - joined[0]
                jh = joined[3] - joined[1]
                jarea = jw * jh
                if jw > side_cap or jh > side_cap or jarea > area_cap:
                    continue
                cand_key = (jarea, joined[1], joined[0], i, j)
                if best_key is None or cand_key < best_key:
                    best_key = cand_key
                    best_pair = (i, j, joined)
        if best_pair is None:
            break
        i, j, joined = best_pair
        items[i][1] = joined
        items[i][2] = _rects_union(items[i][2], items[j][2])
        items[i][3].extend(items[j][3])
        items.pop(j)

    return [(item[1], item[3]) for item in items]


def _group_components_by_region(
    labels: np.ndarray,
    stats: np.ndarray,
    text_regions,
    im_w: int = 0,
    im_h: int = 0,
    size_limit: int = 0,
    expand_ratio: float = 0.05,
    max_area_bloat: float = PER_BLOCK_MERGE_MAX_AREA_BLOAT,
) -> Dict[int, int]:
    """
    把落在同一个文本框（略微外扩 expand_ratio）里且布局紧凑的连通块归到一组：
    同一气泡内紧邻的多行文字共用一次上下文，避免同气泡被不必要拆分。

    防退化保护：
    - 每个连通块只归属面积最小的匹配文本框，不做跨框传递合并，避免相邻气泡被
      外扩框链式串成一个超大裁窗；
    - 紧凑度检查：合并外接框面积超过各子块外接框面积和的 max_area_bloat 倍时
      不合并（如斜向分散拟声词、纯色填充后留在气泡四角的碎块）；
    - 降采样保护：若合并后扩窗超过 size_limit（会强行触发缩图）且大于任意
      单个子块扩窗，则保持拆分，避免原本能 1:1 精修的块被合并压糊。

    返回 {label_idx: group_id}，只包含成组的连通块；未命中的各自成组。
    组号取组内最小 label，保证结果与文本框遍历顺序无关。
    """
    if not text_regions:
        return {}

    num_labels = len(stats)
    if num_labels <= 2:
        return {}

    if (im_w <= 0 or im_h <= 0) and labels is not None and getattr(labels, "ndim", 0) >= 2:
        im_h, im_w = labels.shape[:2]

    region_rects = []
    for region_idx, region in enumerate(text_regions):
        try:
            x1, y1, x2, y2 = [float(v) for v in region.xyxy]
        except Exception:
            continue
        if x2 <= x1 or y2 <= y1:
            continue
        rw = x2 - x1
        rh = y2 - y1
        ex = rw * expand_ratio
        ey = rh * expand_ratio
        region_rects.append((rw * rh, region_idx, x1 - ex, y1 - ey, x2 + ex, y2 + ey))

    if not region_rects:
        return {}

    region_members: Dict[int, List[int]] = {}
    for idx in range(1, num_labels):
        sx, sy, sw, sh, area = stats[idx]
        if area <= 0:
            continue
        cx, cy = sx + sw / 2.0, sy + sh / 2.0
        best_region = None
        for r_area, r_idx, rx1, ry1, rx2, ry2 in region_rects:
            if rx1 <= cx <= rx2 and ry1 <= cy <= ry2:
                cand = (r_area, r_idx)
                if best_region is None or cand < best_region:
                    best_region = cand
        if best_region is not None:
            region_members.setdefault(best_region[1], []).append(idx)

    limit = int(size_limit) if size_limit and size_limit > 0 else 0
    group_of: Dict[int, int] = {}
    for members in region_members.values():
        if len(members) < 2:
            continue

        xs1 = min(int(stats[i][0]) for i in members)
        ys1 = min(int(stats[i][1]) for i in members)
        xs2 = max(int(stats[i][0]) + int(stats[i][2]) for i in members)
        ys2 = max(int(stats[i][1]) + int(stats[i][3]) for i in members)
        merged_bbox_area = (xs2 - xs1) * (ys2 - ys1)
        sum_member_bbox_area = sum(int(stats[i][2]) * int(stats[i][3]) for i in members)
        if sum_member_bbox_area <= 0 or merged_bbox_area > max_area_bloat * sum_member_bbox_area:
            continue

        if limit > 0 and im_w > 0 and im_h > 0:
            mex1, mey1, mex2, mey2 = _expand_block_window(
                (xs1, ys1, xs2, ys2), im_w, im_h, size_limit=limit
            )
            merged_long = max(mex2 - mex1, mey2 - mey1)
            if merged_long > limit:
                max_member_long = 0
                for idx in members:
                    mx1, my1, mw, mh, _ = map(int, stats[idx])
                    ix1, iy1, ix2, iy2 = _expand_block_window(
                        (mx1, my1, mx1 + mw, my1 + mh), im_w, im_h, size_limit=limit
                    )
                    max_member_long = max(max_member_long, ix2 - ix1, iy2 - iy1)
                if merged_long > max_member_long:
                    continue

        root = min(members)
        for idx in members:
            if idx != root:
                group_of[idx] = root
    return group_of


async def inpaint_regions_per_block(
    img: np.ndarray,
    remaining_mask: np.ndarray,
    inpaint_fn,
    text_regions=None,
    size_limit: int = 0,
    use_canvas_buckets: bool = False,
    panels=None,
) -> Tuple[np.ndarray, int]:
    """
    逐块修复：将填色后优化蒙版的连通块规划为充足上下文的局部裁窗单独修复，并只回写本组蒙版像素。

    关键策略：
    - 四边提供充足真实背景上下文（贴页边/分镜边不对称砍短），避免细长竖排文字上下文匮乏；
    - 提供分镜框（panels）时严格在所属分镜内扩窗与合并，不跨分镜吞入邻格画面；
    - 同分镜内重叠裁窗在尺寸与面积预算内自动合并，减少重复推理并保持邻块背景一致；
    - 送入模型的掩码覆盖裁窗内所有尚未修复的文字像素（含邻近未修块），杜绝模型把隔壁原文抄进洞里，
      但回写仍严格只写入本组 block_sel 像素；
    - 非 ROCm（CUDA/MPS/CPU）直接以自然矩形裁窗送入模型，不再强行反射镜像补方造假纹理；
      仅超出 size_limit 时做保笔画等比缩小；
    - ROCm 固定画布桶模式（use_canvas_buckets=True）仍补齐至固定桶并按桶排序，减少 MIOpen 重编译。

    Args:
        inpaint_fn: async (crop, mask) -> inpainted crop
        text_regions: 可选，用于把同一文本框内紧凑的多行连通块预先归组
        size_limit: 可选，用户的 inpainting_size，作为窗口预算、缩小与画布桶的尺寸上限
        use_canvas_buckets: 是否将裁窗收敛到固定正方形画布桶（ROCm 推荐开启）
        panels: 可选，页面分镜框列表 [(x1, y1, x2, y2), ...]，用于分镜内扩窗与合并钳制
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

    limit = int(size_limit) if size_limit and size_limit > 0 else 0
    merge_limit = limit
    if use_canvas_buckets:
        max_bucket = _canvas_bucket(INPAINT_CANVAS_BUCKETS[-1], limit)
        merge_limit = min(limit, max_bucket) if limit > 0 else max_bucket

    group_of = _group_components_by_region(
        labels, stats, text_regions, im_w=im_w, im_h=im_h, size_limit=merge_limit
    )
    groups: Dict[int, List[int]] = {}
    for label_idx in range(1, num_labels):
        if stats[label_idx][4] <= 0:
            continue
        groups.setdefault(group_of.get(label_idx, label_idx), []).append(label_idx)

    norm_panels = _normalize_panels(panels, im_w, im_h)
    initial_entries = []
    for members in groups.values():
        xs1 = min(int(stats[i][0]) for i in members)
        ys1 = min(int(stats[i][1]) for i in members)
        xs2 = max(int(stats[i][0]) + int(stats[i][2]) for i in members)
        ys2 = max(int(stats[i][1]) + int(stats[i][3]) for i in members)
        core_bbox = (xs1, ys1, xs2, ys2)
        panel_rect = _assign_panel(core_bbox, norm_panels)
        win_rect = _expand_block_window(
            core_bbox,
            im_w,
            im_h,
            limit_rect=panel_rect,
            size_limit=merge_limit,
        )
        if win_rect[2] <= win_rect[0] or win_rect[3] <= win_rect[1]:
            continue
        initial_entries.append((panel_rect, win_rect, core_bbox, members))

    merged_windows = _merge_overlapping_windows(initial_entries, size_limit=merge_limit)

    blocks = []
    for (ex1, ey1, ex2, ey2), members in merged_windows:
        if ex2 <= ex1 or ey2 <= ey1:
            continue
        longest = max(ex2 - ex1, ey2 - ey1)
        canvas = _canvas_bucket(longest, limit) if use_canvas_buckets else 0
        blocks.append((canvas, (ex1, ey1, ex2, ey2), members))

    if use_canvas_buckets:
        # 按画布桶排序：同尺寸的调用连在一起，ROCm/MIOpen 计划只编译一次
        blocks.sort(key=lambda item: (item[0], item[1][1], item[1][0]))
    else:
        blocks.sort(key=lambda item: (item[1][1], item[1][0], item[1][3], item[1][2]))

    count = 0
    for canvas, (ex1, ey1, ex2, ey2), members in blocks:
        block_sel = np.isin(labels[ey1:ey2, ex1:ex2], members)
        # 裁窗内所有尚未修复的文字都打上掩码（含邻近未修块），防止模型把隔壁原文当纹理抄入洞中
        msk = np.where((remaining_mask[ey1:ey2, ex1:ex2] > 0) | block_sel, 255, 0).astype(np.uint8)
        crop = result[ey1:ey2, ex1:ex2].copy()
        if use_canvas_buckets:
            crop_in, msk_in, ch, cw = _pad_to_square(crop, msk, canvas)
            out = await inpaint_fn(crop_in, msk_in)
            patch = out[:ch, :cw]
        else:
            crop_in, msk_in = _downscale_crop_and_mask(crop, msk, limit)
            patch = await inpaint_fn(crop_in, msk_in)
        if patch.shape[:2] != crop.shape[:2]:
            patch = cv2.resize(
                patch, (crop.shape[1], crop.shape[0]), interpolation=cv2.INTER_CUBIC
            )
        # 只回写本组选中的像素。整块贴回会把未选中背景也过一遍缩放重采样，
        # 重叠裁窗还会覆盖别组已修好的结果或把邻近未修块提前用半上下文糊掉。
        target = result[ey1:ey2, ex1:ex2]
        target[block_sel] = patch[block_sel]
        for label_idx in members:
            x1, y1, w, h, _ = map(int, stats[label_idx])
            remaining_view = remaining_mask[y1:y1 + h, x1:x1 + w]
            remaining_view[labels[y1:y1 + h, x1:x1 + w] == label_idx] = 0
        count += 1
    return result, count
