"""右键“抹字 / 整框涂抹蒙版”两个动作的测试。"""

import _bootstrap  # noqa: F401, I001

import logging
from types import SimpleNamespace

import numpy as np
import pytest

from editor.commands import MaskEditCommand  # noqa: E402
from editor.controller_inpaint_service import (  # noqa: E402
    EditorControllerInpaintService,
)
from editor.mask_region import (  # noqa: E402
    build_regions_mask,
    local_rect_from_quad,
    normalize_mask_for_shape,
    region_bounds,
    region_frame_bounds,
    region_frame_polygon_world,
)

SHAPE = (100, 120)


def _region(x1=20, y1=30, x2=60, y2=70):
    return {
        "lines": [[[x1, y1], [x2, y1], [x2, y2], [x1, y2]]],
        "center": [(x1 + x2) / 2, (y1 + y2) / 2],
    }


def test_whole_box_fills_bounding_rectangle():
    mask = build_regions_mask([_region()], SHAPE, whole_box=True)

    assert mask.shape == SHAPE
    assert mask[30, 20] == 255
    assert mask[70, 60] == 255
    assert mask[50, 40] == 255
    # 框外保持空白
    assert mask[10, 10] == 0
    assert mask[90, 110] == 0


def test_erase_text_keeps_only_the_text_polygon():
    region = {
        "lines": [
            [[20, 30], [60, 30], [60, 40], [20, 40]],
            [[20, 60], [60, 60], [60, 70], [20, 70]],
        ]
    }
    mask = build_regions_mask([region], SHAPE, whole_box=False)

    assert mask[35, 40] == 255
    assert mask[65, 40] == 255
    # 两行文字之间的空隙不会被抹掉
    assert mask[50, 40] == 0


def test_erase_text_falls_back_to_box_without_polygons():
    region = {"white_frame_rect_local": [-10, -10, 10, 10], "center": [50, 50]}
    mask = build_regions_mask([region], SHAPE, whole_box=False)

    assert mask[50, 50] == 255
    assert mask[41, 41] == 255
    assert mask[10, 10] == 0


def test_multiple_regions_are_unioned():
    mask = build_regions_mask(
        [_region(10, 10, 30, 30), _region(70, 10, 90, 30)],
        SHAPE,
        whole_box=True,
    )

    assert mask[20, 20] == 255
    assert mask[20, 80] == 255
    assert mask[20, 50] == 0


def test_region_bounds_returns_none_without_geometry():
    assert region_bounds({}) is None
    assert region_bounds({"center": [10, 10]}) is None


class _FakeModel:
    def __init__(self, regions, mask=None, rgb_shape=None):
        self._regions = regions
        self._mask = mask
        self._rgb = (
            None
            if rgb_shape is None
            else np.zeros((rgb_shape[0], rgb_shape[1], 3), dtype=np.uint8)
        )
        self.repairs = []

    def get_regions(self):
        return self._regions

    def get_refined_mask(self):
        return self._mask

    def set_refined_mask(self, mask, *, repair=None):
        self._mask = mask
        self.repairs.append(repair)
        return mask

    def get_source_rgb(self):
        return self._rgb


def _service(model):
    controller = SimpleNamespace(
        logger=logging.getLogger("test-region-mask"),
        execute_command=lambda command: command.redo(),
        model=model,
    )
    return EditorControllerInpaintService(controller)


def test_mask_regions_marks_text_area_and_triggers_repair():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=False) is True
    assert model._mask is not None
    assert model._mask.shape == SHAPE
    assert model._mask[35, 40] == 255
    # 不传 repair：普通 delta 已覆盖新增像素，传了会把整块相连蒙版一起重修
    assert model.repairs[-1] is None


def test_mask_regions_whole_box_uses_rectangle():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask[50, 40] == 255


