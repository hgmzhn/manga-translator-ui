import _bootstrap  # noqa: F401, I001

import numpy as np

from editor.document_state import DocumentSnapshot
from editor.editor_model import EditorModel
from editor.inpaint_state import InpaintArtifact, MaskDelta
from editor.session import EditorSession


def _source(value: int) -> np.ndarray:
    return np.full((5, 7, 3), value, dtype=np.uint8)


def _mask() -> np.ndarray:
    mask = np.zeros((5, 7), dtype=np.uint8)
    mask[1:4, 2:6] = 255
    return mask


def _session() -> EditorSession:
    return EditorSession()


def test_document_owns_one_immutable_source_rgb_projection():
    session = _session()
    source = _source(41)
    session.load_document(DocumentSnapshot(source_path="page-a.png", image=source))

    layers = session.get_display_layers()
    source_rgb = session.get_source_rgb()

    assert layers is not None
    assert layers.source_path == "page-a.png"
    assert layers.source_image is source
    assert layers.inpaint_display_image is source
    assert source_rgb is session.get_source_rgb()
    assert not source_rgb.flags.writeable
    assert not np.shares_memory(source_rgb, source)
    assert session.get_committed_inpaint_artifact() is None


def test_user_source_opacity_survives_inpaint_and_document_switches():
    session = _session()
    session.load_document(
        DocumentSnapshot(source_path="page-a.png", image=_source(31), raw_mask=_mask())
    )
    session.set_original_image_alpha_override(0.37)
    artifact = InpaintArtifact(
        session.get_inpaint_key(),
        _mask(),
        _source(173),
    )

    assert session.install_inpaint_artifact(artifact)
    assert session.get_display_layers().source_opacity == 0.37

    session.clear_document()
    session.load_document(DocumentSnapshot(source_path="page-b.png", image=_source(89)))

    assert session.get_original_image_alpha() == 0.37
    assert session.get_display_layers().source_opacity == 0.37


def test_mask_edit_keeps_last_committed_repair_visible_while_job_runs():
    session = _session()
    source = _source(31)
    mask = _mask()
    session.load_document(
        DocumentSnapshot(source_path="page.png", image=source, raw_mask=mask)
    )
    artifact = InpaintArtifact(
        session.get_inpaint_key(),
        mask,
        _source(177),
    )
    assert session.install_inpaint_artifact(artifact)

    extended = mask.copy()
    extended[0, 0] = 255
    mutation = session.replace_masks(refined=extended)

    assert mutation.delta is not None
    assert session.get_ready_inpaint_artifact() is None
    assert np.array_equal(
        session.get_display_layers().inpaint_display_image,
        artifact.image,
    )
    assert not np.array_equal(
        session.get_display_layers().inpaint_display_image,
        source,
    )


def test_document_switch_clears_old_identity_and_rejects_late_inpaint_result():
    session = _session()
    mask = _mask()
    first_source = _source(19)
    session.load_document(
        DocumentSnapshot(source_path="page-a.png", image=first_source, raw_mask=mask)
    )
    first_identity = session.get_document_identity()
    late_artifact = InpaintArtifact(
        session.get_inpaint_key(),
        mask,
        _source(211),
    )

    session.clear_document()
    cleared_identity = session.get_document_identity()
    session.load_document(
        DocumentSnapshot(source_path="page-b.png", image=_source(67), raw_mask=mask)
    )

    assert cleared_identity is None
    assert first_identity is not None
    assert session.get_document_identity() != first_identity
    assert not session.install_inpaint_artifact(late_artifact)
    layers = session.get_display_layers()
    assert layers.source_path == "page-b.png"
    assert np.all(layers.source_image == 67)
    assert np.all(layers.inpaint_display_image == 67)
    assert session.get_committed_inpaint_artifact() is None


def test_matching_generated_artifact_is_installed_only_for_current_identity():
    session = _session()
    mask = _mask()
    session.load_document(
        DocumentSnapshot(source_path="page.png", image=_source(23), raw_mask=mask)
    )
    artifact = InpaintArtifact(session.get_inpaint_key(), mask, _source(151))

    assert session.install_inpaint_artifact(artifact)
    layers = session.get_display_layers()
    assert np.array_equal(layers.inpaint_display_image, artifact.image)
    assert session.get_committed_inpaint_artifact() is not None

    session.clear_document()
    assert not session.install_inpaint_artifact(artifact)
    assert session.get_committed_inpaint_artifact() is None


