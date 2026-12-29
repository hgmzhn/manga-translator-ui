"""
整块实例分割检测器的通用文本排版分析与倾角旋转框模块。

纯几何/图像分析（仅依赖 numpy、OpenCV 与 Quadrilateral，不绑定任何具体检测模型），
从单块文本的 bbox + 字形掩码（可选提供未膨胀 ink_mask）同时估算：
1. 文本倾角（顺时针角度，正排文本严格归零，避免误旋转）；
2. 摆正后的真实单字字号、排布方向（'v' / 'h'）与主行/列数；
3. 按阅读顺序排列的单行子框列表（供单行 OCR 与 48px 测色复用）；
4. 倾斜文本对应的正交旋转四边形角点。
"""

import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

import cv2
import numpy as np

from ..utils import Quadrilateral, get_page_resolution_scale

TILT_MIN_DEG = 3.5
TILT_MAX_DEG = 36.0
TILT_SWEEP_LIMIT_DEG = 39.0
_TILT_MIN_INK_SPAN_PX = 24
_TILT_MIN_SHIFT_PX = 4.0
_TILT_TARGET_PROJ_BINS = 256.0
_TILT_MIN_MINOR_BINS = 24.0


@dataclass(frozen=True)
class BlockTypography:
    """单块文本的排版分析与旋转几何结果。"""

    font_size: float
    direction: str
    line_count: int
    sub_textlines: Optional[List[Quadrilateral]]
    tilt_deg: float = 0.0
    rotated_pts: Optional[np.ndarray] = None  # shape (4, 2) int32；正排为 None