def test_mask_regions_keeps_existing_mask_pixels():
    existing = np.zeros(SHAPE, dtype=np.uint8)
    existing[5:15, 5:15] = 255
    model = _FakeModel([_region()], mask=existing, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask[10, 10] == 255
    assert model._mask[50, 40] == 255


def test_mask_regions_retriggers_repair_without_adding_undo_command_when_already_masked():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    controller = _RecordingController(model)
    service = EditorControllerInpaintService(controller)

    assert service.mask_regions([0], whole_box=True) is True
    first = model._mask.copy()
    assert len(controller.commands) == 1

    # 再次作用于已被覆盖的区域：不新增撤销记录、蒙版像素不变，但携带 repair 触发重修
    assert service.mask_regions([0], whole_box=True) is True
    assert len(controller.commands) == 1
    assert np.array_equal(model._mask, first)
    assert model.repairs[-1] is not None
    assert model.repairs[-1][50, 40] == 255


def test_mask_regions_emits_delta_on_already_translated_editor_model():
    from editor.document_state import DocumentSnapshot
    from editor.editor_model import EditorModel

    model = EditorModel()
    existing_mask = np.zeros(SHAPE, dtype=np.uint8)
    existing_mask[25:75, 15:65] = 255
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png",
            image=np.zeros((SHAPE[0], SHAPE[1], 3), dtype=np.uint8),
            regions=[_region()],
            raw_mask=existing_mask,
        )
    )
    deltas = []
    model.effective_mask_delta_changed.connect(lambda _mask, delta: deltas.append(delta))
    controller = _RecordingController(model)
    service = EditorControllerInpaintService(controller)

    assert service.mask_regions([0], whole_box=False) is True
    assert controller.commands == []
    assert len(deltas) == 1
    assert deltas[0].added[50, 40] == 255
    assert not np.any(deltas[0].removed)