def test_raw_and_refined_ui_changes_emit_one_effective_mask_delta():
    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(source_path="page.png", image=_source(29))
    )
    raw_events = []
    refined_events = []
    effective_events = []
    model.raw_mask_changed.connect(raw_events.append)
    model.refined_mask_changed.connect(refined_events.append)
    model.effective_mask_delta_changed.connect(
        lambda mask, delta: effective_events.append((mask, delta))
    )
    mask = _mask()

    model.set_masks(raw=mask, refined=mask)

    assert len(raw_events) == 1
    assert len(refined_events) == 1
    assert len(effective_events) == 1
    effective_mask, delta = effective_events[0]
    assert isinstance(delta, MaskDelta)
    assert np.array_equal(effective_mask, mask)
    assert np.array_equal(delta.added, mask)
    assert not np.any(delta.removed)


def test_repair_delta_reprocesses_an_unchanged_mask():
    model = EditorModel()
    mask = _mask()
    model.apply_document_snapshot(
        DocumentSnapshot(source_path="page.png", image=_source(29), raw_mask=mask)
    )
    original_key = model.get_inpaint_key()
    artifact = InpaintArtifact(original_key, mask, _source(173))
    assert model.install_inpaint_artifact(artifact)

    refined_events = []
    effective_events = []
    model.refined_mask_changed.connect(refined_events.append)
    model.effective_mask_delta_changed.connect(
        lambda effective, delta: effective_events.append((effective, delta))
    )
    stroke = np.zeros_like(mask)
    stroke[2, 3:5] = 255

    mutation = model.set_refined_mask(mask.copy(), repair=stroke)

    assert not mutation.refined_changed
    assert refined_events == []
    assert len(effective_events) == 1
    effective, delta = effective_events[0]
    assert np.array_equal(effective, mask)
    assert np.array_equal(delta.added, mask)
    assert not np.any(delta.removed)
    assert model.get_inpaint_key().mask_revision == original_key.mask_revision + 1
    assert model.get_ready_inpaint_artifact() is None
    assert np.array_equal(
        model.get_display_layers().inpaint_display_image,
        artifact.image,
    )


def test_repair_delta_expands_only_to_touched_connected_components():
    model = EditorModel()
    mask = np.zeros((5, 9), dtype=np.uint8)
    mask[1:4, 1:4] = 255
    mask[1:4, 6:8] = 255
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png",
            image=np.zeros((5, 9, 3), dtype=np.uint8),
            raw_mask=mask,
        )
    )
    stroke = np.zeros_like(mask)
    stroke[2, 2] = 255
    events = []
    model.effective_mask_delta_changed.connect(lambda _, delta: events.append(delta))

    model.set_refined_mask(mask.copy(), repair=stroke)

    expected = np.zeros_like(mask)
    expected[1:4, 1:4] = 255
    assert len(events) == 1
    assert np.array_equal(events[0].added, expected)
    assert not np.any(events[0].removed)


def test_new_bridge_repairs_joined_component_but_undo_removes_only_bridge():
    model = EditorModel()
    mask = np.zeros((3, 7), dtype=np.uint8)
    mask[:, 1:3] = 255
    mask[:, 4:6] = 255
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page.png",
            image=np.zeros((3, 7, 3), dtype=np.uint8),
            raw_mask=mask,
        )
    )
    bridge = np.zeros_like(mask)
    bridge[1, 3] = 255
    joined = np.maximum(mask, bridge)

    added = model.set_refined_mask(joined, repair=bridge).delta
    removed = model.set_refined_mask(mask).delta

    assert np.array_equal(added.added, joined)
    assert not np.any(added.removed)
    assert not np.any(removed.added)
    assert np.array_equal(removed.removed, bridge)


def test_empty_mask_export_uses_the_current_source_image():
    session = _session()
    source = _source(53)
    session.load_document(
        DocumentSnapshot(
            source_path="page.png",
            image=source,
            raw_mask=np.zeros((5, 7), dtype=np.uint8),
        )
    )

    export_base = session.get_export_base()

    assert export_base.kind == "source"
    assert export_base.source_image is source
    assert export_base.render_image is source
    assert export_base.mask is None
    assert export_base.inpaint_key is None


