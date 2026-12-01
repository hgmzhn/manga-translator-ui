"""逐块修复与纯色兜底的边界行为测试（review 反馈）。"""

import asyncio
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from manga_translator.inpainting.ballon_fill import (  # noqa: E402
    _dominant_color,
    _pad_to_square,
    _uniform_region_around_strokes,
    inpaint_regions_per_block,
)


def test_dominant_color_survives_high_green_values():
    """绿色 >=128 时 int16 左移会回绕，必须按 int32 编码。"""
    pixels = np.array(
        [[0, 200, 0]] * 40 + [[200, 0, 0]] * 10, dtype=np.uint8
    )
    color, share = _dominant_color(pixels)

    assert tuple(int(v) for v in color) == (0, 200, 0)
    assert abs(share - 0.8) < 0.05


def test_split_background_is_left_to_the_model():
    """文字压在黑白两块背景上时不能直接填色，否则另一半会被填平。"""
    crop = np.zeros((80, 80, 3), dtype=np.uint8)
    crop[:, 40:] = 255                      # 右半白、左半黑
    msk = np.zeros((80, 80), dtype=np.uint8)
    msk[30:50, 20:60] = 255                 # 文字横跨两块背景

    fill_mask, _color = _uniform_region_around_strokes(crop, msk)

    assert fill_mask is None


def test_uniform_background_still_fills():
    crop = np.full((80, 80, 3), 250, dtype=np.uint8)
    msk = np.zeros((80, 80), dtype=np.uint8)
    msk[30:50, 30:50] = 255

    fill_mask, color = _uniform_region_around_strokes(crop, msk)

    assert fill_mask is not None
    assert int(color[0]) >= 248


def test_pad_to_square_keeps_thin_strokes_when_shrinking():
    """2048 宽缩到 1024：奇数列的 1px 竖线不能被最近邻采样丢掉。"""
    mask = np.zeros((4, 2048), dtype=np.uint8)
    mask[:, 1::2] = 255

    _crop_sq, msk_sq, ch, cw = _pad_to_square(
        np.zeros((4, 2048, 3), dtype=np.uint8), mask, 1024
    )

    shrunk = msk_sq[:ch, :cw]
    # 原本每一列都是笔画，缩小后不应出现整列空白的"漏采样"
    assert shrunk.shape[1] == 1024
    assert np.all(shrunk.max(axis=0) > 0)


def test_write_back_only_touches_selected_pixels():
    """整块贴回会让未选中背景被重采样；这里要求框外像素逐位不变。"""
    img = np.zeros((120, 120, 3), dtype=np.uint8)
    img[:, :] = (30, 60, 90)
    img[55:65, 55:65] = 255                 # 待修复的文字块

    mask = np.zeros((120, 120), dtype=np.uint8)
    mask[55:65, 55:65] = 255

    async def fake_inpaint(crop, crop_mask):
        # 故意返回"被磨平"的结果，模拟模型重采样整窗
        blurred = np.full_like(crop, 200)
        return blurred

    result, count = asyncio.run(
        inpaint_regions_per_block(img.copy(), mask.copy(), fake_inpaint)
    )

    assert count == 1
    # 文字块被改成模型结果
    assert tuple(int(v) for v in result[60, 60]) == (200, 200, 200)
    # 远离文字块的背景必须原样
    assert tuple(int(v) for v in result[10, 10]) == (30, 60, 90)
    # 裁窗内部、但不在本组蒙版里的像素也不能被动
    outside = result[40, 40]
    assert tuple(int(v) for v in outside) == (30, 60, 90)
