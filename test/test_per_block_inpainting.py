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


def _per_block_config(*, solid_fill=False, inpainting_size=2048, inpainter="lama_large"):
    return SimpleNamespace(
        ocr=SimpleNamespace(model_bubble_overlap_threshold=0.1),
        inpainter=SimpleNamespace(
            inpainter=inpainter,
            inpainting_precision="fp32",
            inpainting_size=inpainting_size,
            solid_fill_pure_bubbles=solid_fill,
            per_block_inpainting=True,
        ),
    )


def test_per_block_inpainting_uses_refined_mask_and_native_rect_crop(monkeypatch):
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

    captured = {}

    async def fake_dispatch(inpainter, crop, mask, config, inpainting_size, device, verbose):
        captured["crop"] = crop.copy()
        captured["mask"] = mask.copy()
        return crop.copy()

    monkeypatch.setattr(translator_module, "dispatch_inpainting", fake_dispatch)

    result = asyncio.run(
        _translator_for_inpainting()._run_inpainting(_per_block_config(), ctx)
    )

    assert result.shape == image.shape
    # 非 ROCm（CUDA/MPS/CPU）保持自然矩形裁窗，不强行反射补方
    assert captured["crop"].shape[:2] == (8, 10)
    np.testing.assert_array_equal(captured["mask"], refined_mask)
    assert not np.array_equal(captured["mask"], raw_mask)


def test_per_block_inpainting_masks_neighbor_unpainted_text_and_writes_back_only_own():
    """两个不可合并的块（分属略微重叠的不同分镜框）：
    第一个窗看到第二个块时必须把第二个块一并打码（防抄隔壁原文），
    但只回写第一组像素、保留第二组待其专属窗口精修。"""
    image = np.zeros((600, 1200, 3), dtype=np.uint8)
    image[:, :] = (40, 40, 40)
    remaining_mask = np.zeros((600, 1200), dtype=np.uint8)
    remaining_mask[200:400, 350:470] = 255
    remaining_mask[200:400, 510:630] = 255

    panels = [
        (0, 0, 540, 600),
        (490, 0, 1200, 600),
    ]
    captured = []

    async def fake_inpaint(crop, mask):
        captured.append((crop.shape[:2], mask.copy()))
        val = 111 if len(captured) == 1 else 222
        return np.full_like(crop, val)

    result, count = asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, remaining_mask, fake_inpaint, size_limit=2048, panels=panels
        )
    )

    assert count == 2
    assert not remaining_mask.any()
    ctx1 = ballon_fill._default_block_context_px(120, 200)
    win1_x0 = 350 - ctx1
    win1_y0 = 200 - ctx1
    _, mask_win1 = captured[0]
    assert mask_win1[200 - win1_y0:400 - win1_y0, 350 - win1_x0:470 - win1_x0].all()
    assert mask_win1[200 - win1_y0:400 - win1_y0, 510 - win1_x0:540 - win1_x0].all()
    assert (result[200:400, 350:470] == 111).all()
    assert (result[200:400, 510:630] == 222).all()
    assert (result[10, 10] == 40).all()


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
    # 修复模型拿到的是精修蒙版，且在 CPU 下保持自然矩形
    assert captured["inpaint_mask"].shape == (8, 10)
    np.testing.assert_array_equal(captured["inpaint_mask"], refined_mask)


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


def test_overlapping_text_boxes_assign_tightest_without_chaining():
    """文本框重叠时，共享块归属最紧凑的文本框，不跨框传递串联相邻气泡。"""
    labels = np.zeros((40, 40), dtype=np.int32)
    labels[5:10, 5:10] = 1
    labels[5:10, 13:18] = 2
    labels[30:35, 30:35] = 3
    stats = np.array([
        [0, 0, 40, 40, 0],
        [5, 5, 5, 5, 25],
        [13, 5, 5, 5, 25],
        [30, 30, 5, 5, 25],
    ], dtype=np.int64)
    # 框 1 紧凑包围块 1 和块 2；大框 2 与框 1 重叠并同时盖住块 2 和远处的块 3
    regions = [
        SimpleNamespace(xyxy=(4, 4, 19, 11)),
        SimpleNamespace(xyxy=(12, 4, 36, 36)),
    ]

    group_of = ballon_fill._group_components_by_region(labels, stats, regions)

    # 块 2 归属面积更小的框 1（不拆散同气泡两行），且不会把块 3 链式拉进同组
    assert group_of.get(1, 1) == 1
    assert group_of[2] == 1
    assert 3 not in group_of

    # 顺序反转结果完全一致
    group_of_rev = ballon_fill._group_components_by_region(labels, stats, list(reversed(regions)))
    assert group_of_rev == group_of