def test_paired_artifact_export_uses_only_its_strictly_paired_image_and_mask():
    session = _session()
    source = _source(61)
    mask = _mask()
    session.load_document(
        DocumentSnapshot(source_path="page.png", image=source, raw_mask=mask)
    )
    artifact = InpaintArtifact(session.get_inpaint_key(), mask, _source(197))
    assert session.install_inpaint_artifact(artifact)

    export_base = session.get_export_base()

    assert export_base.kind == "paired"
    assert export_base.source_image is source
    assert np.array_equal(export_base.render_image, artifact.image)
    assert np.array_equal(export_base.mask, artifact.mask)
    assert export_base.inpaint_key == artifact.key


def test_nonempty_mask_without_artifact_requires_backend_inpaint():
    session = _session()
    source = _source(71)
    mask = _mask()
    session.load_document(
        DocumentSnapshot(source_path="page.png", image=source, raw_mask=mask)
    )

    export_base = session.get_export_base()

    assert export_base.kind == "backend_inpaint"
    assert export_base.source_image is source
    assert export_base.render_image is source
    assert np.array_equal(export_base.mask, mask)
    assert export_base.inpaint_key == session.get_inpaint_key()
    assert session.get_committed_inpaint_artifact() is None


def test_brush_and_eraser_sizes_are_independently_stored_and_switched():
    """测试画笔与橡皮擦尺寸以及各工具组（蒙版/画笔/印章）在 EditorSession 中独立存储与切换。"""
    session = _session()
    assert session.get_brush_size() == 30
    assert session.get_eraser_size() == 30

    # 1. 蒙版组（mask）：画笔与橡皮擦独立设置
    assert session.set_brush_size(15, group="mask")
    assert session.get_brush_size("mask") == 15
    assert session.get_eraser_size("mask") == 30

    assert session.set_eraser_size(60, group="mask")
    assert session.get_eraser_size("mask") == 60
    assert session.get_brush_size("mask") == 15

    session.set_active_tool("brush")
    assert not session.is_eraser_tool()
    assert session.get_active_group() == "mask"
    assert session.get_active_brush_size() == 15

    session.set_active_tool("eraser")
    assert session.is_eraser_tool()
    assert session.get_active_group() == "mask"
    assert session.get_active_brush_size() == 60

    # 2. 画笔组（paint）：画笔与橡皮擦独立，且与蒙版组隔离
    session.set_active_tool("paint")
    assert not session.is_eraser_tool()
    assert session.get_active_group() == "paint"
    assert session.get_active_brush_size() == 30  # 默认值
    assert session.set_active_brush_size(61)
    assert session.get_brush_size("paint") == 61
    assert session.get_brush_size("mask") == 15

    session.set_active_tool("paint_erase")
    assert session.is_eraser_tool()
    assert session.get_active_group() == "paint"
    assert session.get_active_brush_size() == 30  # 默认值
    assert session.set_active_brush_size(22)
    assert session.get_eraser_size("paint") == 22
    assert session.get_eraser_size("mask") == 60

    # 3. 印章组（stamp）：印章与橡皮擦独立，且与其他组隔离
    session.set_active_tool("clone")
    assert not session.is_eraser_tool()
    assert session.get_active_group() == "stamp"
    assert session.get_active_brush_size() == 30
    assert session.set_active_brush_size(93)
    assert session.get_brush_size("stamp") == 93

    session.set_active_tool("stamp_erase")
    assert session.is_eraser_tool()
    assert session.get_active_group() == "stamp"
    assert session.get_active_brush_size() == 30
    assert session.set_active_brush_size(55)
    assert session.get_eraser_size("stamp") == 55

    # 4. 再次遍历所有工具，验证 6 种尺寸全部完整保留互不覆盖
    for tool, expected in (
        ("brush", 15),
        ("pen", 15),
        ("eraser", 60),
        ("paint", 61),
        ("paint_erase", 22),
        ("clone", 93),
        ("stamp_erase", 55),
    ):
        session.set_active_tool(tool)
        assert session.get_active_brush_size() == expected