def deskew_mask(mask_bin: np.ndarray, tilt_deg: float) -> Tuple[np.ndarray, np.ndarray]:
    """将顺时针倾斜 tilt_deg 度的二值掩码反旋转回 0°（OpenCV 正角为逆时针），自动扩展画布避免裁切。"""
    h, w = mask_bin.shape[:2]
    cx, cy = 0.5 * float(w - 1), 0.5 * float(h - 1)
    mat = cv2.getRotationMatrix2D((cx, cy), float(tilt_deg), 1.0)
    cos_a = abs(float(mat[0, 0]))
    sin_a = abs(float(mat[0, 1]))
    nw = max(1, int(math.ceil(float(w) * cos_a + float(h) * sin_a)))
    nh = max(1, int(math.ceil(float(h) * cos_a + float(w) * sin_a)))
    mat[0, 2] += 0.5 * float(nw - 1) - cx
    mat[1, 2] += 0.5 * float(nh - 1) - cy
    rotated = cv2.warpAffine(
        np.where(mask_bin, np.uint8(255), np.uint8(0)),
        mat,
        (nw, nh),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    return rotated > 0, mat


def analyze_mask_2d(
    mask_bin: np.ndarray,
    bw_ref: float,
    bh_ref: float,
) -> Tuple[float, str, List[Tuple[int, int, float, int]], int]:
    """对已摆正的 2D 二值字形掩码执行两阶段投影、方向判定、单字字号与主行切分。

    返回 (est_font_size, direction, main_lines, max_char_segments_along_line)。
    """
    fallback = max(1.0, min(float(bw_ref), float(bh_ref)))
    default_dir = "v" if float(bh_ref) >= float(bw_ref) else "h"
    mask_u32 = mask_bin.astype(np.uint32, copy=False)
    mh, mw = mask_u32.shape[:2]
    if mh < 4 or mw < 4:
        return fallback, default_dir, [], 0

    def _make_run(profile: np.ndarray, axis_is_col: bool, s: int, e: int) -> Optional[Tuple[int, int, float, int]]:
        if e <= s:
            return None
        breadth = e - s
        ink = int(profile[s:e].sum())
        if ink <= 0:
            return None
        slice_any = mask_u32[:, s:e].any(axis=1) if axis_is_col else mask_u32[s:e, :].any(axis=0)
        nz = np.flatnonzero(slice_any)
        length_along = float(int(nz[-1]) - int(nz[0]) + 1) if nz.size > 0 else 0.0
        return (s, breadth, length_along, ink)

    def _extract_runs(axis_is_col: bool) -> Tuple[np.ndarray, List[Tuple[int, int, float, int]]]:
        """两阶段局部峰值切分，返回 (profile, [(start, breadth, length_along, ink_count), ...])：
        1. 先按低噪声门限切出彼此分离的候选段，避免长列的高 peak 削薄或吞掉 1~2 字短列；
        2. 再在每个候选段内部按自身局部峰值 seg_peak // 8 切开微弱粘连桥，保持振假名与噪点抑制能力。
        """
        profile = mask_u32.sum(axis=0) if axis_is_col else mask_u32.sum(axis=1)
        peak = int(profile.max()) if profile.size else 0
        if peak <= 0:
            return profile, []

        low_gap = min(2, peak // 32)
        raw_segments: List[Tuple[int, int]] = []
        seg_start: Optional[int] = None
        prof_list = profile.tolist()
        for i, val in enumerate(prof_list + [0]):
            if val > low_gap and seg_start is None:
                seg_start = i
            elif val <= low_gap and seg_start is not None:
                raw_segments.append((seg_start, i))
                seg_start = None

        runs: List[Tuple[int, int, float, int]] = []
        for seg_s, seg_e in raw_segments:
            seg_slice = profile[seg_s:seg_e]
            seg_peak = int(seg_slice.max())
            if seg_peak <= 0:
                continue
            # 用第 90 百分位抑制「ー/――/！」等细长竖笔造成的针状尖峰，
            # 防止单列短字（如「ふっー」）被过高的 seg_gap 拦腰切成 2 列并拉崩字号。
            seg_ref = int(np.percentile(seg_slice, 90)) if seg_slice.size >= 10 else seg_peak
            seg_gap = seg_ref // 8
            sub_spans: List[Tuple[int, int]] = []
            sub_start: Optional[int] = None
            for offset, val in enumerate(prof_list[seg_s:seg_e] + [0]):
                if val > seg_gap and sub_start is None:
                    sub_start = seg_s + offset
                elif val <= seg_gap and sub_start is not None:
                    sub_spans.append((sub_start, seg_s + offset))
                    sub_start = None
            # 同一连通段内若切出多个子段，仅在谷底明显低于两侧较小峰值（<= 1/6）时保留切分，
            # 避免宽竖杠尖峰把单字连续笔画的浅谷误切为多列。
            if len(sub_spans) >= 2:
                merged_spans: List[Tuple[int, int]] = [sub_spans[0]]
                for cs, ce in sub_spans[1:]:
                    ps, pe = merged_spans[-1]
                    left_pk = int(profile[ps:pe].max())
                    right_pk = int(profile[cs:ce].max())
                    valley_min = int(profile[pe:cs].min()) if cs > pe else 0
                    if valley_min > min(left_pk, right_pk) // 6:
                        merged_spans[-1] = (ps, ce)
                    else:
                        merged_spans.append((cs, ce))
                sub_spans = merged_spans
            for ss, se in sub_spans:
                run = _make_run(profile, axis_is_col, ss, se)
                if run is not None:
                    runs.append(run)
        return profile, runs

    def _split_wide_runs(
        runs: List[Tuple[int, int, float, int]],
        profile: np.ndarray,
        axis_is_col: bool,
        ref_size: float,
        depth: int = 0,
    ) -> List[Tuple[int, int, float, int]]:
        """当多列气泡中已有正常列宽参考 ref_size，但局部两列被振假名/微斜粘连成 >= 1.9x 宽 run 时，
        在内部深谷处切开；单 run（无可靠参考列宽）不调用，避免误切「川/門/い」等双竖笔单列。
        """
        if depth >= 4 or ref_size < 6.0:
            return runs
        out: List[Tuple[int, int, float, int]] = []
        margin = max(2, int(round(0.45 * ref_size)))
        min_half_breadth = max(2.0, 0.55 * ref_size)
        for run in runs:
            s, b, _, _ = run
            if float(b) < 1.90 * ref_size or b <= 2 * margin + 1:
                out.append(run)
                continue
            seg = profile[s : s + b].astype(np.float32)
            if seg.size >= 5:
                smooth = np.convolve(seg, np.array([0.25, 0.5, 0.25], dtype=np.float32), mode="same")
            else:
                smooth = seg
            search = smooth[margin : b - margin]
            if search.size == 0:
                out.append(run)
                continue
            v_rel = margin + int(np.argmin(search))
            v_val = float(smooth[v_rel])
            left_peak = float(smooth[:v_rel].max()) if v_rel > 0 else 0.0
            right_peak = float(smooth[v_rel + 1 :].max()) if v_rel + 1 < b else 0.0
            side_min_peak = min(left_peak, right_peak)
            if side_min_peak <= 0.0 or v_val > 0.35 * side_min_peak:
                out.append(run)
                continue

            cut_gap = max(v_val, 0.125 * side_min_peak)
            l_end = v_rel
            while l_end > 0 and float(smooth[l_end - 1]) <= cut_gap:
                l_end -= 1
            r_start = v_rel + 1
            while r_start < b and float(smooth[r_start]) <= cut_gap:
                r_start += 1

            left_run = _make_run(profile, axis_is_col, s, s + l_end)
            right_run = _make_run(profile, axis_is_col, s + r_start, s + b)
            if (
                left_run is None
                or right_run is None
                or float(left_run[1]) < min_half_breadth
                or float(right_run[1]) < min_half_breadth
            ):
                out.append(run)
                continue
            out.extend(_split_wide_runs([left_run, right_run], profile, axis_is_col, ref_size, depth + 1))
        return out

    def _weighted_median_run(runs: List[Tuple[int, int, float, int]]) -> Optional[Tuple[int, int, float, int]]:
        if not runs:
            return None
        ordered = sorted(runs, key=lambda r: (r[1], r[3]))
        total = sum(r[3] for r in ordered)
        seen = 0
        for run in ordered:
            seen += run[3]
            if 2 * seen >= total:
                return run
        return ordered[-1]

    def _median_gap(runs: List[Tuple[int, int, float, int]]) -> float:
        if len(runs) < 2:
            return 0.0
        gaps = sorted(float(runs[i + 1][0] - (runs[i][0] + runs[i][1])) for i in range(len(runs) - 1))
        n = len(gaps)
        return gaps[n // 2] if n % 2 == 1 else 0.5 * (gaps[n // 2 - 1] + gaps[n // 2])

    col_profile, col_runs = _extract_runs(axis_is_col=True)
    row_profile, row_runs = _extract_runs(axis_is_col=False)

    mid_col_run = _weighted_median_run(col_runs)
    mid_row_run = _weighted_median_run(row_runs)
    broad_cols = [r for r in col_runs if mid_col_run is not None and 2 * r[1] > mid_col_run[1]]
    broad_rows = [r for r in row_runs if mid_row_run is not None and 2 * r[1] > mid_row_run[1]]
    col_gap = _median_gap(broad_cols)
    row_gap = _median_gap(broad_rows)
    med_broad_col = _weighted_median_run(broad_cols)
    med_broad_row = _weighted_median_run(broad_rows)

    def _count_segments_along(run: Tuple[int, int, float, int], axis_is_col: bool, min_ratio: float = 0.30) -> int:
        s, b, _, _ = run
        if b <= 0:
            return 0
        any_along = (mask_u32[:, s : s + b].any(axis=1) if axis_is_col else mask_u32[s : s + b, :].any(axis=0)).tolist()
        min_seg = max(2, int(round(min_ratio * float(b))))
        cnt = 0
        seg_len = 0
        for v in any_along + [False]:
            if v:
                seg_len += 1
            elif seg_len > 0:
                if seg_len >= min_seg:
                    cnt += 1
                seg_len = 0
        return cnt

    # 方向判定：默认按高宽比；
    # 1. 对“宽大于高的多列短竖排气泡”纠正为竖排：
    #    - 常规清晰网格：列长 >= 3 字、列间距 >= 1.5x 行距；
    #    - 纵列错位粘连：行投影糊成粗块（row_h >= 1.5 * col_w，且列细长度显著高于行细长度）时，
    #      不再被 broad_rows 漏掉中间单行产生的假行距或偶发横缝误判为横排；
    #    同时要求半数以上宽列内确有 >=2 段垂直字符分段，排除单行窄体英文/汉字大标题如 "Twilight Obscura"；
    # 2. 对“高大于宽的密集多行横排块”（>=5 条清晰水平行、列投影糊成 >=4 倍行高的宽块、
    #    每行宽度 >= 5 字且行长宽比 > 列长宽比）纠正为横排，避免误伤正常日漫竖排气泡与 2~3 列白描边竖排独白。
    vertical = float(bh_ref) >= float(bw_ref)
    if (
        not vertical
        and med_broad_col is not None
        and len(broad_cols) >= 2
        and med_broad_col[1] > 0
    ):
        col_w = float(med_broad_col[1])
        col_aspect = float(med_broad_col[2]) / col_w
        row_h = float(med_broad_row[1]) if (med_broad_row is not None and med_broad_row[1] > 0) else float(mh)
        row_aspect = (
            float(med_broad_row[2]) / row_h
            if (med_broad_row is not None and row_h > 0.0)
            else float(mw) / max(1.0, row_h)
        )
        if row_h >= 1.4 * col_w:
            row_runs_eff = [r for r in row_runs if r[1] >= max(2, int(0.25 * row_h))]
            row_gap_eff = _median_gap(row_runs_eff)
        else:
            row_gap_eff = row_gap
        gap_favors_vertical = col_gap > row_gap_eff and col_gap >= 1.5 * row_gap_eff
        rows_smeared_vertical = (
            col_gap >= max(2.0, 0.10 * col_w)
            and col_gap >= row_gap_eff
            and row_h >= 1.5 * col_w
            and col_aspect >= 2.5
            and col_aspect > 1.2 * row_aspect
        )
        if (col_aspect >= 3.0 and gap_favors_vertical) or rows_smeared_vertical:
            stacked_cols = sum(1 for r in broad_cols if _count_segments_along(r, True, 0.30) >= 2)
            if stacked_cols >= max(2, (len(broad_cols) + 1) // 2):
                vertical = True
    elif (
        vertical
        and med_broad_row is not None
        and med_broad_col is not None
        and len(broad_rows) >= 5
        and med_broad_row[1] > 0
        and med_broad_col[1] > 0
    ):
        row_h = float(med_broad_row[1])
        col_w = float(med_broad_col[1])
        row_aspect = float(med_broad_row[2]) / row_h
        col_aspect = float(med_broad_col[2]) / col_w
        if (
            row_gap >= max(2.0, 0.15 * row_h)
            and row_gap > col_gap
            and row_gap >= 1.5 * col_gap
            and col_w >= 4.0 * row_h
            and row_aspect >= 5.0
            and row_aspect > col_aspect
        ):
            vertical = False

    direction = "v" if vertical else "h"
    active_profile = col_profile if vertical else row_profile
    active_runs = col_runs if vertical else row_runs
    mid_run = _weighted_median_run(active_runs)
    if mid_run is None or mid_run[1] <= 0:
        return fallback, direction, [], 0
    broad = [r for r in active_runs if r[1] >= mid_run[1]]
    est_run = _weighted_median_run(broad) or mid_run
    est_f = float(np.clip(float(est_run[1]), min(10.0, fallback), fallback))

    # 多列气泡中若有局部两列被振假名/紧凑列距粘连成 >=1.9x 宽 run，借助其他正常列宽在深谷处拆回单列
    if len(active_runs) >= 2:
        full_along_pre = float(mh if vertical else mw)
        widest_run = max(active_runs, key=lambda r: (r[1], r[3]))
        widest_ink = max(1, widest_run[3])
        widest_density = float(widest_run[3]) / float(max(1, widest_run[1]))
        split_ref = est_f
        # 若 3/4/5 列中有 2 列粘连导致 est_f 虚高，选墨量与密度接近完整实列的独立列宽作为参考，
        # 同时避免把窄振假名误当参考列宽
        substantial = [
            float(r[1])
            for r in active_runs
            if r[1] >= 8
            and r[2] >= 0.50 * full_along_pre
            and float(r[3]) >= 0.25 * float(widest_ink)
            and (float(r[3]) / float(max(1, r[1]))) >= 0.65 * widest_density
        ]
        if substantial:
            min_sub = min(substantial)
            if min_sub < split_ref:
                split_ref = min_sub
        split_runs = _split_wide_runs(active_runs, active_profile, vertical, split_ref)
        if len(split_runs) > len(active_runs):
            active_runs = split_runs
            mid_run = _weighted_median_run(active_runs) or mid_run
            broad = [r for r in active_runs if r[1] >= mid_run[1]]
            est_run = _weighted_median_run(broad) or mid_run
            est_f = float(np.clip(float(est_run[1]), min(10.0, fallback), fallback))

    # 先合并同列内被极窄间隙断开的并排符号（如竖排 “!?”、“川”），前提是合并后总宽度不超过单字字号 est_f，
    # 避免误把振假名并入正文字列。
    merged_active: List[Tuple[int, int, float, int]] = []
    max_intra_gap = max(4.0, 0.25 * est_f)
    for run in active_runs:
        if merged_active:
            prev = merged_active[-1]
            gap_px = float(run[0] - (prev[0] + prev[1]))
            combined_breadth = (run[0] + run[1]) - prev[0]
            if gap_px <= max_intra_gap and float(combined_breadth) <= est_f * 1.05:
                merged_active[-1] = (
                    prev[0],
                    combined_breadth,
                    max(prev[2], run[2]),
                    prev[3] + run[3],
                )
                continue
        merged_active.append(run)

    # 估算有效主行/列数：过滤窄注音/振假名与孤立极小角点碎屑，同时保留全高细标点列（如纯 “ー…!” 列）
    full_along = float(mh if vertical else mw)
    peak_run_ink = max((r[3] for r in merged_active), default=1)
    single_char_ink_cap = max(16, int(0.10 * est_f * est_f))
    min_line_ink = (
        max(12, min(int(0.05 * float(peak_run_ink)), single_char_ink_cap))
        if len(merged_active) >= 2
        else 1
    )
    main_lines = [
        r for r in merged_active
        if (
            float(r[1]) > 0.55 * est_f
            and (r[3] >= min_line_ink or (r[2] >= 1.2 * est_f and r[3] >= 12))
        )
        or (
            float(r[1]) > 0.35 * est_f
            and r[2] >= 0.70 * full_along
            and float(r[3]) >= 0.25 * float(peak_run_ink)
        )
    ]

    if len(main_lines) <= 1:
        whole_run = (0, mw if vertical else mh, full_along, int(mask_u32.sum()))
        seg_cnt = _count_segments_along(whole_run, vertical, 0.25)
    else:
        seg_cnt = max((_count_segments_along(r, vertical, 0.25) for r in main_lines), default=0)

    return est_f, direction, main_lines, seg_cnt


def estimate_mask_tilt(
    mask_bin: np.ndarray,
    img_h: int = 0,
    img_w: int = 0,
) -> Tuple[
    float,
    Optional[np.ndarray],
    Optional[np.ndarray],
    Optional[Tuple[int, int, int, int]],
    Optional[Tuple[float, str, List[Tuple[int, int, float, int]], int]],
]:
    """基于块内尺度自适应亚像素投影能量 E(θ) 与差分锐度 D(θ) 联合扫描估算文本块倾角（顺时针角度）。

    算法仅依赖文本块自身字形几何（与全图尺寸及条漫长宽比完全解耦；img_h/img_w 仅作签名兼容保留）：
    对正常正排文本严格归零（零误旋转）；仅当角度位于 [3.5°, 36°]、非边界单调漂移、
    E/D 双增益显著、摆正后方向自洽且非单字斜笔画伪峰时返回非零倾角及摆正结果。
    """
    del img_h, img_w
    ys, xs = np.nonzero(mask_bin)
    n_px = int(xs.size)
    if n_px < 48:
        return 0.0, None, None, None, None
    mh, mw = mask_bin.shape[:2]
    if max(mh, mw) < 20 or min(mh, mw) < 8:
        return 0.0, None, None, None, None

    ink_w = int(xs.max() - xs.min() + 1)
    ink_h = int(ys.max() - ys.min() + 1)
    max_span = max(ink_w, ink_h)
    min_span = min(ink_w, ink_h)
    if max_span < _TILT_MIN_INK_SPAN_PX:
        return 0.0, None, None, None, None

    # 投影分箱步长仅由文本块自身字形包络决定：
    # 小中字块保持 1px 原始像素精度；超大字块归约至 ~256 分箱防抽样过稀，同时短边至少保留 ~24 分箱防细长横幅糊平。
    bin_scale = max(
        1.0,
        min(float(max_span) / _TILT_TARGET_PROJ_BINS, float(min_span) / _TILT_MIN_MINOR_BINS),
    )

    cx = 0.5 * float(mw - 1)
    cy = 0.5 * float(mh - 1)
    x_all = (xs.astype(np.float32) - cx) / float(bin_scale)
    y_all = (ys.astype(np.float32) - cy) / float(bin_scale)

    step_c = max(1, n_px // 2048)
    xc, yc = x_all[::step_c], y_all[::step_c]
    step_f = max(1, n_px // 4096)
    xf, yf = x_all[::step_f], y_all[::step_f]
    smooth_k = np.array([0.25, 0.5, 0.25], dtype=np.float64)

    def _score_batch(x_pts: np.ndarray, y_pts: np.ndarray, degs: np.ndarray, axis_is_col: bool) -> Tuple[np.ndarray, np.ndarray]:
        rads = np.radians(degs).astype(np.float32)
        cs = np.cos(rads)
        ss = np.sin(rads)
        if axis_is_col:
            coords = x_pts[:, None] * cs[None, :] + y_pts[:, None] * ss[None, :]
        else:
            coords = -x_pts[:, None] * ss[None, :] + y_pts[:, None] * cs[None, :]
        e_arr = np.empty(len(degs), dtype=np.float64)
        d_arr = np.empty(len(degs), dtype=np.float64)
        for i in range(len(degs)):
            c = coords[:, i]
            shifted = c - float(c.min())
            idx = np.floor(shifted).astype(np.int32)
            frac = shifted - idx
            nb = int(idx.max()) + 2
            prof = np.bincount(idx, weights=1.0 - frac, minlength=nb)
            prof += np.bincount(idx + 1, weights=frac, minlength=nb)
            ps = np.convolve(prof, smooth_k, mode="same") if nb >= 3 else prof
            e_arr[i] = float(np.dot(ps, ps))
            dp = np.diff(ps)
            d_arr[i] = float(np.dot(dp, dp))
        return e_arr, d_arr

    coarse_degs = np.linspace(-TILT_SWEEP_LIMIT_DEG, TILT_SWEEP_LIMIT_DEG, 53)
    best_cand: Optional[
        Tuple[
            float,
            float,
            np.ndarray,
            np.ndarray,
            Tuple[int, int, int, int],
            Tuple[float, str, List[Tuple[int, int, float, int]], int],
        ]
    ] = None

    for axis_name, is_col in (("v", True), ("h", False)):
        e_c, _ = _score_batch(xc, yc, coarse_degs, is_col)
        best_ci = int(np.argmax(e_c))
        # 拒绝贴近扫描边界的单调漂移（典型如顺行轴的 1/cos(θ) 透缩伪增益）
        if best_ci == 0 or best_ci == len(coarse_degs) - 1:
            continue
        best_cdeg = float(coarse_degs[best_ci])
        if abs(best_cdeg) < 2.0:
            continue

        fine_degs = np.concatenate(([0.0], np.linspace(best_cdeg - 1.5, best_cdeg + 1.5, 13)))
        e_f, d_f = _score_batch(xf, yf, fine_degs, is_col)
        e0 = max(float(e_f[0]), 1e-9)
        d0 = max(float(d_f[0]), 1e-9)
        bi = 1 + int(np.argmax(e_f[1:]))
        ang = float(fine_degs[bi])
        gain_e = float(e_f[bi] / e0)
        gain_d = float(d_f[bi] / d0)

        if abs(ang) < TILT_MIN_DEG or abs(ang) > TILT_MAX_DEG:
            continue
        if not ((gain_e >= 1.15 and gain_d >= 1.25) or (gain_e >= 1.25 and gain_d >= 1.10)):
            continue

        dmask, mat = deskew_mask(mask_bin, ang)
        dys, dxs = np.nonzero(dmask)
        if dys.size == 0:
            continue
        tx0, ty0 = int(dxs.min()), int(dys.min())
        tx1, ty1 = int(dxs.max()) + 1, int(dys.max()) + 1
        dw, dh = tx1 - tx0, ty1 - ty0
        if dw < 4 or dh < 4:
            continue
        dmask_tight = dmask[ty0:ty1, tx0:tx1]
        analysis = analyze_mask_2d(dmask_tight, float(dw), float(dh))
        est_f, ddir, main_lines, seg_cnt = analysis
        if ddir != axis_name:
            continue

        along_px = float(dh if is_col else dw)
        across_px = float(dw if is_col else dh)
        n_lines = len(main_lines)
        eff_breadth = max(est_f, 0.75 * across_px) if n_lines <= 1 else max(_TILT_MIN_SHIFT_PX, est_f)
        shift_px = along_px * abs(math.sin(math.radians(ang)))

        # 单行/单列至少需要 2 段分离字符且长宽比 >= 2.2，防止单字斜笔画（如 メ/X/A）误旋；
        # 同时校验摆正后跨轴分布确实收窄（标准差下降），避免正排单列中不同字符的错位笔画
        # （如「ー / レ / !」）在伪角度上叠峰制造假倾斜（此时摆正反而会把跨轴宽度拉宽）。
        if n_lines <= 1:
            if seg_cnt < 2 or along_px < 2.2 * across_px:
                continue
            rad_a = math.radians(ang)
            cos_a, sin_a = math.cos(rad_a), math.sin(rad_a)
            if is_col:
                c0 = x_all
                c1 = x_all * cos_a + y_all * sin_a
            else:
                c0 = y_all
                c1 = -x_all * sin_a + y_all * cos_a
            std0 = float(np.std(c0, dtype=np.float64))
            std1 = float(np.std(c1, dtype=np.float64))
            if std0 <= 1e-6 or std1 >= 0.98 * std0:
                continue
        if along_px < 2.0 * eff_breadth or shift_px < max(_TILT_MIN_SHIFT_PX, 0.25 * eff_breadth):
            continue

        score = gain_e * math.sqrt(gain_d)
        if best_cand is None or score > best_cand[0]:
            best_cand = (score, ang, dmask_tight, mat, (tx0, ty0, tx1, ty1), analysis)

    if best_cand is None:
        return 0.0, None, None, None, None
    _, ang, dmask_tight, mat, bounds, analysis = best_cand
    return ang, dmask_tight, mat, bounds, analysis


def map_deskew_rect_to_page(
    u0: float,
    v0: float,
    u1: float,
    v1: float,
    m_inv: np.ndarray,
    offset_x: int,
    offset_y: int,
) -> np.ndarray:
    """将摆正局部坐标矩形 [u0, v0, u1, v1] 经 m_inv 映回页面坐标的 (4, 2) float32 四角点。"""
    corners = np.array(
        [[u0, v0], [u1, v0], [u1, v1], [u0, v1]],
        dtype=np.float64,
    )
    ones = np.ones((4, 1), dtype=np.float64)
    hom = np.hstack([corners, ones])
    mapped = hom @ m_inv.T
    mapped[:, 0] += float(offset_x)
    mapped[:, 1] += float(offset_y)
    return mapped.astype(np.float32)


def build_rotated_quad_pts(
    u0: float,
    v0: float,
    u1: float,
    v1: float,
    m_inv: np.ndarray,
    offset_x: int,
    offset_y: int,
    tilt_deg: float,
    score: float,
) -> Optional[np.ndarray]:
    """构造并校验页面坐标下的正交旋转矩形角点。

    不对单个顶点做独立裁边（否则贴图边的旋转矩形会被剪成梯形，破坏正交性与 to_dict 反旋转精度）；
    下游 OCR / 掩码 / 渲染均原生安全处理略微越界顶点。
    """
    pts_i = np.round(map_deskew_rect_to_page(u0, v0, u1, v1, m_inv, offset_x, offset_y)).astype(np.int32)
    if cv2.contourArea(pts_i) <= 1.0:
        return None
    q = Quadrilateral(pts_i, "", float(score))
    if not q.valid:
        return None
    pts_f = q.pts.astype(np.float64)
    v_down = 0.5 * (pts_f[2] + pts_f[3]) - 0.5 * (pts_f[0] + pts_f[1])
    v_right = 0.5 * (pts_f[1] + pts_f[2]) - 0.5 * (pts_f[3] + pts_f[0])
    len_v = float(np.linalg.norm(v_down))
    len_h = float(np.linalg.norm(v_right))
    if len_v <= 1e-6 or len_h <= 1e-6:
        return None
    if len_h >= len_v:
        geom_angle = math.degrees(math.atan2(float(v_right[1]), float(v_right[0])))
    else:
        geom_angle = math.degrees(math.atan2(-float(v_down[0]), float(v_down[1])))
    q_angle = math.degrees(float(q.angle)) - 90.0
    if abs(q_angle) < 3.0 or q_angle * tilt_deg <= 0.0 or abs(geom_angle - tilt_deg) > 2.5:
        return None
    return q.pts


def analyze_block_typography(
    bbox: np.ndarray,
    mask: np.ndarray,
    mask_x: int,
    mask_y: int,
    *,
    ink_mask: Optional[np.ndarray] = None,
    ink_x: int = 0,
    ink_y: int = 0,
    score: float = 1.0,
    img_h: int = 0,
    img_w: int = 0,
) -> BlockTypography:
    """对整块检测结果执行倾角估算、字号/方向/行列数估算与单行子框/旋转外框构造。"""
    bw = max(1.0, float(bbox[2] - bbox[0]))
    bh = max(1.0, float(bbox[3] - bbox[1]))
    fallback = min(bw, bh)
    default_dir = "v" if bh >= bw else "h"
    if mask is None or mask.size == 0:
        return BlockTypography(fallback, default_dir, 1, None, 0.0, None)

    # 优先使用未膨胀的原图字形墨迹掩码（并与清洗后的 mask 求交），
    # 这样振假名与正文字列之间保留清晰缝隙，不会被膨胀粘连成单列。
    source_mask = mask
    src_x0, src_y0 = int(mask_x), int(mask_y)
    if ink_mask is not None and ink_mask.size > 0:
        ix0, iy0 = int(ink_x), int(ink_y)
        ix1, iy1 = ix0 + ink_mask.shape[1], iy0 + ink_mask.shape[0]
        mx0, my0 = int(mask_x), int(mask_y)
        mx1, my1 = mx0 + mask.shape[1], my0 + mask.shape[0]
        ox0, oy0 = max(ix0, mx0), max(iy0, my0)
        ox1, oy1 = min(ix1, mx1), min(iy1, my1)
        if ox1 > ox0 and oy1 > oy0:
            inter = (
                (ink_mask[oy0 - iy0 : oy1 - iy0, ox0 - ix0 : ox1 - ix0] > 0)
                & (mask[oy0 - my0 : oy1 - my0, ox0 - mx0 : ox1 - mx0] > 0)
            )
            if np.any(inter):
                source_mask = np.where(inter, np.uint8(255), np.uint8(0))
                src_x0, src_y0 = ox0, oy0

    # 倾角估算严格限定在当前 bbox 内，避免边缘容差区里的邻框笔画或噪点污染角度与外框尺寸。
    tbx0 = max(src_x0, int(np.floor(float(bbox[0]))))
    tby0 = max(src_y0, int(np.floor(float(bbox[1]))))
    tbx1 = min(src_x0 + source_mask.shape[1], int(np.ceil(float(bbox[2]))))
    tby1 = min(src_y0 + source_mask.shape[0], int(np.ceil(float(bbox[3]))))
    tilt_deg = 0.0
    dmask_tight: Optional[np.ndarray] = None
    deskew_mat: Optional[np.ndarray] = None
    deskew_bounds: Optional[Tuple[int, int, int, int]] = None
    deskew_analysis: Optional[Tuple[float, str, List[Tuple[int, int, float, int]], int]] = None
    if tbx1 > tbx0 and tby1 > tby0:
        tilt_sub = source_mask[tby0 - src_y0 : tby1 - src_y0, tbx0 - src_x0 : tbx1 - src_x0] > 0
        if np.any(tilt_sub):
            tilt_deg, dmask_tight, deskew_mat, deskew_bounds, deskew_analysis = estimate_mask_tilt(
                tilt_sub, img_h, img_w
            )

    if (
        abs(tilt_deg) >= TILT_MIN_DEG
        and dmask_tight is not None
        and deskew_mat is not None
        and deskew_bounds is not None
        and deskew_analysis is not None
    ):
        est_f, direction, main_lines, _ = deskew_analysis
        vertical = direction == "v"
        line_count = max(1, len(main_lines))
        tx0, ty0, tx1, ty1 = deskew_bounds
        m_inv = cv2.invertAffineTransform(deskew_mat)
        # 按主行包络收紧旋转外框（排除倾斜框轴对齐 AABB 空白三角角里偶发的 1~10px 碎屑）
        box_u0, box_v0 = float(tx0), float(ty0)
        box_u1, box_v1 = float(tx1 - 1), float(ty1 - 1)
        if main_lines:
            lo_a = min(r[0] for r in main_lines)
            hi_a = max(r[0] + r[1] for r in main_lines)
            if vertical:
                col_slice = dmask_tight[:, lo_a:hi_a]
                nz_v = np.flatnonzero(col_slice.any(axis=1))
                if nz_v.size > 0:
                    box_u0 = float(tx0 + lo_a)
                    box_u1 = float(tx0 + hi_a - 1)
                    box_v0 = float(ty0 + int(nz_v[0]))
                    box_v1 = float(ty0 + int(nz_v[-1]))
            else:
                row_slice = dmask_tight[lo_a:hi_a, :]
                nz_u = np.flatnonzero(row_slice.any(axis=0))
                if nz_u.size > 0:
                    box_u0 = float(tx0 + int(nz_u[0]))
                    box_u1 = float(tx0 + int(nz_u[-1]))
                    box_v0 = float(ty0 + lo_a)
                    box_v1 = float(ty0 + hi_a - 1)
        pad_across = max(2.0, min(6.0, 0.10 * est_f))
        pad_along = max(2.0, min(6.0, 0.12 * est_f))
        pad_u, pad_v = (pad_across, pad_along) if vertical else (pad_along, pad_across)
        rot_pts = build_rotated_quad_pts(
            box_u0 - pad_u,
            box_v0 - pad_v,
            box_u1 + pad_u,
            box_v1 + pad_v,
            m_inv,
            tbx0,
            tby0,
            tilt_deg,
            float(score),
        )
        if rot_pts is not None:
            sub_quads: Optional[List[Quadrilateral]] = None
            if len(main_lines) >= 2:
                ordered_lines = sorted(main_lines, key=lambda r: r[0], reverse=vertical)
                sub_pad_across = float(min(max(2, int(round(0.08 * est_f))), 5))
                sub_pad_along = float(max(2, int(round(0.14 * est_f))))
                built: List[Quadrilateral] = []
                for start, breadth, _, _ in ordered_lines:
                    if vertical:
                        col_slice = dmask_tight[:, start : start + breadth]
                        nz_y = np.flatnonzero(col_slice.any(axis=1))
                        if nz_y.size == 0:
                            continue
                        su0 = float(tx0 + start) - sub_pad_across
                        su1 = float(tx0 + start + breadth - 1) + sub_pad_across
                        sv0 = float(ty0 + int(nz_y[0])) - sub_pad_along
                        sv1 = float(ty0 + int(nz_y[-1])) + sub_pad_along
                    else:
                        row_slice = dmask_tight[start : start + breadth, :]
                        nz_x = np.flatnonzero(row_slice.any(axis=0))
                        if nz_x.size == 0:
                            continue
                        su0 = float(tx0 + int(nz_x[0])) - sub_pad_along
                        su1 = float(tx0 + int(nz_x[-1])) + sub_pad_along
                        sv0 = float(ty0 + start) - sub_pad_across
                        sv1 = float(ty0 + start + breadth - 1) + sub_pad_across
                    if su1 - su0 < 2.0 or sv1 - sv0 < 2.0:
                        continue
                    spts = np.round(
                        map_deskew_rect_to_page(su0, sv0, su1, sv1, m_inv, tbx0, tby0)
                    ).astype(np.int32)
                    if cv2.contourArea(spts) <= 1.0:
                        continue
                    sq = Quadrilateral(spts, "", float(score))
                    sq.font_size = float(est_f)
                    sq.direction = direction
                    sq.assigned_direction = direction
                    built.append(sq)
                if len(built) >= 2:
                    sub_quads = built
            return BlockTypography(est_f, direction, line_count, sub_quads, tilt_deg, rot_pts)

    # 正排路径：将投影统计与单行切分严格限定在当前 bbox（含少量边缘容差）范围内，
    # 防止大块纯白底页面上误吸入的远处其他段落污染行数与 sub_quads。
    scale_clip = get_page_resolution_scale(img_h, img_w) if (img_h > 0 and img_w > 0) else 1.0
    bbox_pad = max(4, min(24, int(round(4.0 * scale_clip))))
    bx0_clip = int(np.floor(float(bbox[0]))) - bbox_pad
    by0_clip = int(np.floor(float(bbox[1]))) - bbox_pad
    bx1_clip = int(np.ceil(float(bbox[2]))) + bbox_pad
    by1_clip = int(np.ceil(float(bbox[3]))) + bbox_pad
    cx0 = max(src_x0, bx0_clip)
    cy0 = max(src_y0, by0_clip)
    cx1 = min(src_x0 + source_mask.shape[1], bx1_clip)
    cy1 = min(src_y0 + source_mask.shape[0], by1_clip)
    if cx1 > cx0 and cy1 > cy0 and (
        cx0 > src_x0
        or cy0 > src_y0
        or cx1 < src_x0 + source_mask.shape[1]
        or cy1 < src_y0 + source_mask.shape[0]
    ):
        clipped = source_mask[cy0 - src_y0 : cy1 - src_y0, cx0 - src_x0 : cx1 - src_x0]
        if np.any(clipped):
            source_mask = clipped
            src_x0, src_y0 = cx0, cy0

    mask_bin = source_mask > 0
    mh, mw = mask_bin.shape[:2]
    if mh < 4 or mw < 4:
        return BlockTypography(fallback, default_dir, 1, None, 0.0, None)

    est_f, direction, main_lines, _ = analyze_mask_2d(mask_bin, bw, bh)
    vertical = direction == "v"
    line_count = max(1, len(main_lines))

    # 构造按阅读顺序排列的单行子框（竖排从右到左，横排从上到下），供单行 OCR 自动切行复用
    sub_quads = None
    if len(main_lines) >= 2:
        ordered_lines = sorted(main_lines, key=lambda r: r[0], reverse=vertical)
        pad_across = min(max(2, int(round(0.08 * est_f))), 5)
        pad_along = max(2, int(round(0.14 * est_f)))
        max_x = float(img_w) if img_w > 0 else float(src_x0 + mw + pad_along)
        max_y = float(img_h) if img_h > 0 else float(src_y0 + mh + pad_along)
        built = []
        for start, breadth, _, _ in ordered_lines:
            if vertical:
                col_slice = mask_bin[:, start : start + breadth]
                nz_y = np.flatnonzero(col_slice.any(axis=1))
                if nz_y.size == 0:
                    continue
                sx0 = max(0.0, float(src_x0 + start - pad_across))
                sx1 = min(max_x, float(src_x0 + start + breadth + pad_across))
                sy0 = max(0.0, float(src_y0 + int(nz_y[0]) - pad_along))
                sy1 = min(max_y, float(src_y0 + int(nz_y[-1]) + 1 + pad_along))
            else:
                row_slice = mask_bin[start : start + breadth, :]
                nz_x = np.flatnonzero(row_slice.any(axis=0))
                if nz_x.size == 0:
                    continue
                sx0 = max(0.0, float(src_x0 + int(nz_x[0]) - pad_along))
                sx1 = min(max_x, float(src_x0 + int(nz_x[-1]) + 1 + pad_along))
                sy0 = max(0.0, float(src_y0 + start - pad_across))
                sy1 = min(max_y, float(src_y0 + start + breadth + pad_across))
            if sx1 - sx0 < 2.0 or sy1 - sy0 < 2.0:
                continue
            spts = np.round(
                np.array([[sx0, sy0], [sx1, sy0], [sx1, sy1], [sx0, sy1]], dtype=np.float32)
            ).astype(np.int32)
            sq = Quadrilateral(spts, "", float(score))
            sq.font_size = float(est_f)
            sq.direction = direction
            sq.assigned_direction = direction
            built.append(sq)
        if len(built) >= 2:
            sub_quads = built

    return BlockTypography(est_f, direction, line_count, sub_quads, 0.0, None)