def test_mask_regions_ignores_invalid_indices():
    model = _FakeModel([_region()], mask=None, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([], whole_box=True) is False
    assert service.mask_regions([5, "x"], whole_box=True) is False
    assert model._mask is None


def test_mask_is_normalized_to_source_image_shape():
    """已有蒙版分辨率与源图不同时，统一到源图尺寸再修复。"""
    existing = np.zeros((40, 50), dtype=np.uint8)
    existing[0:5, 0:5] = 255
    model = _FakeModel([_region(10, 10, 30, 30)], mask=existing, rgb_shape=SHAPE)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask.shape == SHAPE
    # 旧蒙版的笔画被放大保留（左上角仍有覆盖）
    assert model._mask[2, 2] == 255
    assert model._mask[20, 20] == 255


def test_mask_points_use_source_coordinates_when_mask_is_coarser():
    """半尺寸蒙版升到源图尺寸后，区域坐标不需要再缩放。"""
    image_shape = (200, 200)
    half_mask = np.zeros((100, 100), dtype=np.uint8)
    model = _FakeModel([_region(40, 40, 120, 120)], mask=half_mask, rgb_shape=image_shape)
    service = _service(model)

    assert service.mask_regions([0], whole_box=True) is True
    assert model._mask.shape == (200, 200)
    # 图像坐标 40..120 直接落在源图坐标上
    assert model._mask[80, 80] == 255
    assert model._mask[20, 20] == 0


def test_whole_box_follows_the_moved_white_frame():
    """白框被拖动后整框涂抹应跟随白框，而不是旧的文字顶点。"""
    region = {
        "lines": [[[10, 10], [40, 10], [40, 30], [10, 30]]],
        "center": [25.0, 20.0],
        # 白框已移到右侧更大范围（本地坐标，相对 center）
        "white_frame_rect_local": [60.0, 40.0, 120.0, 90.0],
        "has_custom_white_frame": True,
    }

    mask = build_regions_mask([region], (200, 200), whole_box=True)

    assert mask[70, 120] == 255      # 新白框内
    assert mask[20, 25] == 0         # 旧文字位置不再被涂抹


def test_whole_box_handles_rotated_frame():
    region = {
        "center": [100.0, 100.0],
        "angle": 90.0,
        "white_frame_rect_local": [-50.0, -10.0, 50.0, 10.0],
        "has_custom_white_frame": True,
    }

    mask = build_regions_mask([region], (200, 200), whole_box=True)

    # 旋转 90° 后该框在图像上是 20 宽 × 100 高的竖条
    assert mask[100, 100] == 255
    assert mask[60, 100] == 255
    assert mask[100, 160] == 0


class _RecordingController:
    """记录命令的控制器：execute_command 兼做 redo，便于回放撤销栈。"""

    def __init__(self, model):
        self.model = model
        self.logger = logging.getLogger("test-region-mask")
        self.commands = []

    def execute_command(self, command):
        command.redo()
        self.commands.append(command)


def test_undo_brush_keeps_strokes_outside_patch_after_mask_was_normalized():
    """异尺寸蒙版：区域操作统一分辨率后，撤销旧画笔命令不能丢 patch 外的笔画。

    已有蒙版是半尺寸 40×50，画笔命令只在局部 patch 上记录差异（_mask_shape 为
    40×50）。随后区域操作把蒙版统一到源图尺寸 100×120，撤销时若按旧分辨率重建
    零图，patch 之外的笔画会全部消失。
    """
    small = np.zeros((40, 50), dtype=np.uint8)
    small[4:14, 4:14] = 255
    model = _FakeModel([_region()], mask=small, rgb_shape=SHAPE)
    controller = _RecordingController(model)
    service = EditorControllerInpaintService(controller)

    # 1) 画笔命令：在 40×50 蒙版上加一笔，与已有笔画不重叠
    old_brush = model.get_refined_mask().copy()
    new_brush = old_brush.copy()
    new_brush[30:36, 38:44] = 255
    brush = MaskEditCommand(model, old_brush, new_brush)
    brush.redo()
    controller.commands.append(brush)

    # 2) 区域操作把蒙版统一到源图尺寸
    assert service.mask_regions([0], whole_box=True) is True
    region_command = controller.commands[-1]
    assert model.get_refined_mask().shape == SHAPE

    # 3) 依次撤销：区域操作 → 画笔命令
    region_command.undo()
    brush.undo()

    mask = model.get_refined_mask()
    assert mask.shape == SHAPE, "撤销后蒙版应保持源图尺寸"
    assert np.any(mask[0:35, 0:35]), "画笔 patch 之外的原始笔画被丢掉了"
    assert not np.any(mask[74:92, 90:107]), "画笔新增的那一笔没有被撤销"

    # 4) 重做画笔命令：patch 需要重新映射回放大后的坐标
    brush.redo()
    assert np.any(model.get_refined_mask()[74:92, 90:107]), "redo 没有把新增笔画放回去"


def _nn_resize(mask, dst_shape):
    """独立的整图最近邻缩放参照实现（不依赖被测代码）。"""
    src_h, src_w = mask.shape[:2]
    rows = np.minimum(np.arange(dst_shape[0]) * src_h // dst_shape[0], src_h - 1)
    cols = np.minimum(np.arange(dst_shape[1]) * src_w // dst_shape[1], src_w - 1)
    return mask[rows][:, cols]


def test_resized_patch_uses_global_sampling_position():
    """异尺寸映射时 patch 必须按整张旧图的坐标取样，不能按 patch 自身宽高重算。

    宽 50→80、旧 patch 列 ``[11,14)`` 映射到 ``[18,23)`` 时，目标列 21 应取旧列
    13。若按 patch 局部比例缩放（3→5），会取到旧列 12，撤销时漏恢复笔画。
    """
    rng = np.random.default_rng(7)
    src_shape = (50, 50)
    dst_shape = (50, 80)
    small = ((rng.random(src_shape) > 0.55) * 255).astype(np.uint8)

    bounds = (0, 50, 11, 14)
    dst_bounds = MaskEditCommand._scale_bounds(bounds, src_shape, dst_shape)
    # 先单独钉住边界，避免边界算错时预期值和实际值一起漂
    assert dst_bounds == (0, 50, 18, 23)
    patch = small[bounds[0]:bounds[1], bounds[2]:bounds[3]]

    out = MaskEditCommand._resize_patch(patch, bounds, dst_bounds, src_shape, dst_shape)
    expected = _nn_resize(small, dst_shape)[
        dst_bounds[0]:dst_bounds[1], dst_bounds[2]:dst_bounds[3]
    ]
    assert np.array_equal(out, expected), "patch 取样位置与整图缩放不一致"


def test_brush_redo_scales_repair_mask_after_region_op():
    """异尺寸画笔命令重做时 repair_mask 也要缩放，否则 replace_masks 抛 ValueError。

    真实画笔提交时 repair 是整张 stroke_mask（旧分辨率）。区域操作统一分辨率后
    再重做，原样传下去会撞上 ``repair mask must match the effective mask``。
    """
    from editor.document_state import DocumentSnapshot
    from editor.editor_model import EditorModel

    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png", image=np.zeros((SHAPE[0], SHAPE[1], 3), dtype=np.uint8)
        )
    )

    small = np.zeros((40, 50), dtype=np.uint8)
    small[4:14, 4:14] = 255
    model.set_refined_mask(small.copy())

    old_mask = model.get_refined_mask().copy()
    new_mask = old_mask.copy()
    new_mask[30:36, 38:44] = 255
    command = MaskEditCommand(model, old_mask, new_mask, new_mask.copy())
    command.redo()

    # 区域操作把蒙版统一到源图尺寸（用独立的最近邻放大模拟）
    model.set_refined_mask(_nn_resize(model.get_refined_mask(), SHAPE))
    assert model.get_refined_mask().shape == SHAPE

    command.undo()
    command.redo()  # 修复前这里抛 ValueError: repair mask must match the effective mask

    mask = model.get_refined_mask()
    assert mask.shape == SHAPE
    assert np.any(mask[74:92, 90:107]), "redo 没有把新增笔画放回去"


def test_scaled_bounds_avoid_float_drift():
    """100→110 时 50 应映射到 55，浮点算会得到 56，撤销漏掉第 55 列。"""
    src_shape = (100, 100)
    dst_shape = (110, 110)

    y_min, y_max, x_min, x_max = MaskEditCommand._scale_bounds(
        (50, 60, 50, 60), src_shape, dst_shape
    )

    assert (x_min, x_max) == (55, 66)
    assert (y_min, y_max) == (55, 66)


def test_normalization_and_patch_replay_sample_the_same_column():
    """蒙版归一化与撤销补丁回放必须用同一套最近邻映射。

    cv2.INTER_NEAREST 按浮点比例取整：100→130 时目标列 39 取源列 29，而整数
    公式取源列 30。两者不一致时，撤销会漏掉目标列 39 上由源列 29 带来的笔画。
    """
    src_shape = (6, 100)
    dst_shape = (8, 130)

    for col in range(src_shape[1]):
        mask = np.zeros(src_shape, dtype=np.uint8)
        mask[:, col] = 255
        normalized = normalize_mask_for_shape(mask, dst_shape)
        replayed = MaskEditCommand._resize_mask(mask, src_shape, dst_shape)
        assert np.array_equal(normalized, replayed), (
            f"源列 {col} 的归一化结果与补丁回放不一致"
        )


def test_undo_brush_leaves_no_residue_after_non_integer_normalization():
    """非整数倍率（100→130）归一化后，撤销画笔命令不能留下残余笔画。"""
    small_shape = (60, 100)
    source_shape = (70, 130)
    model = _FakeModel([_region()], mask=np.zeros(small_shape, dtype=np.uint8),
                       rgb_shape=source_shape)
    controller = _RecordingController(model)
    service = EditorControllerInpaintService(controller)

    # 画笔在源列 29 所在的局部 patch 上画一笔；cv2 的映射会把它扩散到目标列 39
    old_brush = model.get_refined_mask().copy()
    new_brush = old_brush.copy()
    new_brush[5:20, 26:30] = 255
    brush = MaskEditCommand(model, old_brush, new_brush)
    brush.redo()
    controller.commands.append(brush)

    assert service.mask_regions([0], whole_box=True) is True
    assert model.get_refined_mask().shape == source_shape

    controller.commands[-1].undo()
    brush.undo()

    assert not np.any(model.get_refined_mask()), "撤销后仍残留被缩放扩散出来的笔画"


def test_scaled_bounds_stays_empty_when_patch_falls_between_pixels():
    """100→50 缩小一半时，源列 [11,12) 映射出来必须是空区间。

    最近邻取样只取偶数源列（目标列 c 取源列 2c），单列宽的笔画没有任何目标
    像素取样自它。撑成 1 像素会把补丁写到取样自源列 12 的那个像素上。
    """
    src_shape = (100, 100)
    dst_shape = (50, 50)

    y_min, y_max, x_min, x_max = MaskEditCommand._scale_bounds(
        (0, 100, 11, 12), src_shape, dst_shape
    )

    assert (y_min, y_max) == (0, 50)
    assert (x_min, x_max) == (6, 6)


def test_undo_empty_target_range_keeps_neighbour_stroke():
    """缩小比例下空区间不能写补丁，否则会清掉取样自邻近源列的另一条笔画。"""
    from editor.document_state import DocumentSnapshot
    from editor.editor_model import EditorModel

    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png",
            image=np.zeros((100, 100, 3), dtype=np.uint8),
        )
    )

    old_mask = np.zeros((100, 100), dtype=np.uint8)
    old_mask[:, 12] = 255  # 邻居笔画：缩到 50 宽后落在目标列 6
    model.set_refined_mask(old_mask.copy())

    new_mask = old_mask.copy()
    new_mask[:, 11] = 255  # 本次画笔新增的那一列
    command = MaskEditCommand(model, old_mask, new_mask)
    command.redo()

    # 区域操作把蒙版缩到一半（独立最近邻实现，模拟归一化）
    model.set_refined_mask(_nn_resize(model.get_refined_mask(), (50, 50)))
    assert model.get_refined_mask()[6].any()

    command.undo()

    assert model.get_refined_mask()[6].any(), "撤销把邻居笔画的列一起清掉了"