def test_editor_model_emits_brush_and_eraser_size_signals_independently():
    """测试 EditorModel 针对画笔与橡皮擦独立发射尺寸变更信号。"""
    model = EditorModel()
    brush_events = []
    eraser_events = []
    model.brush_size_changed.connect(brush_events.append)
    model.eraser_size_changed.connect(eraser_events.append)

    model.set_brush_size(18)
    assert brush_events == [18]
    assert eraser_events == []

    model.set_eraser_size(55)
    assert brush_events == [18]
    assert eraser_events == [55]

    model.set_active_tool("eraser")
    model.set_active_brush_size(70)
    assert brush_events == [18]
    assert eraser_events == [55, 70]

    model.set_active_tool("brush")
    model.set_active_brush_size(22)
    assert brush_events == [18, 22]
    assert eraser_events == [55, 70]


def test_editor_ui_interaction_brush_and_eraser_size_switching():
    """测试界面交互：画笔与橡皮擦切换、多工具页独立记忆、滑块与标题响应、画布 Shift+滚轮事件联动。"""
    from types import SimpleNamespace
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QApplication, QWidget
    from services import ServiceManager
    from ui.editor.graphics_view import GraphicsView
    from ui.editor.shortcut_manager import EditorShortcutManager
    from ui.widgets.property_panel import PropertyPanel

    ServiceManager.initialize(str(_bootstrap.ROOT))
    _app = QApplication.instance() or QApplication([])

    class _DummyView(QWidget):
        def __init__(self, m, gv, p):
            super().__init__()
            self.model = m
            self.graphics_view = gv
            self.property_panel = p
            self.controller = None
            self.file_list = SimpleNamespace(
                select_prev_image=lambda: None,
                select_next_image=lambda: None,
            )

    model = EditorModel()
    graphics_view = GraphicsView(model)
    panel = PropertyPanel(model, None)

    # 接线：与 EditorView 的实际信号槽连接完全一致
    panel.mask_tool_changed.connect(model.set_active_tool)
    panel.brush_size_changed.connect(model.set_brush_size)
    panel.eraser_size_changed.connect(model.set_eraser_size)
    model.brush_size_changed.connect(panel.on_model_brush_size_changed)
    model.eraser_size_changed.connect(panel.on_model_eraser_size_changed)
    model.active_tool_changed.connect(panel.sync_active_tool_from_model)

    dummy_view = _DummyView(model, graphics_view, panel)
    shortcut_mgr = EditorShortcutManager(dummy_view)

    # 1. 蒙版页：设置画笔尺寸为 18
    model.set_active_tool("brush")
    panel.brush_size_slider.setValue(18)
    assert model.get_brush_size("mask") == 18
    assert model.get_eraser_size("mask") == 30
    assert graphics_view._brush_size == 18
    assert panel.brush_size_title_label.text() == panel._t("Brush Size:")

    # 2. 蒙版页：切换至橡皮擦工具，设置橡皮擦尺寸为 72
    model.set_active_tool("eraser")
    assert panel.brush_size_title_label.text() == panel._t("Eraser Size:")
    assert panel.brush_size_slider.value() == 30
    assert graphics_view._brush_size == 30

    panel.brush_size_slider.setValue(72)
    assert model.get_eraser_size("mask") == 72
    assert model.get_brush_size("mask") == 18
    assert graphics_view._brush_size == 72

    # 3. 在橡皮擦状态下测试画布 Shift+滚轮事件
    wheel_up = QWheelEvent(
        QPointF(10, 10),
        QPointF(10, 10),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ShiftModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    shortcut_mgr.eventFilter(graphics_view.viewport(), wheel_up)
    assert model.get_eraser_size("mask") == 73
    assert model.get_brush_size("mask") == 18
    assert panel.brush_size_slider.value() == 73
    assert graphics_view._brush_size == 73

    # 4. 切换到 draw_textbox 模式，验证标题和滑块切回画笔且不修改橡皮擦
    model.set_active_tool("draw_textbox")
    assert panel.brush_size_title_label.text() == panel._t("Brush Size:")
    assert panel.brush_size_slider.value() == 18
    assert model.get_brush_size("mask") == 18
    assert model.get_eraser_size("mask") == 73

    # 5. 切换到画笔页（Tab 1）并激活画笔，调整画笔尺寸为 61
    panel.activate_image_edit_tab(1)
    panel.activate_image_edit_tool(1)  # paint brush
    assert model.get_active_tool() == "paint"
    panel.paint_size_slider.setValue(61)
    assert model.get_brush_size("paint") == 61
    assert model.get_brush_size("mask") == 18  # 蒙版画笔未被污染
    assert panel.brush_size_slider.value() == 18

    # 6. 切换到印章页（Tab 2）并激活印章，调整印章尺寸为 93
    panel.activate_image_edit_tab(2)
    panel.activate_image_edit_tool(1)  # clone stamp
    assert model.get_active_tool() == "clone"
    panel.stamp_size_slider.setValue(93)
    assert model.get_brush_size("stamp") == 93
    assert model.get_brush_size("paint") == 61  # 画笔页未被污染
    assert model.get_brush_size("mask") == 18  # 蒙版页未被污染

    # 7. 在印章工具下触发 Shift+滚轮，验证只影响印章组
    shortcut_mgr.eventFilter(graphics_view.viewport(), wheel_up)
    assert model.get_brush_size("stamp") == 94
    assert model.get_brush_size("paint") == 61
    assert model.get_brush_size("mask") == 18
    assert panel.stamp_size_slider.value() == 94

    # 8. 切回蒙版页橡皮擦，验证蒙版橡皮擦尺寸 73 完整保留
    panel.activate_image_edit_tab(0)
    panel.activate_image_edit_tool(2)  # eraser
    assert model.get_active_tool() == "eraser"
    assert panel.brush_size_title_label.text() == panel._t("Eraser Size:")
    assert panel.brush_size_slider.value() == 73
    assert graphics_view._brush_size == 73

    # 9. 非活动页滑块调整：在蒙版页调整画笔页滑块，不覆盖活动组尺寸，画布保持原尺寸
    panel.paint_size_slider.setValue(110)
    assert model.get_brush_size("paint") == 110
    assert model.get_eraser_size("mask") == 73  # 蒙版橡皮擦未被覆盖
    assert model.get_brush_size("mask") == 18   # 蒙版画笔未被覆盖
    assert graphics_view._brush_size == 73      # 画布光标仍保持当前工具尺寸

    # 10. 切页保护：落笔时保存尺寸，切页时不被新页尺寸污染
    panel.activate_image_edit_tool(1)  # switch to mask brush (size 18)
    assert graphics_view._brush_size == 18
    graphics_view._is_drawing = True
    graphics_view._current_stroke_size = 18
    mask = graphics_view._build_stroke_mask([(10, 10), (20, 20)], (100, 100))
    # 模拟在绘制中切换到印章页（尺寸 94）
    model.set_active_group("stamp")
    # 验证无论活动组如何变化，进行中的笔画仍按其初始尺寸 18 绘制
    assert getattr(graphics_view, "_current_stroke_size", None) == 18
    mask_after = graphics_view._build_stroke_mask([(10, 10), (20, 20)], (100, 100))
    assert np.array_equal(mask, mask_after)
    graphics_view._end_stroke(commit=False)
    assert getattr(graphics_view, "_current_stroke_size", None) is None


def test_clone_stamp_resets_sample_offset_after_stroke_and_respects_visibility():
    """仿制印章单笔拖动时同步移动，抬笔后红圈回原取样点；改尺寸实时刷新；隐藏层不显示拖拽预览。"""
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QUndoStack
    from PyQt6.QtWidgets import QApplication
    from PIL import Image
    from ui.editor.graphics_view import GraphicsView

    _app = QApplication.instance() or QApplication([])

    class _DummyController:
        def __init__(self):
            self.undo_stack = QUndoStack()

        def execute_command(self, cmd):
            self.undo_stack.push(cmd)

    model = EditorModel()
    controller = _DummyController()
    view = GraphicsView(model, controller=controller)
    view.resize(600, 600)

    # 顶部长条黑色（y=90..110, x=150..260），其余全白
    arr = np.full((600, 600, 3), 255, dtype=np.uint8)
    arr[90:110, 150:260] = 0
    model.apply_document_snapshot(
        DocumentSnapshot(source_path="clone_test.png", image=Image.fromarray(arr))
    )
    model.set_active_group("stamp")
    model.set_active_tool("clone")

    # 右键取样 (200, 100)
    view._set_clone_sample_point(view.mapFromScene(QPointF(200, 100)))
    sample_pt = view._clone_sample_image_point
    assert sample_pt is not None
    assert abs(sample_pt.x() - 200) <= 2 and abs(sample_pt.y() - 100) <= 2

    # 第一笔：在 (200, 260) 落笔并拖到 (240, 260)，期间红圈同步移动
    view._start_clone_stroke(view.mapFromScene(QPointF(200, 260)))
    assert view._clone_offset is not None
    view._update_clone_marker(QPointF(240, 260))
    view._clone_dab_segment(QPointF(240, 260))
    mid_center = view._clone_marker_item.rect().center()
    assert abs(mid_center.x() - 240) <= 3 and abs(mid_center.y() - 100) <= 3

    # 抬笔提交后，偏移锁清空、红圈立刻回到原取样点 (200, 100)
    view._end_stroke(commit=True)
    assert view._clone_offset is None
    reset_center = view._clone_marker_item.rect().center()
    assert abs(reset_center.x() - sample_pt.x()) <= 1.0
    assert abs(reset_center.y() - sample_pt.y()) <= 1.0

    # 第二笔：在 (360, 400) 落笔，应重新从原取样点 (200, 100) 复制黑色像素，而非跑偏的白色区域
    view._start_clone_stroke(view.mapFromScene(QPointF(360, 400)))
    view._end_stroke(commit=True)
    stamp = model.get_stamp_overlay_image()
    assert stamp is not None
    patch_y, patch_x = 400, 360
    assert stamp[patch_y, patch_x, 3] == 255
    assert int(stamp[patch_y, patch_x, 0]) == 0

    # 调整画笔尺寸时，红圈直径立即跟随刷新
    model.set_brush_size(60)
    assert abs(view._clone_marker_item.rect().width() - 60.0) <= 1.0

    # 隐藏印章层时开始涂抹，拖拽预览项保持不可见
    view.overlay_layers.set_stamp_overlay_visible(False)
    view._start_clone_stroke(view.mapFromScene(QPointF(100, 400)))
    assert view._preview_item is not None
    assert view._preview_item.isVisible() is False
    view._end_stroke(commit=False)


def test_property_panel_mask_and_stamp_hints():
    """蒙版页显示当前修复模型提示且随配置刷新；印章页常驻操作提示。"""
    from PyQt6.QtWidgets import QApplication
    from services import ServiceManager, get_config_service
    from ui.widgets.property_panel import PropertyPanel

    ServiceManager.initialize(str(_bootstrap.ROOT))
    _app = QApplication.instance() or QApplication([])
    config_service = get_config_service()
    original_config = config_service.get_config()
    try:
        model = EditorModel()
        panel = PropertyPanel(model, None)

        initial_model = str(original_config.inpainter.inpainter)
        assert initial_model in panel.mask_inpainter_hint_label.text()
        assert panel.stamp_hint_label.text() == panel._t("Clone Stamp Hint")

        updated = config_service.get_config()
        target_model = "blur" if initial_model != "blur" else "lama_mpe"
        updated.inpainter.inpainter = target_model
        config_service.set_config(updated)
        assert target_model in panel.mask_inpainter_hint_label.text()
    finally:
        config_service.set_config(original_config)


def test_run_translation_for_selection_aligns_regions_with_selected_texts():
    """选中局部框翻译时，传给翻译服务的 regions 必须与 texts 1 对 1 对齐并跳过空原文框。"""
    import asyncio
    from types import SimpleNamespace
    from PIL import Image
    from editor.editor_controller import EditorController

    model = EditorModel()
    regions = [
        {"text": "一框", "lines": [[[0, 0], [10, 0], [10, 10], [0, 10]]]},
        {"text": "   ", "lines": [[[20, 0], [30, 0], [30, 10], [20, 10]]]},
        {
            "text": "三框第一行\n三框第二行",
            "lines": [
                [[40, 0], [50, 0], [50, 10], [40, 10]],
                [[40, 12], [50, 12], [50, 22], [40, 22]],
            ],
        },
    ]
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="sel_trans.png",
            image=Image.new("RGB", (100, 100), (255, 255, 255)),
            regions=regions,
        )
    )

    captured = {}
    warnings = []

    class _DummyAsyncService:
        def submit_task(self, coro):
            asyncio.run(coro)

    class _DummyTranslationService:
        async def translate_text_batch(
            self, texts, translator=None, target_lang=None, image=None, regions=None
        ):
            captured["texts"] = list(texts)
            captured["regions"] = list(regions or [])
            return [SimpleNamespace(translated_text="译文") for _ in texts]

    controller = EditorController.__new__(EditorController)
    controller.model = model
    controller.logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None)
    controller.async_service = _DummyAsyncService()
    controller.translation_service = _DummyTranslationService()
    controller.get_property_panel = lambda: None
    controller.get_toast_manager = lambda: None
    controller._translation_finished = SimpleNamespace(
        emit=lambda status, msg: warnings.append((status, msg))
    )
    queued = []
    controller._queue_async_region_updates = lambda updates, **kw: queued.append((updates, kw))

    # 多选第 2 个（空白）和第 3 个（2 行文本）：只提交第 3 个，且 regions[0] 是第 3 个框而非第 1 个框
    model.set_selection([1, 2])
    controller.run_translation_for_selection()
    assert captured["texts"] == ["三框第一行\n三框第二行"]
    assert len(captured["regions"]) == 1
    assert captured["regions"][0]["text"] == "三框第一行\n三框第二行"
    assert len(captured["regions"][0]["lines"]) == 2
    assert queued == [
        (
            [(model.get_region_id(2), "译文")],
            {
                "field_name": "translation",
                "task_kind": "translation",
                "document_id": model.get_document_id(),
            },
        )
    ]

    # 全选皆为空白框时，直接发提示且不提交翻译任务
    captured.clear()
    model.set_selection([1])
    controller.run_translation_for_selection()
    assert captured == {}
    assert warnings == [("warning", "未生成可应用的翻译结果")]


