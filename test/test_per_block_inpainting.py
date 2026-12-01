import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE_ROOT))

from manga_translator import manga_translator as translator_module  # noqa: E402
from manga_translator.inpainting import ballon_fill  # noqa: E402
from manga_translator.utils import Context, build_bubble_mask_from_mangalens_result  # noqa: E402


class _Region:
    xyxy = (2, 2, 8, 4)


def _translator_for_inpainting():
    translator = object.__new__(translator_module.MangaTranslator)
    translator.device = "cpu"
    translator.verbose = False
    translator._check_cancelled = lambda: None
    translator._get_cuda_memory_snapshot = lambda: None
    translator._log_cuda_memory_snapshot = lambda *args, **kwargs: None
    return translator


def _per_block_config(*, solid_fill=False):
    return SimpleNamespace(
        ocr=SimpleNamespace(model_bubble_overlap_threshold=0.1),
        inpainter=SimpleNamespace(
            inpainter="none",
            inpainting_precision="fp32",
            inpainting_size=2048,
            solid_fill_pure_bubbles=solid_fill,
            per_block_inpainting=True,
        )
    )


def test_per_block_inpainting_uses_refined_mask_and_square_crop(monkeypatch):
    image = np.zeros((8, 10, 3), dtype=np.uint8)
    refined_mask = np.zeros((8, 10), dtype=np.uint8)
    refined_mask[2, 2:5] = 255
    refined_mask[3, 5:8] = 255
    raw_mask = np.full((8, 10), 255, dtype=np.uint8)
    ctx = Context(
        img_rgb=image,
        mask=refined_mask,
        mask_raw=raw_mask,
        text_regions=[],
    )

    monkeypatch.setattr(
        ballon_fill,
        "enlarge_window",
        lambda xyxy, im_w, im_h, ratio: list(xyxy),
    )

    captured = {}

    async def fake_dispatch(inpainter, crop, mask, config, inpainting_size, device, verbose):
        captured["crop"] = crop.copy()
        captured["mask"] = mask.copy()
        return crop.copy()

    monkeypatch.setattr(translator_module, "dispatch_inpainting", fake_dispatch)

    result = asyncio.run(
        _translator_for_inpainting()._run_inpainting(_per_block_config(), ctx)
    )

    refined_crop = refined_mask[2:4, 2:8]
    raw_crop = raw_mask[2:4, 2:8]

    assert result.shape == image.shape
    # 裁窗不再紧贴外接框，而是补到固定画布桶，把模型输入尺寸收敛到常数个
    assert captured["crop"].shape[:2] == (256, 256)
    assert captured["mask"].shape == (256, 256)
    # 有效内容仍在左上角，且用的是精修蒙版而不是原始蒙版
    np.testing.assert_array_equal(captured["mask"][:2, :6], refined_crop)
    assert not np.array_equal(captured["mask"][:2, :6], raw_crop)


def test_per_block_inpainting_isolates_refined_mask_components(monkeypatch):
    image = np.zeros((8, 14, 3), dtype=np.uint8)
    remaining_mask = np.zeros((8, 14), dtype=np.uint8)
    remaining_mask[2:4, 2:4] = 255
    remaining_mask[2:4, 9:11] = 255
    windows = []
    captured_masks = []

    def fake_enlarge_window(xyxy, im_w, im_h, ratio):
        windows.append((list(xyxy), ratio))
        return [0, 0, im_w, im_h]

    async def fake_inpaint(crop, mask):
        captured_masks.append(mask.copy())
        return crop.copy()

    monkeypatch.setattr(ballon_fill, "enlarge_window", fake_enlarge_window)

    result, count = asyncio.run(
        ballon_fill.inpaint_regions_per_block(image, remaining_mask, fake_inpaint)
    )

    assert count == 2
    assert windows == [([2, 2, 4, 4], 2.0), ([9, 2, 11, 4], 2.0)]
    assert [np.count_nonzero(mask[:8, :14]) for mask in captured_masks] == [4, 4]
    assert captured_masks[0][2:4, 2:4].all()
    assert not captured_masks[0][2:4, 9:11].any()
    assert captured_masks[1][2:4, 9:11].all()
    assert not captured_masks[1][2:4, 2:4].any()
    assert not remaining_mask.any()
    np.testing.assert_array_equal(result, image)