def test_local_rect_from_quad_keeps_unrotated_size():
    """90° 模板下存的必须是未旋转的 80×40，不能是旋转后 40×80 的外接框。"""
    # 用户画的 80×40 框在 angle=90 的图像坐标里是 40×80 的四边形
    quad = [[20.0, -40.0], [20.0, 40.0], [-20.0, 40.0], [-20.0, -40.0]]

    local = local_rect_from_quad(quad)

    assert local == [-40.0, -20.0, 40.0, 20.0]

    region = {
        "lines": [quad],
        "center": [0.0, 0.0],
        "angle": 90,
        "white_frame_rect_local": local,
        "has_custom_white_frame": True,
    }
    text = region_bounds(region)
    frame = region_frame_bounds(region)

    # 白框只旋转一次，正好落在 lines 多边形上（旧写法会得到 80×40）
    assert frame == pytest.approx(text)
    assert round(frame[2] - frame[0]) == 40
    assert round(frame[3] - frame[1]) == 80


def test_whole_box_fills_exact_45deg_rotated_rect_without_aabb_bloat():
    """45° 细长旋转框整框涂抹必须只填倾斜矩形本身，不能误抹 AABB 角落的正常画面。"""
    region = {
        "center": [100.0, 100.0],
        "angle": 45.0,
        "white_frame_rect_local": [-50.0, -8.0, 50.0, 8.0],
        "has_custom_white_frame": True,
    }
    mask = build_regions_mask([region], (200, 200), whole_box=True)

    # 旋转后框沿主对角线 (y = x) 延伸：对角线上在框内，副对角线（AABB 角落）必须在框外
    assert mask[100, 100] == 255
    assert mask[128, 128] == 255
    assert mask[72, 72] == 255
    assert mask[72, 128] == 0
    assert mask[128, 72] == 0