def test_drawing_tools_include_clone_stamp_and_draw_textbox():
    """仿制印章、印章橡皮擦和画文本框悬停在选中框上时不抢占画布光标。"""
    from ui.editor.graphics_items import DRAWING_TOOLS

    for tool in ("clone", "stamp_erase", "draw_textbox"):
        assert tool in DRAWING_TOOLS


def test_noop_region_geometry_click_does_not_dirty_or_push_undo():
    """原地单击已选中框或提交无变化几何时，不压撤销栈、不标脏文档。"""
    from unittest.mock import patch
    from PIL import Image
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtWidgets import QApplication, QGraphicsScene
    from services.history_service import EditorStateManager
    from editor.editor_controller import EditorController
    from ui.editor.graphics_items import RegionTextItem

    _ = QApplication.instance() or QApplication([])
    region = {
        "text": "原文",
        "translation": "译文",
        "center": [100.0, 100.0],
        "lines": [[[80.0, 90.0], [120.0, 90.0], [120.0, 110.0], [80.0, 110.0]]],
        "polygons": [[[80.0, 90.0], [120.0, 90.0], [120.0, 110.0], [80.0, 110.0]]],
        "white_frame_rect_local": [-20.0, -10.0, 20.0, 10.0],
        "has_custom_white_frame": True,
    }
    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="noop_click.png",
            image=Image.new("RGB", (200, 200), (255, 255, 255)),
            regions=[region],
        )
    )
    history = EditorStateManager()
    with patch("editor.editor_controller.get_history_service", return_value=history):
        controller = EditorController(model)
    history.mark_clean()

    # 1. Controller 层判重：相同数据不压栈、不标脏
    controller.update_region_geometry(0, model.get_region_by_index(0))
    assert history.is_clean()
    assert history.undo_stack.count() == 0

    # 2. Item 层：只按下松手不触发 mouseMove 时不提交回调
    callbacks = []
    scene = QGraphicsScene()
    item = RegionTextItem(region, 0, geometry_callback=lambda idx, data: callbacks.append((idx, data)))
    scene.addItem(item)
    item.setSelected(True)

    class _FakeEvent:
        def button(self):
            return Qt.MouseButton.LeftButton

        def pos(self):
            return QPointF(0.0, 0.0)

        def scenePos(self):
            return QPointF(100.0, 100.0)

        def accept(self):
            pass

    item._save_drag_start_state(_FakeEvent(), QPointF(0.0, 0.0), "white_move", (0, 0))
    assert item._drag_moved is False
    item.mouseReleaseEvent(_FakeEvent())
    assert callbacks == []


