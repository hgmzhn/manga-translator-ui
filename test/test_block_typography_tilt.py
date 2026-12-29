import math

import cv2
import numpy as np

from manga_translator.detection.block_typography import estimate_mask_tilt


def _rotate_cw(mask_bin: np.ndarray, deg: float) -> np.ndarray:
    h, w = mask_bin.shape[:2]
    cx, cy = 0.5 * (w - 1), 0.5 * (h - 1)
    mat = cv2.getRotationMatrix2D((cx, cy), -deg, 1.0)
    cos_a, sin_a = abs(float(mat[0, 0])), abs(float(mat[0, 1]))
    nw = int(math.ceil(w * cos_a + h * sin_a)) + 4
    nh = int(math.ceil(h * cos_a + w * sin_a)) + 4
    mat[0, 2] += 0.5 * (nw - 1) - cx
    mat[1, 2] += 0.5 * (nh - 1) - cy
    rotated = cv2.warpAffine(
        np.where(mask_bin, np.uint8(255), np.uint8(0)),
        mat,
        (nw, nh),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    out = rotated > 0
    ys, xs = np.nonzero(out)
    return out[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]


def _make_staggered_upright_vertical_mask() -> np.ndarray:
    """构造正排单列字形掩码（类似竖排「マーレ!?」）：
    全字块严格竖直（宽度 44px），但中段竖杠、下段左偏竖笔与底端左感叹号恰好沿 ~6.7° 斜线对齐，
    容易在单纯最大化投影能量时产生假倾斜峰。
    """
    mask = np.zeros((196, 44), dtype=np.uint8)
    # 顶部宽字（类似「マ」）
    cv2.rectangle(mask, (0, 2), (43, 12), 255, -1)
    cv2.line(mask, (40, 8), (22, 32), 255, 7)
    cv2.line(mask, (14, 16), (26, 30), 255, 6)
    # 中上部居中竖笔（类似「ー」）
    cv2.rectangle(mask, (16, 46), (25, 89), 255, -1)
    # 中下部左偏竖笔 + 右弯钩（类似「レ」）
    cv2.rectangle(mask, (8, 102), (16, 138), 255, -1)
    cv2.line(mask, (12, 136), (40, 114), 255, 6)
    # 底部并排「!?」（左竖笔 + 右问号）
    cv2.rectangle(mask, (4, 153), (12, 181), 255, -1)
    cv2.circle(mask, (8, 189), 4, 255, -1)
    cv2.ellipse(mask, (30, 162), (9, 8), 0, 180, 390, 255, 5)
    cv2.rectangle(mask, (26, 170), (32, 181), 255, -1)
    cv2.circle(mask, (29, 189), 4, 255, -1)
    return mask > 0


def _make_single_column_mask(n_chars: int = 5, char_size: int = 36, gap: int = 12) -> np.ndarray:
    h = n_chars * (char_size + gap)
    w = char_size
    mask = np.zeros((h, w), dtype=np.uint8)
    for i in range(n_chars):
        y0 = i * (char_size + gap)
        y1 = y0 + char_size - 1
        # 绘制带外框与内部横竖笔的方块字形
        cv2.rectangle(mask, (2, y0 + 2), (w - 3, y1 - 2), 255, 4)
        cv2.line(mask, (w // 2, y0 + 4), (w // 2, y1 - 4), 255, 4)
        cv2.line(mask, (4, (y0 + y1) // 2), (w - 5, (y0 + y1) // 2), 255, 4)
    ys, xs = np.nonzero(mask > 0)
    return (mask > 0)[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]


def _make_staggered_two_column_mask() -> np.ndarray:
    """构造右短左长的双列竖排块（类似「そっ / そんなことは……」）。"""
    mask = np.zeros((320, 110), dtype=np.uint8)
    # 左长列（6 字）
    for i in range(6):
        y0 = 10 + i * 50
        cv2.rectangle(mask, (8, y0), (44, y0 + 36), 255, 4)
        cv2.line(mask, (26, y0 + 4), (26, y0 + 32), 255, 4)
    # 右短列（仅顶部 2 字）
    for i in range(2):
        y0 = 10 + i * 50
        cv2.rectangle(mask, (64, y0), (100, y0 + 36), 255, 4)
        cv2.line(mask, (82, y0 + 4), (82, y0 + 32), 255, 4)
    ys, xs = np.nonzero(mask > 0)
    return (mask > 0)[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]


def test_upright_staggered_single_column_not_false_tilted():
    mask = _make_staggered_upright_vertical_mask()
    tilt_deg, dmask, _, _, _ = estimate_mask_tilt(mask)
    assert tilt_deg == 0.0
    assert dmask is None


def test_upright_staggered_single_row_not_false_tilted():
    mask = np.ascontiguousarray(_make_staggered_upright_vertical_mask().T)
    tilt_deg, dmask, _, _, _ = estimate_mask_tilt(mask)
    assert tilt_deg == 0.0
    assert dmask is None


def test_genuinely_tilted_single_column_preserved():
    base = _make_single_column_mask(n_chars=5)
    for true_deg in (6.0, -8.0, 18.0):
        tilted = _rotate_cw(base, true_deg)
        tilt_deg, dmask, _, _, analysis = estimate_mask_tilt(tilted)
        assert dmask is not None
        assert analysis is not None
        assert analysis[1] == "v"
        assert abs(tilt_deg - true_deg) <= 2.5


def test_genuinely_tilted_single_row_preserved():
    base = np.ascontiguousarray(_make_single_column_mask(n_chars=5).T)
    for true_deg in (10.0, -15.0):
        tilted = _rotate_cw(base, true_deg)
        tilt_deg, dmask, _, _, analysis = estimate_mask_tilt(tilted)
        assert dmask is not None
        assert analysis is not None
        assert analysis[1] == "h"
        assert abs(tilt_deg - true_deg) <= 2.5


def test_genuinely_tilted_staggered_multi_column_preserved():
    base = _make_staggered_two_column_mask()
    tilted = _rotate_cw(base, -7.0)
    tilt_deg, dmask, _, _, analysis = estimate_mask_tilt(tilted)
    assert dmask is not None
    assert analysis is not None
    assert analysis[1] == "v"
    assert len(analysis[2]) >= 2
    assert abs(tilt_deg - (-7.0)) <= 2.5