def test_sparse_region_components_stay_separate():
    """同一大框里相距很远的分散块（如斜向拟声词/四角残余碎块）不能揉成一个超大块。"""
    labels = np.zeros((400, 400), dtype=np.int32)
    labels[20:40, 20:40] = 1
    labels[340:360, 340:360] = 2
    stats = np.array([
        [0, 0, 400, 400, 0],
        [20, 20, 20, 20, 400],
        [340, 340, 20, 20, 400],
    ], dtype=np.int64)
    regions = [SimpleNamespace(xyxy=(15, 15, 365, 365))]

    group_of = ballon_fill._group_components_by_region(labels, stats, regions)
    assert group_of == {}


def test_group_components_skips_merge_when_forcing_downscale():
    """单块都在 size_limit 内、但合并后本体超出 size_limit 强迫缩图时，保持拆分避免被迫缩图。"""
    labels = np.zeros((1800, 1800), dtype=np.int32)
    labels[400:1180, 200:680] = 1
    labels[400:1180, 780:1260] = 2
    stats = np.array([
        [0, 0, 1800, 1800, 0],
        [200, 400, 480, 780, 480 * 780],
        [780, 400, 480, 780, 480 * 780],
    ], dtype=np.int64)
    regions = [SimpleNamespace(xyxy=(190, 390, 1270, 1190))]

    # size_limit=1024：单块 480×780 扩窗 <=1024；合并后宽 1060 > 1024 -> 不合并
    assert ballon_fill._group_components_by_region(
        labels, stats, regions, im_w=1800, im_h=1800, size_limit=1024
    ) == {}
    # size_limit=2048：合并后 1060+2*ctx <= 2048，不会缩图 -> 正常合并
    assert ballon_fill._group_components_by_region(
        labels, stats, regions, im_w=1800, im_h=1800, size_limit=2048
    ) == {2: 1}


def test_canvas_bucket_respects_inpainting_size_limit():
    """固定画布桶覆盖至 2048，且严格不超过用户的 inpainting_size。"""
    assert ballon_fill._canvas_bucket(2000, 2048) == 2048
    assert ballon_fill._canvas_bucket(1200, 2048) == 1536
    assert ballon_fill._canvas_bucket(2000, 1024) == 1024
    assert ballon_fill._canvas_bucket(2000, 768) == 768
    assert ballon_fill._canvas_bucket(300, 512) == 384
    # 上限比最小桶还小时，直接以上限为画布，由 _pad_to_square 等比缩小
    assert ballon_fill._canvas_bucket(300, 200) == 200
    assert ballon_fill._canvas_bucket(300) == 384


def test_per_block_inpainting_bucket_mode_respects_size_limit():
    image = np.zeros((1200, 1200, 3), dtype=np.uint8)
    mask = np.zeros((1200, 1200), dtype=np.uint8)
    mask[400:1000, 400:1000] = 255
    shapes = []

    async def fake_inpaint(crop, crop_mask):
        shapes.append(crop.shape[:2])
        return crop.copy()

    asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, mask, fake_inpaint, size_limit=512, use_canvas_buckets=True)
    )

    assert shapes == [(512, 512)]


def test_per_block_inpainting_non_bucket_mode_keeps_native_rect_and_respects_size_limit():
    image = np.zeros((2400, 1200, 3), dtype=np.uint8)
    mask = np.zeros((2400, 1200), dtype=np.uint8)
    mask[100:2200, 500:580] = 255
    shapes = []

    async def fake_inpaint(crop, crop_mask):
        shapes.append(crop.shape[:2])
        return crop.copy()

    asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, mask, fake_inpaint, size_limit=1024, use_canvas_buckets=False)
    )

    assert len(shapes) == 1
    h, w = shapes[0]
    assert max(h, w) == 1024
    # 自然矩形，不强行补成正方形
    assert w < h