def test_async_region_update_drops_stale_document_and_closes_toasts_on_clear():
    """切图后关闭残留 OCR/翻译提示，并丢弃属于旧文档的迟到异步写回。"""
    from types import SimpleNamespace
    from unittest.mock import patch
    from PIL import Image
    from services.history_service import EditorStateManager
    from editor.editor_controller import EditorController, _AsyncRegionUpdateRequest

    model = EditorModel()
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page1.png",
            image=Image.new("RGB", (100, 100), (255, 255, 255)),
            regions=[{"text": "page1_orig", "translation": "p1"}],
        )
    )
    page1_doc_id = model.get_document_id()
    page1_region_id = model.get_region_id(0)

    history = EditorStateManager()
    with patch("editor.editor_controller.get_history_service", return_value=history):
        controller = EditorController(model)

    closed = []

    class _FakeToast:
        def __init__(self, name):
            self.name = name

        def close(self):
            closed.append(self.name)

    controller._ocr_toast = _FakeToast("ocr")
    controller._translation_toast = _FakeToast("trans")
    controller.document_service.clear_editor_state()
    assert set(closed) == {"ocr", "trans"}
    assert controller._ocr_toast is None
    assert controller._translation_toast is None

    # 加载下一页：region_id 同样从 0 开始，但 document_id 已变化
    model.apply_document_snapshot(
        DocumentSnapshot(
            source_path="page2.png",
            image=Image.new("RGB", (100, 100), (255, 255, 255)),
            regions=[{"text": "page2_orig", "translation": "p2"}],
        )
    )
    assert model.get_region_id(0) == page1_region_id
    assert model.get_document_id() != page1_doc_id

    stale_request = _AsyncRegionUpdateRequest(
        field_name="translation",
        updates=[(page1_region_id, "stale_page1_translation")],
        task_kind="translation",
        document_id=page1_doc_id,
    )
    controller.on_regions_update_finished(stale_request)
    assert model.get_region_by_index(0)["translation"] == "p2"