def test_raw_mask_is_reserved_for_solid_fill(monkeypatch):
    image = np.zeros((8, 10, 3), dtype=np.uint8)
    refined_mask = np.zeros((8, 10), dtype=np.uint8)
    refined_mask[2:4, 2:8] = 255
    raw_mask = np.zeros((8, 10), dtype=np.uint8)
    raw_mask[2:4, 4:6] = 255
    ctx = Context(
        img_rgb=image,
        mask=refined_mask,
        mask_raw=raw_mask,
        text_regions=[_Region()],
    )

    monkeypatch.setattr(
        ballon_fill,
        "enlarge_window",
        lambda xyxy, im_w, im_h, ratio: list(xyxy),
    )

    captured = {}
    model_bubble_mask = np.zeros((8, 10), dtype=np.uint8)
    model_bubble_mask[1:6, 1:9] = 255

    def fake_solid_fill(img, mask, text_regions, mask_tight, bubble_mask, overlap_threshold):
        captured["solid_fill_mask"] = mask_tight.copy()
        captured["bubble_mask"] = bubble_mask.copy()
        captured["overlap_threshold"] = overlap_threshold
        return img.copy(), mask.copy(), 0

    async def fake_dispatch(inpainter, crop, mask, config, inpainting_size, device, verbose):
        captured["inpaint_mask"] = mask.copy()
        return crop.copy()

    monkeypatch.setattr(translator_module, "solid_fill_pure_bubbles", fake_solid_fill)
    monkeypatch.setattr(translator_module, "dispatch_inpainting", fake_dispatch)
    monkeypatch.setattr(
        translator_module,
        "detect_bubbles_with_mangalens",
        lambda *args, **kwargs: SimpleNamespace(detections=[]),
    )

    def fake_build_bubble_mask(result, shape, erode_ratio=0.0):
        captured["build_erode_ratio"] = erode_ratio
        return model_bubble_mask.copy()

    real_erode_bubble_mask = translator_module.erode_bubble_mask

    def tracking_erode_bubble_mask(mask, erode_ratio=0.0):
        captured["bubble_erode_ratio"] = erode_ratio
        captured["erode_input"] = mask
        return real_erode_bubble_mask(mask, erode_ratio=erode_ratio)

    monkeypatch.setattr(
        translator_module,
        "build_bubble_mask_from_mangalens_result",
        fake_build_bubble_mask,
    )
    monkeypatch.setattr(translator_module, "erode_bubble_mask", tracking_erode_bubble_mask)

    asyncio.run(
        _translator_for_inpainting()._run_inpainting(
            _per_block_config(solid_fill=True),
            ctx,
        )
    )

    expected_raw = cv2.dilate(
        raw_mask,
        np.ones((5, 5), np.uint8),
        iterations=1,
    )

    # 上下文保留完整气泡蒙版；纯色填充单独使用内缩一像素后的范围。
    expected_bubble_mask = np.zeros_like(model_bubble_mask)
    expected_bubble_mask[2:5, 2:8] = 255

    np.testing.assert_array_equal(captured["solid_fill_mask"], expected_raw)
    np.testing.assert_array_equal(ctx.bubble_mask, model_bubble_mask)
    np.testing.assert_array_equal(captured["bubble_mask"], expected_bubble_mask)
    assert captured["erode_input"] is ctx.bubble_mask
    assert captured["build_erode_ratio"] == 0.0
    assert captured["bubble_erode_ratio"] == 0.02
    assert captured["overlap_threshold"] == 0.1
    # 修复模型拿到的是精修蒙版，且已补到固定画布桶
    assert captured["inpaint_mask"].shape == (256, 256)
    np.testing.assert_array_equal(
        captured["inpaint_mask"][:2, :6], refined_mask[2:4, 2:8]
    )