def test_per_block_inpainting_merges_overlapping_windows_within_same_panel_only():
    """同分镜内重叠裁窗合并为 1 次推理；跨分镜绝不合并且各自钳在所属分镜内。"""
    image = np.zeros((1000, 1200, 3), dtype=np.uint8)
    mask = np.zeros((1000, 1200), dtype=np.uint8)
    mask[200:400, 180:280] = 255
    mask[200:400, 340:440] = 255
    mask[200:400, 520:620] = 255

    panels = [
        (0, 0, 500, 1000),
        (500, 0, 1200, 1000),
    ]
    shapes = []

    async def fake_inpaint(crop, crop_mask):
        shapes.append(crop.shape[:2])
        return crop.copy()

    _, count = asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, mask, fake_inpaint, size_limit=2048, panels=panels
        )
    )

    assert count == 2
    ctx = ballon_fill._default_block_context_px(100, 200)
    expected_h = 200 + 2 * ctx
    w1 = min(500, 440 + ctx) - (180 - ctx)
    w2 = (620 + ctx) - 500
    assert sorted(shapes) == sorted([(expected_h, w1), (expected_h, w2)])


def test_expand_block_window_does_not_symmetrically_clip_near_edge():
    """贴近左边缘的细长竖排文字，右侧仍应获得完整自适应上下文而非被对称砍短。"""
    bw, bh = 26, 248
    expected_ctx = ballon_fill._default_block_context_px(bw, bh)
    ex1, ey1, ex2, ey2 = ballon_fill._expand_block_window(
        (5, 300, 5 + bw, 300 + bh),
        im_w=1000,
        im_h=1400,
        limit_rect=(0, 0, 1000, 1400),
        size_limit=2048,
    )
    assert ex1 == 0
    assert ex2 == 5 + bw + expected_ctx
    assert ey1 == 300 - expected_ctx
    assert ey2 == 300 + bh + expected_ctx


def test_cross_panel_straddling_sfx_and_invalid_panels_fallback():
    """跨分镜 50/50 骑缝大字及含 NaN/退化坐标的分镜框能安全回退至整页边界。"""
    norm = ballon_fill._normalize_panels(
        [(0, 0, 500, 1000), (500, 0, 1000, 1000), (float("nan"), 0, 100, 100), (10, 10, 10, 20)],
        1000,
        1000,
    )
    assert norm == [(0, 0, 500, 1000), (500, 0, 1000, 1000)]
    sfx_bbox = (350, 300, 650, 500)
    assert ballon_fill._assign_panel(sfx_bbox, norm) is None
    win = ballon_fill._expand_block_window(sfx_bbox, 1000, 1000, limit_rect=None, size_limit=2048)
    assert win[0] < 350 and win[2] > 650


def test_no_panel_lowres_page_does_not_collapse_distant_blocks():
    """无分镜框时，相距较远的块不会因扩窗串联而退化成整页修复。"""
    image = np.zeros((1000, 700, 3), dtype=np.uint8)
    mask = np.zeros((1000, 700), dtype=np.uint8)
    mask[80:160, 80:130] = 255
    mask[750:830, 520:570] = 255
    shapes = []

    async def fake_inpaint(crop, crop_mask):
        shapes.append(crop.shape[:2])
        return crop.copy()

    _, count = asyncio.run(
        ballon_fill.inpaint_regions_per_block(
            image, mask, fake_inpaint, size_limit=2048, panels=None
        )
    )
    assert count == 2
    assert all(h < 1000 and w < 700 for h, w in shapes)


def test_translator_passes_detected_panels_and_caps_cnn_per_block_size(monkeypatch):
    """验证管线透传 detected_panels，且对 LaMa/AOT 施加 768 单边上限同时尊重更小用户上限与生成式修复器。"""
    from manga_translator.config import Inpainter

    image = np.zeros((2000, 2000, 3), dtype=np.uint8)
    mask = np.zeros((2000, 2000), dtype=np.uint8)
    mask[300:1500, 700:1100] = 255

    async def run_for(inpainter_key, inpainting_size, panels=None):
        shapes = []

        async def fake_dispatch(inpainter, crop, msk, config, req_size, device, verbose):
            shapes.append((crop.shape[:2], req_size))
            return crop.copy()

        monkeypatch.setattr(translator_module, "dispatch_inpainting", fake_dispatch)
        ctx = Context(
            img_rgb=image,
            mask=mask.copy(),
            mask_raw=mask.copy(),
            text_regions=[],
            detected_panels=panels,
        )
        await _translator_for_inpainting()._run_inpainting(
            _per_block_config(inpainting_size=inpainting_size, inpainter=inpainter_key),
            ctx,
        )
        return shapes

    lama_2048 = asyncio.run(run_for(Inpainter.lama_large, 2048))
    assert max(lama_2048[0][0]) == ballon_fill.PER_BLOCK_CNN_MAX_SIDE
    assert lama_2048[0][1] == ballon_fill.PER_BLOCK_CNN_MAX_SIDE

    lama_512 = asyncio.run(run_for(Inpainter.lama_large, 512))
    assert max(lama_512[0][0]) == 512
    assert lama_512[0][1] == 512

    flux_1024 = asyncio.run(run_for(Inpainter.flux2_klein, 1024))
    assert max(flux_1024[0][0]) == 1024
    assert flux_1024[0][1] == 1024

    # 分镜钳制生效：单块宽 400 在 500 宽分镜内被严格钳制
    clamped = asyncio.run(
        run_for(Inpainter.flux2_klein, 2048, panels=[(650.0, 200.0, 1150.0, 1700.0)])
    )
    assert clamped[0][0][1] <= 500