def test_whole_box_fills_exact_perspective_trapezoid_quad():
    """透视梯形白框（自定义与自动渲染透视框）整框涂抹必须严格贴合梯形，不能涂坏斜边外画面。"""
    # 局部坐标上窄下宽的梯形：上边 x in [-10, 10], y=-40；下边 x in [-50, 50], y=40
    trapezoid = [[-10.0, -40.0], [10.0, -40.0], [50.0, 40.0], [-50.0, 40.0]]
    for field, has_custom in (
        ("white_frame_quad_local", True),
        ("render_box_quad_local", False),
    ):
        region = {
            "center": [100.0, 100.0],
            "angle": 0.0,
            field: trapezoid,
            "has_custom_white_frame": has_custom,
        }
        poly = region_frame_polygon_world(region)
        assert poly is not None and len(poly) == 4
        mask = build_regions_mask([region], (200, 200), whole_box=True)
        # 梯形内部被涂满
        assert mask[100, 100] == 255
        assert mask[130, 65] == 255
        assert mask[130, 135] == 255
        # 上部两侧位于外接矩形内但在梯形斜边外，必须保持 0
        assert mask[65, 65] == 0
        assert mask[65, 135] == 0


def test_whole_box_respects_render_box_priority_and_missing_center():
    """普通未拖框区域优先跟随 render_box_rect_local（忽略残留自定义框），并兼容无 center 旧工程。"""
    region = {
        "lines": [[[80.0, 80.0], [120.0, 80.0], [120.0, 120.0], [80.0, 120.0]]],
        # 故意不写 center（旧工程），且写一个不应生效的残留 white_frame_rect_local
        "has_custom_white_frame": False,
        "white_frame_rect_local": [-90.0, -90.0, -70.0, -70.0],
        "render_box_rect_local": [30.0, -20.0, 70.0, 20.0],
    }
    mask = build_regions_mask([region], (200, 200), whole_box=True)

    # lines 中心为 (100, 100)，render_box 落在 x=[130, 170], y=[80, 120]
    assert mask[100, 150] == 255
    assert mask[20, 20] == 0   # 残留 white_frame 不应生效
    assert mask[100, 100] == 0  # 未退回到旧 lines