def test_property_panel_refresh_combo_boxes_updates_reverse_mappings():
    """切换界面语言刷新下拉项后，反向映射字典必须同步更新。"""
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QApplication
    from ui.widgets.property_panel import PropertyPanel

    _ = QApplication.instance() or QApplication([])

    class _DummyCombo:
        def __init__(self, items, idx=0):
            self._items = list(items)
            self._idx = idx

        def currentIndex(self):
            return self._idx

        def currentText(self):
            return self._items[self._idx] if 0 <= self._idx < len(self._items) else ""

        def blockSignals(self, _b):
            pass

        def clear(self):
            self._items.clear()

        def addItems(self, items):
            self._items.extend(items)

        def count(self):
            return len(self._items)

        def setCurrentIndex(self, idx):
            self._idx = idx

    panel = PropertyPanel.__new__(PropertyPanel)
    panel.translator_combo = _DummyCombo(["OpenAI (高质量)", "Gemini"], idx=0)
    panel.target_language_combo = _DummyCombo(["简体中文", "English"], idx=0)
    panel.alignment_combo = _DummyCombo(["自动"], idx=0)
    panel.direction_combo = _DummyCombo(["横排", "竖排"], idx=0)
    panel.translator_display_to_key = {"OpenAI (高质量)": "openai_hq", "Gemini": "gemini"}
    panel.lang_name_to_code = {"简体中文": "CHS", "English": "ENG"}
    panel.app_logic = SimpleNamespace(
        get_display_mapping=lambda key: {
            "translator": {"openai_hq": "OpenAI (HQ)", "gemini": "Gemini"},
            "target_lang": {"CHS": "Simplified Chinese", "ENG": "English"},
            "alignment": {"auto": "Auto"},
            "direction": {"auto": "Auto", "h": "Horizontal", "v": "Vertical"},
        }[key]
    )

    PropertyPanel._refresh_combo_boxes(panel)
    assert panel.get_selected_translator() == "openai_hq"
    assert panel.get_selected_target_language() == "CHS"