def test_should_use_per_block_canvas_buckets_only_on_rocm_by_default(monkeypatch):
    monkeypatch.delenv("MANGA_INPAINT_CANVAS_BUCKETS", raising=False)
    monkeypatch.setattr(translator_module.torch.version, "hip", None, raising=False)
    assert translator_module._should_use_per_block_canvas_buckets("cuda") is False
    assert translator_module._should_use_per_block_canvas_buckets("cuda:0") is False
    assert translator_module._should_use_per_block_canvas_buckets("cpu") is False
    assert translator_module._should_use_per_block_canvas_buckets("mps") is False

    monkeypatch.setattr(translator_module.torch.version, "hip", "6.2.0", raising=False)
    assert translator_module._should_use_per_block_canvas_buckets("cuda") is True
    assert translator_module._should_use_per_block_canvas_buckets("cuda:0") is True
    assert translator_module._should_use_per_block_canvas_buckets("cpu") is False

    monkeypatch.setenv("MANGA_INPAINT_CANVAS_BUCKETS", "0")
    assert translator_module._should_use_per_block_canvas_buckets("cuda") is False
    monkeypatch.setenv("MANGA_INPAINT_CANVAS_BUCKETS", "1")
    assert translator_module._should_use_per_block_canvas_buckets("cpu") is True


def test_pad_to_square_reflect_does_not_extrude_edge_mask_bar():
    """贴边裁窗用 BORDER_REFLECT 补边，不能像 BORDER_REPLICATE 那样把贴边蒙版拉成贯穿整画布的白条。"""
    msk = np.zeros((150, 80), dtype=np.uint8)
    msk[70:80, 75:80] = 255
    crop = np.zeros((150, 80, 3), dtype=np.uint8)

    _crop_sq, msk_sq, ch, cw = ballon_fill._pad_to_square(crop, msk, 256)

    assert (ch, cw) == (150, 80)
    # 镜像补边只会在对称位置出现局部块，不会把右边缘整条 176px 全部拉成 255
    assert not msk_sq[70:80, cw:].all()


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


def test_pad_to_square_keeps_single_pixel_when_downscaling():
    """大幅缩小掩码时，单个白像素不能被 uint8 面积平均舍入成 0。

    2048→64 的倍率下，一个白像素在 32×32 块里的均值约 0.25；uint8 上做
    INTER_AREA 会直接舍入成 0，后面的 >0 判据就丢了这个笔画，但 remaining_mask
    仍会按标签清除，于是字留下却被标记成已修复。
    """
    crop = np.zeros((2048, 2048, 3), dtype=np.uint8)
    msk = np.zeros((2048, 2048), dtype=np.uint8)
    msk[1000, 1000] = 255

    _crop_s, msk_s = ballon_fill._downscale_crop_and_mask(crop, msk, 64)
    assert msk_s.shape == (64, 64)
    assert np.count_nonzero(msk_s) == 1

    _crop_sq, msk_sq, ch, cw = ballon_fill._pad_to_square(crop, msk, 64)

    assert (ch, cw) == (64, 64)
    assert np.count_nonzero(msk_sq) == 1