def test_erase_text_rotates_stored_unrotated_lines_by_region_angle():
    """按全库契约 lines 存未旋转坐标，带 angle 时抹字必须旋回世界坐标而非涂在未旋转位置。"""
    # 未旋转时是居中于 (100, 100) 的 80×16 横条；angle=90° 后真实文字在图上是 16×80 竖条
    region = {
        "lines": [[[60.0, 92.0], [140.0, 92.0], [140.0, 108.0], [60.0, 108.0]]],
        "center": [100.0, 100.0],
        "angle": 90.0,
    }
    mask = build_regions_mask([region], (200, 200), whole_box=False)

    # 旋转 90° 后的竖条区域 (x=100, y=65..135) 必须被抹掉
    assert mask[70, 100] == 255
    assert mask[130, 100] == 255
    # 未旋转前的横条两端 (x=70/130, y=100) 不能被误抹
    assert mask[100, 70] == 0
    assert mask[100, 130] == 0


def test_whole_box_scales_rotated_quad_accurately_across_resolutions():
    """非等比跨分辨率缩放时，旋转/透视框应在世界坐标缩放而不是先缩局部再旋转。"""
    region = {
        "center": [100.0, 100.0],
        "angle": 90.0,
        "white_frame_rect_local": [-40.0, -10.0, 40.0, 10.0],
        "has_custom_white_frame": True,
    }
    # 源图 (200, 200) -> 蒙版 (100, 400): scale_y=0.5, scale_x=2.0
    # 源世界框为 x=[90, 110], y=[60, 140] -> 缩放后应落在 x=[180, 220], y=[30, 70]
    mask = build_regions_mask(
        [region], (100, 400), whole_box=True, source_shape=(200, 200)
    )
    assert mask[50, 200] == 255
    assert mask[35, 200] == 255
    assert mask[65, 200] == 255
    # 若错在局部坐标先乘 (scale_x, scale_y) 再转 90°，宽/高会互换导致 y=[10, 90] 误涂
    assert mask[15, 200] == 0
    assert mask[85, 200] == 0


def test_erase_text_unions_overlapping_line_polygons():
    """同一区域内多行文字多边形重叠时必须取并集，不能因 cv2.fillPoly 奇偶规则留下空洞。"""
    region = {
        "lines": [
            [[10.0, 10.0], [40.0, 10.0], [40.0, 40.0], [10.0, 40.0]],
            [[20.0, 20.0], [50.0, 20.0], [50.0, 50.0], [20.0, 50.0]],
        ],
    }
    mask = build_regions_mask([region], (60, 60), whole_box=False)

    # 各自独有区域与中间重叠区域 (20..40, 20..40) 均须涂满 255
    assert mask[15, 15] == 255
    assert mask[45, 45] == 255
    assert mask[30, 30] == 255
    assert mask[5, 5] == 0