def test_solid_fill_limits_fill_to_refined_mask_and_excludes_raw_text():
    image = np.full((24, 64, 3), 80, dtype=np.uint8)
    image[2:22, 2:42] = 200
    image[2:22, 2] = (0, 0, 255)
    image[9:13, 9:13] = 0
    image[4, 10] = (123, 123, 123)
    image[9:13, 29:33] = 0

    raw_mask = np.zeros((24, 64), dtype=np.uint8)
    raw_mask[9:13, 9:13] = 255
    raw_mask[9:13, 29:33] = 255
    refined_mask = raw_mask.copy()
    bubble_mask = np.zeros((24, 64), dtype=np.uint8)
    bubble_mask[2:22, 2:22] = 255
    bubble_mask[6:22, 18:42] = 255
    bubble_mask[2:22, 46:62] = 255
    bubble_mask = build_bubble_mask_from_mangalens_result(
        SimpleNamespace(
            raw_result=SimpleNamespace(
                masks=SimpleNamespace(data=(bubble_mask > 0)[None, ...]),
            ),
            detections=[],
        ),
        bubble_mask.shape,
        erode_ratio=0.02,
    )
    regions = [
        SimpleNamespace(xyxy=(9, 9, 13, 13)),
        SimpleNamespace(xyxy=(29, 9, 33, 13)),
    ]

    result, remaining_mask, count = ballon_fill.solid_fill_pure_bubbles(
        image,
        refined_mask,
        regions,
        raw_mask,
        bubble_mask,
        overlap_threshold=0.1,
    )

    assert count == 2
    np.testing.assert_array_equal(result[10, 10], (200, 200, 200))
    np.testing.assert_array_equal(result[10, 30], (200, 200, 200))
    np.testing.assert_array_equal(result[10, 2], (0, 0, 255))
    np.testing.assert_array_equal(result[10, 50], (80, 80, 80))
    # 气泡蒙版覆盖范围大于修复蒙版时，修复蒙版之外的气泡像素不能被纯色填充覆盖。
    np.testing.assert_array_equal(result[4, 10], (123, 123, 123))
    assert not remaining_mask.any()


def test_bubble_mask_builder_supports_component_and_image_ratios():
    masks = np.zeros((1, 200, 200), dtype=np.uint8)
    masks[0, 50:100, 50:100] = 1
    result = SimpleNamespace(
        raw_result=SimpleNamespace(masks=SimpleNamespace(data=masks)),
        detections=[],
    )

    component = build_bubble_mask_from_mangalens_result(
        result, masks.shape[1:], erode_ratio=0.02)
    image = build_bubble_mask_from_mangalens_result(
        result, masks.shape[1:], erode_ratio=0.02, erode_per_component=False)

    assert component[50, 75] == 0 and component[51, 75] == 255
    assert image[53, 75] == 0 and image[54, 75] == 255


def test_overlapping_text_boxes_merge_without_stealing_components():
    """文本框重叠时分组不能被后一个框覆写，否则同框的两行会被拆散。"""
    labels = np.zeros((40, 40), dtype=np.int32)
    labels[5:10, 5:10] = 1
    labels[5:10, 15:20] = 2
    labels[30:35, 30:35] = 3
    stats = np.array([
        [0, 0, 40, 40, 0],
        [5, 5, 5, 5, 25],
        [15, 5, 5, 5, 25],
        [30, 30, 5, 5, 25],
    ], dtype=np.int64)
    # 两个框都穿过块 2：先按 min 实现会把块 1 单独甩出去
    regions = [
        SimpleNamespace(xyxy=(4, 4, 21, 11)),
        SimpleNamespace(xyxy=(14, 4, 36, 36)),
    ]

    group_of = ballon_fill._group_components_by_region(labels, stats, regions)

    # 根节点的 label 自己不需要出现在映射里，调用方会回落到自身
    root = group_of.get(1, 1)
    assert root == group_of[2] == group_of[3]
    assert root == 1


def test_canvas_bucket_respects_inpainting_size_limit():
    """逐块修复的画布不能超过用户的 inpainting_size。"""
    assert ballon_fill._canvas_bucket(2000, 2048) == 1024
    assert ballon_fill._canvas_bucket(2000, 768) == 768
    assert ballon_fill._canvas_bucket(300, 512) == 384
    # 上限比最小桶还小时，直接以上限为画布，由 _pad_to_square 等比缩小
    assert ballon_fill._canvas_bucket(300, 200) == 200
    assert ballon_fill._canvas_bucket(300) == 384


def test_per_block_inpainting_passes_size_limit_to_canvas():
    image = np.zeros((1200, 1200, 3), dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)
    mask[400:1000, 400:1000] = 255
    shapes = []

    async def fake_inpaint(crop, crop_mask):
        shapes.append(crop.shape[:2])
        return crop.copy()

    asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, mask, fake_inpaint, size_limit=512)
    )

    assert shapes == [(512, 512)]