def test_clear_cuda_per_block_caches_guards_and_order(monkeypatch):
    from contextlib import nullcontext

    events = []

    class _FakePlanCacheSlot:
        def __init__(self, idx):
            self.idx = idx

        def clear(self):
            events.append(("cufft", self.idx))

    class _FakePlanCacheManager:
        def __getitem__(self, idx):
            return _FakePlanCacheSlot(idx)

        def clear(self):
            events.append(("cufft", "default"))

    monkeypatch.setattr(translator_module.torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(translator_module.torch.cuda, "current_device", lambda: 0)
    monkeypatch.setattr(translator_module.torch.cuda, "device", lambda idx: nullcontext())
    monkeypatch.setattr(
        translator_module.torch.cuda,
        "empty_cache",
        lambda: events.append(("empty_cache", None)),
    )
    monkeypatch.setattr(
        translator_module.torch.backends.cuda,
        "cufft_plan_cache",
        _FakePlanCacheManager(),
        raising=False,
    )
    monkeypatch.setattr(translator_module.torch.version, "hip", None, raising=False)

    # Non-CUDA devices are skipped
    for dev in (None, "cpu", "mps", translator_module.torch.device("cpu")):
        translator_module._clear_cuda_per_block_caches(dev)
    assert events == []

    # ROCm (HIP) is skipped
    monkeypatch.setattr(translator_module.torch.version, "hip", "6.2.0", raising=False)
    translator_module._clear_cuda_per_block_caches("cuda:0")
    assert events == []

    # NVIDIA CUDA (str and torch.device) clears cufft plan cache before empty_cache
    monkeypatch.setattr(translator_module.torch.version, "hip", None, raising=False)
    translator_module._clear_cuda_per_block_caches("cuda")
    translator_module._clear_cuda_per_block_caches(translator_module.torch.device("cuda:1"))
    assert events == [
        ("cufft", 0),
        ("empty_cache", None),
        ("cufft", 1),
        ("empty_cache", None),
    ]


def test_per_block_inpainting_clears_cuda_caches_on_shape_change_and_exit(monkeypatch):
    translator = _translator_for_inpainting()
    translator.device = "cuda"
    config = _per_block_config(solid_fill=False)

    async def fake_dispatch(inpainter, crop, crop_mask, *args, **kwargs):
        return crop.copy()

    monkeypatch.setattr(translator_module, "dispatch_inpainting", fake_dispatch)
    monkeypatch.setattr(translator_module.torch.version, "hip", None, raising=False)

    clear_calls = []
    monkeypatch.setattr(
        translator_module,
        "_clear_cuda_per_block_caches",
        lambda device: clear_calls.append(device),
    )

    image = np.full((600, 600, 3), 255, dtype=np.uint8)

    # 3 blocks with distinct sizes -> 2 shape transitions + 1 finally cleanup
    mask_varied = np.zeros((600, 600), dtype=np.uint8)
    mask_varied[20:40, 20:40] = 255
    mask_varied[150:210, 150:210] = 255
    mask_varied[350:470, 350:470] = 255
    asyncio.run(
        translator._run_inpainting(
            config,
            Context(img_rgb=image, mask=mask_varied, text_regions=[]),
        )
    )
    assert len(clear_calls) == 3

    # 2 blocks with identical sizes -> 0 mid-loop transitions + 1 finally cleanup
    clear_calls.clear()
    mask_same = np.zeros((600, 600), dtype=np.uint8)
    mask_same[100:140, 100:140] = 255
    mask_same[400:440, 400:440] = 255
    asyncio.run(
        translator._run_inpainting(
            config,
            Context(img_rgb=image, mask=mask_same, text_regions=[]),
        )
    )
    assert len(clear_calls) == 1

    # 0 blocks -> 0 cleanups
    clear_calls.clear()
    asyncio.run(
        translator._run_inpainting(
            config,
            Context(img_rgb=image, mask=np.zeros((600, 600), dtype=np.uint8), text_regions=[]),
        )
    )
    assert len(clear_calls) == 0

    # Cancellation mid-page still runs finally cleanup
    clear_calls.clear()
    calls = 0

    async def cancel_on_second(inpainter, crop, crop_mask, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError()
        return crop.copy()

    monkeypatch.setattr(translator_module, "dispatch_inpainting", cancel_on_second)
    try:
        asyncio.run(
            translator._run_inpainting(
                config,
                Context(img_rgb=image, mask=mask_varied.copy(), text_regions=[]),
            )
        )
        assert False, "expected CancelledError"
    except asyncio.CancelledError:
        pass
    assert len(clear_calls) == 2