def test_pad_to_square_replicates_instead_of_mirroring_tiny_crop():
    """小裁窗不能镜像：镜像会把一条笔画重复成多条，模型会当成真实网点。"""
    msk = np.zeros((200, 6), dtype=np.uint8)
    msk[100, :] = 255
    crop = np.zeros((200, 6, 3), dtype=np.uint8)

    _crop_sq, msk_sq, ch, cw = ballon_fill._pad_to_square(crop, msk, 256)

    # 内容区只有一条笔画，复制补边后填充区不应再出现第二条
    assert np.count_nonzero(msk_sq[:ch, :cw]) == 6
    assert np.count_nonzero(msk_sq[ch:, :]) == 0


def test_pad_to_square_replicates_when_crop_touches_image_edge():
    """贴图像边缘的裁窗同样改复制，避免把边缘笔画镜像进填充区。"""
    msk = np.zeros((150, 150), dtype=np.uint8)
    msk[140:150, 140:150] = 255
    crop = np.zeros((150, 150, 3), dtype=np.uint8)

    _crop_sq, msk_sq, ch, cw = ballon_fill._pad_to_square(
        crop, msk, 256, touch_edge=True)

    # 复制只会把边缘笔画原样延出去，不会在旁侧再造一条镜像笔画
    assert msk_sq[ch:, 140:150].all()
    assert not msk_sq[ch:, :140].any()
    assert msk_sq[140:150, cw:].all()
    assert not msk_sq[:140, cw:].any()


def test_per_block_write_back_leaves_unselected_pixels_untouched():
    """只回写本组蒙版像素：裁窗内、蒙版外的背景不能被重采样覆盖。"""
    image = np.zeros((120, 120, 3), dtype=np.uint8)
    image[:, :] = (30, 60, 90)
    mask = np.zeros((120, 120), dtype=np.uint8)
    mask[55:65, 55:65] = 255

    async def fake_inpaint(crop, crop_mask):
        # 故意返回整窗被磨平的结果，模拟模型对整块的输出
        return np.full_like(crop, 200)

    # remaining_mask 会被原地清零，先记下背景范围
    background = mask == 0

    result, count = asyncio.run(
        ballon_fill.inpaint_regions_per_block(image, mask, fake_inpaint)
    )

    assert count == 1
    np.testing.assert_array_equal(result[60, 60], (200, 200, 200))
    np.testing.assert_array_equal(result[background], image[background])


def test_touch_edge_detects_all_four_image_edges(monkeypatch):
    """走真实 enlarge_window：四个方向贴边都要判成 touch_edge。"""
    real_pad = ballon_fill._pad_to_square
    seen = []

    def spy(crop, msk, canvas, touch_edge=False):
        seen.append(touch_edge)
        return real_pad(crop, msk, canvas, touch_edge)

    monkeypatch.setattr(ballon_fill, "_pad_to_square", spy)

    boxes = [
        (0, 40, 6, 46),      # 左
        (93, 40, 99, 46),    # 右（enlarge_window 端点是 im_w-1）
        (40, 0, 46, 6),      # 上
        (40, 93, 46, 99),    # 下
    ]
    for x1, y1, x2, y2 in boxes:
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        mask = np.zeros((100, 100), dtype=np.uint8)
        mask[y1:y2, x1:x2] = 255

        async def fake_inpaint(crop, crop_mask):
            return crop.copy()

        asyncio.run(
            ballon_fill.inpaint_regions_per_block(image, mask, fake_inpaint)
        )

    assert seen == [True, True, True, True]


def test_pad_to_square_keeps_single_pixel_when_downscaling():
    """大幅缩小掩码时，单个白像素不能被 uint8 面积平均舍入成 0。

    2048→64 的倍率下，一个白像素在 32×32 块里的均值约 0.25；uint8 上做
    INTER_AREA 会直接舍入成 0，后面的 >0 判据就丢了这个笔画，但 remaining_mask
    仍会按标签清除，于是字留下却被标记成已修复。
    """
    crop = np.zeros((2048, 2048, 3), dtype=np.uint8)
    msk = np.zeros((2048, 2048), dtype=np.uint8)
    msk[1000, 1000] = 255

    _crop_sq, msk_sq, ch, cw = ballon_fill._pad_to_square(crop, msk, 64)

    assert (ch, cw) == (64, 64)
    assert np.count_nonzero(msk_sq) == 1
