"""
区域文本图形项 — Qt Graphics Item 层。

核心设计：
- RegionTextItem 的 pos() = 源区域中心（world），rotation() = angle
- 局部坐标系：以源区域中心为原点，线段/白框均用局部坐标表示
- 白框用于定义文字渲染边界，是用户可手动调整的矩形
- 文字 pixmap 以 render_center（白框中心的世界坐标）为锚点定位

旋转 bug 修复说明：
  旧实现中 update_text_pixmap 用 mapFromScene(pos) 定位 pixmap 左上角。
  但 pos 是世界坐标轴对齐矩形的左上角，经 mapFromScene（含逆旋转）后，
  pixmap 中心在局部坐标中会偏离白框中心。
  修复：以 render_center → mapFromScene → 局部中心 → 减半尺寸，
  让 pixmap 始终以白框中心为定位基准。
"""

import copy
import logging
import math
import traceback
from typing import List

import numpy as np
from PyQt6 import sip
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)
from PyQt6.QtWidgets import (
    QGraphicsItem,
    QGraphicsItemGroup,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsSceneMouseEvent,
    QGraphicsSimpleTextItem,
    QStyle,
)
from qfluentwidgets import isDarkTheme, themeColor

from editor.desktop_ui_geometry import (
    calculate_center_scaled_rect,
    calculate_new_edge_on_drag,
    calculate_new_vertices_on_drag,
    rotate_point,
)
from editor.geometry_commit_pipeline import (
    build_rotate_region_data,
    build_white_frame_region_data,
)
from editor.region_geometry_state import RegionGeometryState

logger = logging.getLogger("manga_translator")

DRAWING_TOOLS = frozenset({"pen", "brush", "eraser", "paint", "paint_erase"})


def _clamp_alpha(alpha: int) -> int:
    return max(0, min(255, int(alpha)))


def _fluent_accent(alpha: int = 255) -> QColor:
    color = QColor(themeColor())
    if not color.isValid():
        color = QColor("#0F6CBD")
    color.setAlpha(_clamp_alpha(alpha))
    return color


def _fluent_surface(alpha: int = 242) -> QColor:
    color = QColor(43, 43, 43) if isDarkTheme() else QColor(255, 255, 255)
    color.setAlpha(_clamp_alpha(alpha))
    return color


def _fluent_neutral(alpha: int = 190) -> QColor:
    color = QColor(255, 255, 255) if isDarkTheme() else QColor(31, 31, 31)
    color.setAlpha(_clamp_alpha(alpha))
    return color


def _shadow_color(alpha: int = 130) -> QColor:
    return QColor(0, 0, 0, _clamp_alpha(alpha))


def _editor_pen(color: QColor, width: float, style=Qt.PenStyle.SolidLine) -> QPen:
    pen = QPen(color)
    pen.setWidthF(max(0.1, float(width)))
    pen.setStyle(style)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _warp_pixmap_to_quad(pixmap: QPixmap, quad) -> tuple[QPixmap, QPointF]:
    """把矩形 pixmap 透视变换到局部四边形，返回 (warped, 左上角局部坐标)。

    quad 的点顺序为 [左上, 右上, 右下, 左下]，与 pixmap 的四角对应。
    """
    if pixmap is None or pixmap.isNull() or quad is None:
        return pixmap, QPointF(0, 0)

    # 退化四边形（面积过小）不做透视，避免生成无效变换
    area = 0.0
    for i in range(4):
        x1, y1 = quad[i]
        x2, y2 = quad[(i + 1) % 4]
        area += float(x1) * float(y2) - float(x2) * float(y1)
    if abs(area) < 8.0:
        return pixmap, QPointF(0, 0)

    src = QPolygonF(
        [
            QPointF(0, 0),
            QPointF(pixmap.width(), 0),
            QPointF(pixmap.width(), pixmap.height()),
            QPointF(0, pixmap.height()),
        ]
    )
    dst = QPolygonF([QPointF(float(x), float(y)) for x, y in quad[:4]])
    bbox = dst.boundingRect()
    if bbox.width() < 1 or bbox.height() < 1:
        return pixmap, QPointF(0, 0)

    shifted = QPolygonF(
        [
            QPointF(p.x() - bbox.left(), p.y() - bbox.top())
            for p in dst
        ]
    )
    transform = QTransform()
    if not QTransform.quadToQuad(src, shifted, transform):
        return pixmap, QPointF(0, 0)

    out = QImage(
        max(1, int(math.ceil(bbox.width()))),
        max(1, int(math.ceil(bbox.height()))),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    out.fill(0)
    painter = QPainter(out)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setTransform(transform)
        painter.drawPixmap(0, 0, pixmap)
    finally:
        painter.end()
    return QPixmap.fromImage(out), QPointF(bbox.left(), bbox.top())


def _is_valid_quad(quad, min_area: float = 8.0) -> bool:
    """Return True for a convex, non-degenerate quad in corner order.

    Rejecting self-intersecting / concave candidates keeps the previous valid
    geometry during a corner drag; ``QTransform.quadToQuad`` and the export
    homography both need a proper convex quad.
    """
    if quad is None or len(quad) != 4:
        return False
    try:
        pts = [(float(p[0]), float(p[1])) for p in quad]
    except (TypeError, ValueError, IndexError):
        return False

    signs = []
    area2 = 0.0
    for i in range(4):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % 4]
        x2, y2 = pts[(i + 2) % 4]
        cross = (x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)
        if abs(cross) < 1e-6:
            return False
        signs.append(cross > 0)
        area2 += x0 * y1 - x1 * y0
    if not (all(signs) or not any(signs)):
        return False
    return abs(area2) / 2.0 >= float(min_area)


def _clamp_box_delta(
    box: tuple,
    page_left: float,
    page_top: float,
    page_right: float,
    page_bottom: float,
) -> tuple:
    """返回把 ``box``（min_x, min_y, max_x, max_y）收进页面矩形所需的平移量。

    只有 box 放得进页面时才平移（返回 (dx, dy)，可为 0）；比页面还大时
    返回 (0.0, 0.0)，交给最终裁切处理，避免把文字推到看不见的位置。
    """
    min_x, min_y, max_x, max_y = (float(v) for v in box)
    page_w = float(page_right) - float(page_left)
    page_h = float(page_bottom) - float(page_top)
    if page_w <= 0.0 or page_h <= 0.0:
        return 0.0, 0.0
    if (max_x - min_x) > page_w or (max_y - min_y) > page_h:
        return 0.0, 0.0

    dx = 0.0
    if min_x < page_left:
        dx = page_left - min_x
    elif max_x > page_right:
        dx = page_right - max_x

    dy = 0.0
    if min_y < page_top:
        dy = page_top - min_y
    elif max_y > page_bottom:
        dy = page_bottom - max_y
    return dx, dy


# ======================================================================
# 辅助类
# ======================================================================


class TransparentPixmapItem(QGraphicsPixmapItem):
    """对鼠标事件完全透明的 Pixmap item，不阻挡父 item 的选择。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)

    def shape(self) -> QPainterPath:
        return QPainterPath()


# ======================================================================
# 主图形项
# ======================================================================


class RegionTextItem(QGraphicsItemGroup):
    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------

    def __init__(self, region_data, region_index, geometry_callback, parent=None):
        super().__init__(parent)
        self.region_data = copy.deepcopy(region_data)
        self.region_index = region_index
        self.geometry_callback = geometry_callback

        self._image_item = None  # 图像项引用，用于坐标转换
        self._in_callback = False  # 防止回调重入

        # 单一几何状态源：geo
        self.geo = RegionGeometryState.from_region_data(self.region_data)

        # Qt 坐标：pos = 源区域中心，rotation = angle
        self.rotation_angle = float(self.geo.angle)
        self.visual_center = QPointF(
            float(self.geo.center[0]),
            float(self.geo.center[1]),
        )
        self.setPos(self.visual_center)
        self.setRotation(self.rotation_angle)
        self.setTransformOriginPoint(QPointF(0, 0))

        # 构建局部坐标多边形
        self.polygons: List[QPolygonF] = []
        self._rebuild_qt_polygons()

        # 文字 pixmap 子项
        self.text_item = TransparentPixmapItem(self)
        self.text_item.setZValue(-1)
        # 未透视的原始文字图，用于拖角点时实时刷新预览
        self._text_source_pixmap = None

        # 交互状态
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setAcceptHoverEvents(True)
        self._interaction_mode = "none"
        self._is_dragging = False

        # 拖拽状态变量
        self._drag_handle_indices = None
        self._drag_start_pos = QPointF()
        self._drag_start_polygons: List[QPolygonF] = []
        self._batch_drag_peers: list = []  # 批量移动时其他选中项的快照
        self._drag_start_rotation = 0.0
        self._drag_raw_rotation = 0.0
        self._drag_start_visual_center = QPointF()
        self._drag_start_white_frame_local = None
        self._drag_start_white_frame_quad_local = None
        self._drag_start_scene_pos = QPointF()
        self._drag_start_pivot_scene = QPointF()
        self._drag_start_text_item_pos = QPointF()
        self._drag_start_white_handle_world = None
        self._drag_last_angle_rad = 0.0

        # 显示
        self._polygons_visible = True
        self._show_white_box = True
        self._shape_path = None

        # 旋转角度标签（场景级别，懒加载）
        self._angle_label = None
        # 对齐辅助线（场景级别）
        self._guide_lines = []
        self._spacing_labels: list = []
        # 由编辑器通用菜单中的持久化开关统一控制。
        self._snap_enabled = False
        # 吸附阈值（像素）
        self._snap_threshold = 1.0
        self._spacing_snap_threshold = 5.0

        self._setup_pens()

    # ------------------------------------------------------------------
    # 内部构建
    # ------------------------------------------------------------------

    def _rebuild_qt_polygons(self):
        """从 geo.polygons_local 重建 Qt QPolygonF 列表。"""
        self.polygons = []
        for local_poly_data in self.geo.polygons_local:
            poly = QPolygonF()
            for x, y in local_poly_data:
                poly.append(QPointF(x, y))
            self.polygons.append(poly)

    def _setup_pens(self):
        self.white_pen = QPen(QColor("white"), 3)
        self.white_pen.setStyle(Qt.PenStyle.DashLine)
        self.white_brush = QBrush(Qt.BrushStyle.NoBrush)

    # ------------------------------------------------------------------
    # 坐标转换（图像↔场景）
    # ------------------------------------------------------------------

    def set_image_item(self, item):
        self._image_item = item

    def set_snap_enabled(self, enabled: bool):
        """启用或关闭移动/旋转吸附；关闭时立即清理吸附辅助线。"""
        self._snap_enabled = bool(enabled)
        if not self._snap_enabled:
            self._clear_guide_lines()

    # ------------------------------------------------------------------
    # 数据更新
    # ------------------------------------------------------------------

    def _apply_region_state(self, region_data: dict):
        """将完整 region_data 同步到 item 本地状态。"""
        self.region_data = copy.deepcopy(region_data)
        self.geo = RegionGeometryState.from_region_data(self.region_data)

        self.rotation_angle = float(self.geo.angle)
        self.visual_center = QPointF(
            float(self.geo.center[0]),
            float(self.geo.center[1]),
        )

        self.prepareGeometryChange()
        self._shape_path = None

        self.setPos(self.visual_center)
        self.setRotation(self.rotation_angle)
        self.setTransformOriginPoint(QPointF(0, 0))
        self._rebuild_qt_polygons()

    def update_from_data(self, region_data: dict):
        """从新的 region_data 更新整个 item 状态。"""
        try:
            if self._is_dragging or self._in_callback:
                return
            if not self.scene() or not hasattr(self, "region_data"):
                return

            old_rect = self.sceneBoundingRect() if self.scene() else None
            was_selected = self.isSelected()

            # 模型数据是唯一事实来源，避免旧 item 残留状态污染
            self._apply_region_state(region_data)

            if was_selected != self.isSelected():
                self.setSelected(was_selected)

            self.update()
            self._invalidate_scene_rect(old_rect)

        except (RuntimeError, AttributeError) as e:
            logger.debug(f"[RegionTextItem] update_from_data: {e}")
        except Exception as e:
            logger.error(
                f"[RegionTextItem] update_from_data: {e}\n{traceback.format_exc()}"
            )

    # ------------------------------------------------------------------
    # 核心修复: 文字 pixmap 定位
    # ------------------------------------------------------------------

    def update_text_pixmap(
        self, pixmap, pos, rotation=0.0, pivot_point=None, render_center=None
    ):
        """更新文字 pixmap 位置，并返回最终可见文字图的世界四角坐标。

        当区域启用透视白框时，把矩形文字图透视变换到局部四边形；
        否则沿用白框中心锚点居中放置（父 item 已带旋转）。
        返回 ``(1, 4, 2)`` float32 四角（左上、右上、右下、左下），
        空图或无法定位时返回 None；调用方可据此同步白框/持久化几何。
        """
        if pixmap is None or pixmap.isNull():
            self.text_item.setPixmap(QPixmap())
            self._text_source_pixmap = None
            return None

        # 缓存未变换的文字图：拖动透视角点时从这里重新透视，避免等到
        # 下一次渲染结果才更新预览。
        self._text_source_pixmap = pixmap

        quad = self.geo.white_frame_quad_local
        if quad is not None:
            warped, top_left = _warp_pixmap_to_quad(pixmap, quad)
            self.text_item.setPixmap(warped)
            self.text_item.setPos(top_left)
            self.text_item.setRotation(0)
            return self._text_item_scene_corners()

        if render_center is not None:
            # 以白框中心为锚点定位
            local_center = self.mapFromScene(
                QPointF(float(render_center[0]), float(render_center[1]))
            )
            local_pos = QPointF(
                local_center.x() - pixmap.width() / 2.0,
                local_center.y() - pixmap.height() / 2.0,
            )
        else:
            # 回退：直接映射世界坐标左上角
            local_pos = self.mapFromScene(QPointF(float(pos.x()), float(pos.y())))
            local_center = QPointF(
                local_pos.x() + pixmap.width() / 2.0,
                local_pos.y() + pixmap.height() / 2.0,
            )

        # 与后端合成阶段保持一致：文字图比页面还大时先整体等比缩小到放得进，
        # 再交给 _clamp_pixmap_pos_to_page 回移，避免预览里超长气泡溢出页面。
        pixmap, local_pos = self._fit_pixmap_to_page(pixmap, local_pos, local_center)
        self._text_source_pixmap = pixmap
        self.text_item.setPixmap(pixmap)
        self.text_item.setPos(self._clamp_pixmap_pos_to_page(local_pos, pixmap))
        self.text_item.setTransformOriginPoint(self.text_item.boundingRect().center())
        self.text_item.setRotation(0)  # 父 item 已旋转
        return self._text_item_scene_corners()

    def _text_item_scene_corners(self):
        """返回当前 text_item pixmap 的世界四角坐标（TL, TR, BR, BL）。"""
        if self.text_item is None:
            return None
        pixmap = self.text_item.pixmap()
        if pixmap is None or pixmap.isNull():
            return None
        w = float(pixmap.width())
        h = float(pixmap.height())
        corners = [
            QPointF(0.0, 0.0),
            QPointF(w, 0.0),
            QPointF(w, h),
            QPointF(0.0, h),
        ]
        scene_points = [self.text_item.mapToScene(corner) for corner in corners]
        return np.array(
            [[[float(p.x()), float(p.y())] for p in scene_points]],
            dtype=np.float32,
        )

    def _get_page_rect(self):
        """返回编辑器当前图片页面的场景矩形；取不到时返回 None。"""
        scene = self.scene()
        if scene is None:
            return None
        for view in scene.views():
            image_item = getattr(view, "_image_item", None)
            if image_item is not None and image_item.scene() is scene:
                page_rect = image_item.sceneBoundingRect()
                if not page_rect.isEmpty():
                    return page_rect
        return None

    def _pixmap_scene_bbox(self, local_pos: QPointF, pixmap) -> tuple:
        width = float(pixmap.width())
        height = float(pixmap.height())
        corners = [
            QPointF(0.0, 0.0),
            QPointF(width, 0.0),
            QPointF(width, height),
            QPointF(0.0, height),
        ]
        scene_points = [self.mapToScene(local_pos + corner) for corner in corners]
        xs = [point.x() for point in scene_points]
        ys = [point.y() for point in scene_points]
        return min(xs), min(ys), max(xs), max(ys)

    def _fit_pixmap_to_page(self, pixmap, local_pos: QPointF, local_center: QPointF):
        """文字图旋转后的场景包围盒超出页面时，围绕中心等比缩小到刚好放进页面。"""
        page_rect = self._get_page_rect()
        if page_rect is None or pixmap is None or pixmap.isNull():
            return pixmap, local_pos

        page_w = float(page_rect.width())
        page_h = float(page_rect.height())
        if page_w <= 0.0 or page_h <= 0.0:
            return pixmap, local_pos

        bbox = self._pixmap_scene_bbox(local_pos, pixmap)
        box_w = bbox[2] - bbox[0]
        box_h = bbox[3] - bbox[1]
        if box_w <= page_w and box_h <= page_h:
            return pixmap, local_pos

        scale = min(page_w / box_w, page_h / box_h)
        # 连续缩放两次，抵消取整/旋转带来的 1px 误差
        for _ in range(2):
            new_w = max(1, int(math.floor(float(pixmap.width()) * scale)))
            new_h = max(1, int(math.floor(float(pixmap.height()) * scale)))
            pixmap = pixmap.scaled(
                new_w,
                new_h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            local_pos = QPointF(
                local_center.x() - pixmap.width() / 2.0,
                local_center.y() - pixmap.height() / 2.0,
            )
            bbox = self._pixmap_scene_bbox(local_pos, pixmap)
            box_w = bbox[2] - bbox[0]
            box_h = bbox[3] - bbox[1]
            if box_w <= page_w and box_h <= page_h:
                break
            scale = min(page_w / box_w, page_h / box_h) * 0.999
        return pixmap, local_pos

    def _clamp_pixmap_pos_to_page(self, local_pos: QPointF, pixmap) -> QPointF:
        """把文字图整体平移进页面矩形内，避免预览里文字跑到图片外面。

        与后端合成阶段保持一致：文字图放得下就只挪位置（字号不变）。
        """
        scene = self.scene()
        if scene is None or pixmap is None or pixmap.isNull():
            return local_pos

        page_rect = self._get_page_rect()
        if page_rect is None:
            return local_pos

        min_x, min_y, max_x, max_y = self._pixmap_scene_bbox(local_pos, pixmap)
        dx, dy = _clamp_box_delta(
            (min_x, min_y, max_x, max_y),
            page_rect.left(),
            page_rect.top(),
            page_rect.right(),
            page_rect.bottom(),
        )
        if dx == 0.0 and dy == 0.0:
            return local_pos

        scene_top_left = self.mapToScene(local_pos)
        return self.mapFromScene(
            QPointF(scene_top_left.x() + dx, scene_top_left.y() + dy)
        )

    def set_dst_points(self, dst_points):
        """设置渲染 dst_points，自动模式下同步到白框。"""
        self.geo.set_render_box(dst_points)
        self.prepareGeometryChange()
        self._shape_path = None
        self.update()

    # ------------------------------------------------------------------
    # 透视白框
    # ------------------------------------------------------------------

    def is_perspective(self) -> bool:
        return self.geo.white_frame_quad_local is not None

    def enable_perspective(self):
        """把当前矩形白框转换为透视四边形（若尚未转换）。"""
        if self.is_perspective():
            return
        wf = self.geo.white_frame_local
        if wf is None:
            return
        old_rect = list(wf)
        left, top, right, bottom = wf
        self.geo.set_custom_white_frame_quad(
            [[left, top], [right, top], [right, bottom], [left, bottom]]
        )
        self.prepareGeometryChange()
        self._shape_path = None
        self.update()
        self._commit_white_frame_programmatic(old_rect, None)

    def disable_perspective(self):
        """退出透视模式，保留四边形的包围盒作为矩形白框。"""
        if not self.is_perspective():
            return
        old_quad = [list(p) for p in self.geo.white_frame_quad_local]
        old_rect = list(self.geo.white_frame_local) if self.geo.white_frame_local else None
        self.geo.clear_custom_white_frame_quad()
        self.prepareGeometryChange()
        self._shape_path = None
        self.update()
        self._commit_white_frame_programmatic(old_rect, old_quad)

    def _commit_white_frame_programmatic(self, old_rect, old_quad):
        patch = self.geo.to_region_data_patch()
        # 同步清掉/写入渲染框的透视状态，避免旧 render_box_quad 残留导致
        # 退出透视后仍被当成四边形。
        patch.update(self.geo.to_render_box_patch())
        new_data = build_white_frame_region_data(
            self.region_index,
            self.region_data,
            patch,
            self.geo.white_frame_local,
            old_white_frame_local=old_rect,
            edit_mode=None,
            white_frame_quad_local=self.geo.white_frame_quad_local,
            old_white_frame_quad_local=old_quad,
        )
        self.region_data = copy.deepcopy(new_data)
        cb = self.geometry_callback
        if cb is None or self._in_callback:
            return
        self._in_callback = True
        try:
            cb(self.region_index, new_data)
        finally:
            self._in_callback = False

    # ------------------------------------------------------------------
    # ID / 序列化
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 可见性
    # ------------------------------------------------------------------

    def set_text_visible(self, visible: bool):
        self.text_item.setVisible(visible)

    def set_box_visible(self, visible: bool):
        if self._polygons_visible != visible:
            self._polygons_visible = visible
            self.update()

    def set_white_box_visible(self, visible: bool):
        self._show_white_box = visible
        self.update()

    # ------------------------------------------------------------------
    # Qt 必需重写: shape / boundingRect / paint
    # ------------------------------------------------------------------

    def shape(self) -> QPainterPath:
        try:
            if self._shape_path is not None:
                return self._shape_path

            path = QPainterPath()
            if self._show_white_box and self.geo.white_frame_local is not None:
                quad = self.geo.white_frame_quad_local
                if quad is not None:
                    path.addPolygon(
                        QPolygonF(
                            [QPointF(float(x), float(y)) for x, y in quad]
                        )
                    )
                else:
                    left, top, right, bottom = self.geo.white_frame_local
                    path.addRect(QRectF(left, top, right - left, bottom - top))

                if self.isSelected():
                    metrics = self._white_handle_metrics()
                    r = metrics["hit_radius"]
                    for p in self._white_corner_points() + self._white_edge_points():
                        path.addEllipse(p, r, r)
                    ri = self._rotate_handle_info()
                    rr = ri["hit_radius"]
                    path.addEllipse(ri["rot_pos"], rr, rr)
                    path.moveTo(ri["center"])
                    path.lineTo(ri["rot_pos"])
            else:
                path = self._core_polygon_path()

            self._shape_path = path
            return path
        except Exception as e:
            logger.error(f"[RegionTextItem] shape: {e}\n{traceback.format_exc()}")
            return QPainterPath()

    def boundingRect(self) -> QRectF:
        try:
            # 余量随 1/lod 增长：选中态描边/手柄阴影的笔宽按 1/lod 缩放，
            # 极小缩放下固定余量会小于笔宽外扩，拖动时留下残影
            margin = 10.0 + 6.0 / self._lod()
            return (
                self.shape().boundingRect().adjusted(-margin, -margin, margin, margin)
            )
        except Exception:
            return QRectF(0, 0, 100, 100)

    def paint(self, painter, option, widget=None):
        try:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            is_sel = bool(option.state & QStyle.StateFlag.State_Selected)

            if (
                self._show_white_box
                and self._polygons_visible
                and self.geo.white_frame_local is not None
            ):
                self._draw_white_box(painter, is_sel)

            if (
                is_sel
                and self._show_white_box
                and self.geo.white_frame_local is not None
                and self._polygons_visible
            ):
                ri = self._rotate_handle_info()
                hs = ri["handle_size"]
                pw = ri["pen_width"]
                half = hs / 2.0
                rot_rect = QRectF(
                    ri["rot_pos"].x() - half,
                    ri["rot_pos"].y() - half,
                    hs,
                    hs,
                )

                painter.setPen(_editor_pen(_shadow_color(125), pw * 3.0))
                painter.drawLine(ri["center"], ri["rot_pos"])
                painter.setPen(_editor_pen(_fluent_accent(205), pw * 1.45))
                painter.drawLine(ri["center"], ri["rot_pos"])
                painter.setBrush(QBrush(_fluent_surface(245)))
                painter.setPen(_editor_pen(_shadow_color(110), pw * 2.8))
                painter.drawEllipse(rot_rect)
                painter.setPen(_editor_pen(_fluent_accent(235), pw * 1.2))
                painter.drawEllipse(
                    rot_rect.adjusted(pw * 0.45, pw * 0.45, -pw * 0.45, -pw * 0.45)
                )
                dot = hs * 0.32
                dot_rect = QRectF(
                    ri["rot_pos"].x() - dot / 2.0,
                    ri["rot_pos"].y() - dot / 2.0,
                    dot,
                    dot,
                )
                painter.setBrush(QBrush(_fluent_accent(225)))
                painter.setPen(QPen(Qt.PenStyle.NoPen))
                painter.drawEllipse(dot_rect)
                self._draw_white_handles(painter)

            painter.restore()
        except Exception as e:
            logger.error(f"[RegionTextItem] paint: {e}\n{traceback.format_exc()}")
            try:
                painter.restore()
            except Exception:
                pass

    def itemChange(self, change, value):
        try:
            if change == QGraphicsItem.GraphicsItemChange.ItemSelectedChange:
                self.prepareGeometryChange()
                self._shape_path = None
            elif change == QGraphicsItem.GraphicsItemChange.ItemSceneChange:
                if value is None:
                    self._remove_angle_label()
                    self._clear_guide_lines()
        except Exception as e:
            logger.error(f"[RegionTextItem] itemChange: {e}")
        return super().itemChange(change, value)

    # ------------------------------------------------------------------
    # 白框绘制辅助
    # ------------------------------------------------------------------

    def _white_corner_points(self) -> list:
        quad = self.geo.white_frame_quad_local
        if quad is not None:
            return [QPointF(float(x), float(y)) for x, y in quad]
        wf = self.geo.white_frame_local
        if wf is None:
            return []
        left, top, right, bottom = wf
        return [
            QPointF(left, top),
            QPointF(right, top),
            QPointF(right, bottom),
            QPointF(left, bottom),
        ]

    def _white_edge_points(self) -> list:
        # 透视四边形只提供 4 个角手柄，不提供边中点手柄
        if self.geo.white_frame_quad_local is not None:
            return []
        wf = self.geo.white_frame_local
        if wf is None:
            return []
        left, top, right, bottom = wf
        return [
            QPointF((left + right) / 2, top),
            QPointF(right, (top + bottom) / 2),
            QPointF((left + right) / 2, bottom),
            QPointF(left, (top + bottom) / 2),
        ]

    def _draw_white_box(self, painter, is_selected: bool):
        quad = self.geo.white_frame_quad_local
        if quad is not None:
            poly = QPolygonF(
                [QPointF(float(x), float(y)) for x, y in quad]
            )
        else:
            wf = self.geo.white_frame_local
            if wf is None:
                return
            left, top, right, bottom = wf
            poly = QPolygonF(
                [
                    QPointF(left, top),
                    QPointF(right, top),
                    QPointF(right, bottom),
                    QPointF(left, bottom),
                ]
            )

        if is_selected:
            lod = self._lod()
            painter.setBrush(QBrush(_fluent_accent(18)))
            painter.setPen(_editor_pen(_shadow_color(135), 5.0 / lod))
            painter.drawPolygon(poly)
            painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
            painter.setPen(_editor_pen(_fluent_accent(235), 2.35 / lod))
            painter.drawPolygon(poly)
        else:
            lod = self._lod()
            painter.setPen(
                _editor_pen(_shadow_color(105), 3.0 / lod, Qt.PenStyle.DashLine)
            )
            painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
            painter.drawPolygon(poly)
            painter.setPen(
                _editor_pen(_fluent_neutral(180), 1.25 / lod, Qt.PenStyle.DashLine)
            )
            painter.setBrush(QBrush(Qt.BrushStyle.NoBrush))
            painter.drawPolygon(poly)

    def _draw_white_handles(self, painter):
        mtx = self._white_handle_metrics()
        hs = mtx["visual_size"]
        pw = mtx["pen_width"]
        half = hs / 2.0
        radius = min(3.5 / mtx["lod"], half)
        accent = _fluent_accent(238)
        surface = _fluent_surface(246)
        handle_shadow = _shadow_color(120)

        for p in self._white_corner_points():
            rect = QRectF(p.x() - half, p.y() - half, hs, hs)
            painter.setBrush(QBrush(surface))
            painter.setPen(_editor_pen(handle_shadow, pw * 2.3))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setPen(_editor_pen(accent, pw * 1.15))
            painter.drawRoundedRect(
                rect.adjusted(pw * 0.45, pw * 0.45, -pw * 0.45, -pw * 0.45),
                radius,
                radius,
            )

        for p in self._white_edge_points():
            rect = QRectF(p.x() - half, p.y() - half, hs, hs)
            painter.setBrush(QBrush(surface))
            painter.setPen(_editor_pen(handle_shadow, pw * 2.3))
            painter.drawEllipse(rect)
            painter.setBrush(QBrush(_fluent_accent(36)))
            painter.setPen(_editor_pen(accent, pw * 1.15))
            painter.drawEllipse(
                rect.adjusted(pw * 0.45, pw * 0.45, -pw * 0.45, -pw * 0.45)
            )

    # ------------------------------------------------------------------
    # 几何 / 手柄参数
    # ------------------------------------------------------------------

    def _lod(self) -> float:
        if self.scene() and self.scene().views():
            return max(abs(self.scene().views()[0].transform().m11()), 0.01)
        return 1.0

    def _rotate_handle_info(self) -> dict:
        lod = self._lod()
        hs = 14.0 / lod
        if self.geo.white_frame_local is not None:
            left, top, right, bottom = self.geo.white_frame_local
            cx = (left + right) / 2
            cy = (top + bottom) / 2
            center = QPointF(cx, cy)
            rot_pos = QPointF(cx, top - 40.0 / lod)
        else:
            center = QPointF(0, 0)
            rot_pos = QPointF(0, -40.0 / lod)
        return {
            "lod": lod,
            "handle_size": hs,
            "hit_radius": (hs / 2.0) + (6.0 / lod),
            "pen_width": 1.15 / lod,
            "center": center,
            "rot_pos": rot_pos,
        }

    def _white_handle_metrics(self) -> dict:
        lod = self._lod()
        vs = 13.0 / lod
        return {
            "lod": lod,
            "visual_size": vs,
            "hit_radius": (vs / 2.0) + (6.0 / lod),
            "pen_width": 1.15 / lod,
        }

    def _rotation_pivot_local(self) -> QPointF:
        """旋转支点：白框中心（回退到局部原点）。"""
        if self.geo.white_frame_local is not None:
            left, top, right, bottom = self.geo.white_frame_local
            return QPointF((left + right) / 2, (top + bottom) / 2)
        return QPointF(0, 0)

    def _core_polygon_path(self) -> QPainterPath:
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        seen = set()
        for poly in self.polygons:
            if not poly.isEmpty():
                key = tuple((p.x(), p.y()) for p in poly)
                if key not in seen:
                    path.addPolygon(poly)
                    path.closeSubpath()
                    seen.add(key)
        return path

    def _primary_view(self):
        scene = self.scene()
        if scene is None:
            return None
        views = scene.views()
        return views[0] if views else None

    def _active_view_tool(self):
        view = self._primary_view()
        if view is None:
            return None
        return getattr(view, "_active_tool", None)

    def _is_center_scale_enabled(self) -> bool:
        view = self._primary_view()
        return (
            bool(getattr(view, "_center_scale_enabled", False))
            if view is not None
            else False
        )

    def _rotated_world_point(
        self, point: tuple[float, float], cx: float, cy: float, angle: float
    ):
        x, y = point
        return rotate_point(x, y, angle, cx, cy) if angle != 0 else (x, y)

    def _white_edge_world_points(
        self, left: float, top: float, right: float, bottom: float, cx: float, cy: float
    ) -> list[tuple[float, float]]:
        return [
            ((left + right) / 2.0 + cx, top + cy),
            (right + cx, (top + bottom) / 2.0 + cy),
            ((left + right) / 2.0 + cx, bottom + cy),
            (left + cx, (top + bottom) / 2.0 + cy),
        ]

    def _clear_drag_context(self):
        self._drag_handle_indices = None
        self._drag_start_white_frame_local = None
        self._drag_start_white_frame_quad_local = None
        self._drag_start_white_handle_world = None
        self._drag_start_text_item_pos = QPointF()
        self._drag_start_pivot_scene = QPointF()
        self._drag_raw_rotation = 0.0
        self._drag_last_angle_rad = 0.0
        self._batch_drag_peers = []

    def _reset_interaction_state(self):
        self._interaction_mode = "none"
        self._is_dragging = False
        self._clear_drag_context()
        self._hide_angle_label()
        self._clear_guide_lines()

    def _capture_white_frame_drag_context(self, *, capture_text_pos: bool = False):
        self._drag_start_white_frame_local = (
            list(self.geo.white_frame_local) if self.geo.white_frame_local else None
        )
        self._drag_start_white_frame_quad_local = (
            [list(p) for p in self.geo.white_frame_quad_local]
            if self.geo.white_frame_quad_local is not None
            else None
        )
        self._drag_start_white_handle_world = None
        if capture_text_pos:
            self._drag_start_text_item_pos = QPointF(self.text_item.pos())

    def _capture_batch_drag_peers(self):
        """批量移动：记录场景中其他选中 item 的初始状态，拖动时同步移动。"""
        self._batch_drag_peers = []
        sc = self.scene()
        if sc is None:
            return
        for item in sc.items():
            if not isinstance(item, RegionTextItem):
                continue
            if item is self or not item.isSelected():
                continue
            wf = item.geo.white_frame_local
            if wf is None:
                continue
            quad = item.geo.white_frame_quad_local
            self._batch_drag_peers.append(
                {
                    "item": item,
                    "start_wf_local": list(wf),
                    "start_wf_quad_local": (
                        [list(p) for p in quad] if quad is not None else None
                    ),
                    "start_text_pos": QPointF(item.text_item.pos()),
                    "start_center": list(item.geo.center),
                    "old_rect": item.sceneBoundingRect(),
                }
            )

    def _move_batch_peers(self, scene_dx: float, scene_dy: float):
        """对批量 peers 应用相同的场景位移。"""
        for peer in self._batch_drag_peers:
            item = peer["item"]
            if sip.isdeleted(item) or item.scene() is None:
                continue
            angle_rad = np.radians(item.rotation())
            cos_a, sin_a = np.cos(angle_rad), np.sin(angle_rad)
            ldx = scene_dx * cos_a + scene_dy * sin_a
            ldy = -scene_dx * sin_a + scene_dy * cos_a
            quad = peer.get("start_wf_quad_local")
            item.prepareGeometryChange()
            item._shape_path = None
            if quad is not None:
                item.geo.set_custom_white_frame_quad(
                    [[x + ldx, y + ldy] for x, y in quad]
                )
            else:
                wf = peer["start_wf_local"]
                moved = [
                    wf[0] + ldx,
                    wf[1] + ldy,
                    wf[2] + ldx,
                    wf[3] + ldy,
                ]
                item.geo.set_custom_white_frame_local(moved)
            item.text_item.setPos(peer["start_text_pos"] + QPointF(ldx, ldy))
            item.update()
            item._invalidate_scene_rect(peer["old_rect"])

    def _commit_batch_peers(self, event):
        """提交批量 peers 的位置变更到模型。

        每个 peer 的提交回调都可能触发 item 重建，逐项做存活检查。"""
        for peer in self._batch_drag_peers:
            item = peer["item"]
            if sip.isdeleted(item) or item.scene() is None:
                continue
            patch = item.geo.to_region_data_patch()
            new_data = build_white_frame_region_data(
                item.region_index,
                item.region_data,
                patch,
                item.geo.white_frame_local,
                old_white_frame_local=peer["start_wf_local"],
                edit_mode="white_move",
                white_frame_quad_local=item.geo.white_frame_quad_local,
                old_white_frame_quad_local=peer.get("start_wf_quad_local"),
            )
            item._emit_region_update(event, new_data)

    # ------------------------------------------------------------------
    # 旋转角度显示
    # ------------------------------------------------------------------

    def _ensure_angle_label(self):
        """确保角度标签存在（在场景中创建）。"""
        if self._angle_label is not None:
            return
        scene = self.scene()
        if scene is None:
            return
        self._angle_label = QGraphicsSimpleTextItem()
        self._angle_label.setZValue(1000)
        font = QFont("Arial", 12)
        font.setBold(True)
        self._angle_label.setFont(font)
        self._angle_label.setBrush(QBrush(_fluent_accent(235)))
        self._angle_label.setPen(_editor_pen(_shadow_color(120), 0.5))
        scene.addItem(self._angle_label)
        self._angle_label.setVisible(False)

    def _show_angle_label(self, angle_deg: float, scene_pos: QPointF):
        """在旋转位置显示当前的旋转角度标签。"""
        self._ensure_angle_label()
        if self._angle_label is None:
            return
        normalized = angle_deg % 360
        if normalized > 180:
            normalized -= 360
        self._angle_label.setText(f"{normalized:.1f}°")
        self._angle_label.setBrush(QBrush(_fluent_accent(235)))
        self._angle_label.setPen(_editor_pen(_shadow_color(120), 0.5))
        lod = self._lod()
        scale = 1.0 / max(lod, 0.1)
        self._angle_label.setScale(scale)
        offset_x = 18.0 / max(lod, 0.1)
        offset_y = -20.0 / max(lod, 0.1)
        self._angle_label.setPos(scene_pos.x() + offset_x, scene_pos.y() + offset_y)
        self._angle_label.setVisible(True)

    def _hide_angle_label(self):
        """隐藏旋转角度标签。"""
        if self._angle_label is not None:
            self._angle_label.setVisible(False)

    def _remove_angle_label(self):
        """从场景中移除角度标签。"""
        if self._angle_label is not None:
            scene = self.scene()
            if scene is not None:
                try:
                    scene.removeItem(self._angle_label)
                except (RuntimeError, AttributeError):
                    pass
            self._angle_label = None

    # ------------------------------------------------------------------
    # 对齐辅助线与吸附
    # ------------------------------------------------------------------

    def _get_white_frame_world_points_from_local(self, wf_local) -> dict:
        """根据给定的局部白框坐标，获取世界坐标中的对齐参考点。"""
        if wf_local is None:
            return {}
        left, top, right, bottom = wf_local
        cx = (left + right) / 2.0
        cy = (top + bottom) / 2.0
        return {
            "center": self.mapToScene(QPointF(cx, cy)),
            "left": self.mapToScene(QPointF(left, cy)),
            "right": self.mapToScene(QPointF(right, cy)),
            "top": self.mapToScene(QPointF(cx, top)),
            "bottom": self.mapToScene(QPointF(cx, bottom)),
        }

    def _get_white_frame_world_points(self) -> dict:
        """获取当前白框在世界坐标中的对齐参考点。"""
        return self._get_white_frame_world_points_from_local(self.geo.white_frame_local)

    def _get_other_items_snap_targets(self) -> list:
        """获取场景中其他 RegionTextItem 的对齐参考点。"""
        targets = []
        scene = self.scene()
        if scene is None:
            return targets
        for item in scene.items():
            if isinstance(item, RegionTextItem) and item is not self:
                pts = item._get_white_frame_world_points()
                if pts:
                    targets.append(pts)
        return targets

    def _calculate_snap_offset(self, my_points: dict, targets: list) -> tuple:
        """计算当前文本框与场景中其他项的对齐吸附偏移量及辅助线坐标。"""
        threshold = self._snap_threshold  # 保持 1px 的绝对距离阈值，不随缩放变化
        best_dx = None
        best_dy = None
        best_dx_dist = threshold + 0.001
        best_dy_dist = threshold + 0.001
        guide_x_info = None
        guide_y_info = None

        ref_keys = ["center", "left", "right", "top", "bottom"]
        for target_pts in targets:
            for my_key in ref_keys:
                my_pt = my_points.get(my_key)
                if my_pt is None:
                    continue
                for tgt_key in ref_keys:
                    tgt_pt = target_pts.get(tgt_key)
                    if tgt_pt is None:
                        continue
                    dx = tgt_pt.x() - my_pt.x()
                    if abs(dx) < best_dx_dist:
                        best_dx_dist = abs(dx)
                        best_dx = dx
                        guide_x_info = (tgt_pt.x(), my_pt.y(), tgt_pt.y())
                    dy = tgt_pt.y() - my_pt.y()
                    if abs(dy) < best_dy_dist:
                        best_dy_dist = abs(dy)
                        best_dy = dy
                        guide_y_info = (tgt_pt.y(), my_pt.x(), tgt_pt.x())

        snap_dx = 0.0
        snap_dy = 0.0
        guides = []
        if best_dx is not None and best_dx_dist <= threshold:
            snap_dx = best_dx
            if guide_x_info:
                x, y1, y2 = guide_x_info
                guides.append({"kind": "vertical", "x": x})
        if best_dy is not None and best_dy_dist <= threshold:
            snap_dy = best_dy
            if guide_y_info:
                y, x1, x2 = guide_y_info
                guides.append({"kind": "horizontal", "y": y})
        return snap_dx, snap_dy, guides

    def _visible_scene_rect(self, scene: QGraphicsScene) -> QRectF:
        """返回当前视图联合后的可见场景区域。"""
        visible_rect = QRectF()
        has_visible_rect = False
        for view in scene.views():
            view_rect = view.mapToScene(view.viewport().rect()).boundingRect()
            if not has_visible_rect:
                visible_rect = view_rect
                has_visible_rect = True
            else:
                visible_rect = visible_rect.united(view_rect)
        if not has_visible_rect or visible_rect.isNull():
            visible_rect = scene.sceneRect()
        return visible_rect

    def _build_guide_line(
        self,
        scene: QGraphicsScene,
        visible_rect: QRectF,
        extent: float,
        pen: QPen,
        guide_spec,
    ):
        """根据辅助线描述创建场景线条，兼容显式方向和端点线段两种格式。"""
        if isinstance(guide_spec, dict):
            kind = guide_spec.get("kind")
            if kind == "vertical":
                x = guide_spec.get("x")
                if x is None:
                    return None
                return scene.addLine(
                    x, visible_rect.top(), x, visible_rect.bottom(), pen
                )
            if kind == "horizontal":
                y = guide_spec.get("y")
                if y is None:
                    return None
                return scene.addLine(
                    visible_rect.left(), y, visible_rect.right(), y, pen
                )
            if kind == "segment":
                start = guide_spec.get("start")
                end = guide_spec.get("end")
                if start is None or end is None:
                    return None
                x1, y1 = start
                x2, y2 = end
            else:
                return None
        else:
            try:
                (x1, y1), (x2, y2) = guide_spec
            except (TypeError, ValueError):
                return None

        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length < 0.001:
            return None
        if abs(dx) < 0.001:
            return scene.addLine(x1, visible_rect.top(), x1, visible_rect.bottom(), pen)
        if abs(dy) < 0.001:
            return scene.addLine(visible_rect.left(), y1, visible_rect.right(), y1, pen)

        ux, uy = dx / length, dy / length
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        return scene.addLine(
            cx - extent * ux, cy - extent * uy, cx + extent * ux, cy + extent * uy, pen
        )

    def _detect_spacing_snap(self, my_points: dict) -> tuple:
        """智能间距吸附:检测与其它 item 对的等距关系。

        对每对 (pa, pb),规范化使较小 far 的为"左/上"框,在两个轴上分别尝试
        两个吸附候选:
          1. 拖到右框远侧:my_near 对齐到 right_far + gap
          2. 拖到左框近侧:my_far  对齐到 left_near - gap
        """
        scene = self.scene()
        if scene is None:
            return 0.0, 0.0, []

        others: list[dict] = []
        for item in scene.items():
            if not isinstance(item, RegionTextItem):
                continue
            if item is self or item.isSelected():
                continue
            pts = item._get_white_frame_world_points()
            if pts and all(pts.get(k) for k in ("left", "right", "top", "bottom")):
                others.append(pts)
        if len(others) < 2:
            return 0.0, 0.0, []

        threshold = self._spacing_snap_threshold
        snap = [0.0, 0.0]  # [dx, dy]
        guides: list = []

        # 每个轴的元数据: (axis_index, ori, near_key, far_key, perp_key, abcd_keys)
        axes = [
            (0, "h", "left", "right", "y", ("x1", "x2", "x3", "x4")),
            (1, "v", "top", "bottom", "x", ("y1", "y2", "y3", "y4")),
        ]

        for axis_idx, ori, near_k, far_k, perp_k, abcd_keys in axes:
            my_near = my_points.get(near_k)
            my_far = my_points.get(far_k)
            if not (my_near and my_far):
                continue
            comp = (lambda p: p.x()) if axis_idx == 0 else (lambda p: p.y())
            perp = (lambda p: p.y()) if axis_idx == 0 else (lambda p: p.x())

            for i, pa in enumerate(others):
                for pb in others[i + 1 :]:
                    an, af = comp(pa[near_k]), comp(pa[far_k])
                    bn, bf = comp(pb[near_k]), comp(pb[far_k])
                    # 规范化:far 较小的为"左/上"框
                    if af < bn:
                        ln_, lf_, rn_, rf_ = an, af, bn, bf
                    elif bf < an:
                        ln_, lf_, rn_, rf_ = bn, bf, an, af
                    else:
                        continue
                    gap = rn_ - lf_
                    if gap < 4:
                        continue
                    candidates = [
                        (rf_ + gap, my_near, (lf_, rn_, rf_, rf_ + gap)),
                        (ln_ - gap, my_far, (ln_ - gap, ln_, lf_, rn_)),
                    ]
                    for tgt, my_edge, abcd in candidates:
                        if (
                            abs(comp(my_edge) - tgt) < threshold
                            and abs(snap[axis_idx]) < 0.01
                        ):
                            snap[axis_idx] = tgt - comp(my_edge)
                            spec = {
                                "kind": "spacing",
                                "ori": ori,
                                "label": f"{gap:.0f}",
                                perp_k: perp(my_edge),
                            }
                            for key, value in zip(abcd_keys, abcd):
                                spec[key] = value
                            guides.append(spec)

        return snap[0], snap[1], guides

    def _show_guide_lines(self, guide_specs: list, is_rotation: bool = False):
        """在场景中绘制全屏的对齐/旋转辅助虚线 + 间距标尺。"""
        self._clear_guide_lines()
        scene = self.scene()
        if scene is None or not guide_specs:
            return

        visible_rect = self._visible_scene_rect(scene)
        extent = 2.0 * math.hypot(visible_rect.width(), visible_rect.height())

        if is_rotation:
            pen = QPen(QColor(255, 165, 0, 255), 1.5)
        else:
            pen = QPen(QColor(0, 255, 255, 255), 2.0)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)

        # 间距标尺的画笔：亮橙色实线，粗 2px
        sp_pen = QPen(QColor(255, 180, 60, 255), 2)
        sp_pen.setCosmetic(True)

        for guide_spec in guide_specs:
            if isinstance(guide_spec, dict) and guide_spec.get("kind") == "spacing":
                ori = guide_spec.get("ori", "h")
                label = guide_spec.get("label", "")
                tick_half = 24.0  # 刻度线半长

                if ori == "h":
                    # 参考间距 (x1,x2) 和目标间距 (x3,x4) 各画一对竖线
                    for xa, xb in [
                        (guide_spec.get("x1"), guide_spec.get("x2")),
                        (guide_spec.get("x3"), guide_spec.get("x4")),
                    ]:
                        if xa is not None and xb is not None:
                            y = guide_spec.get("y", 0)
                            ln = scene.addLine(
                                xa, y - tick_half, xa, y + tick_half, sp_pen
                            )
                            ln.setZValue(9999)
                            self._guide_lines.append(ln)
                            ln = scene.addLine(
                                xb, y - tick_half, xb, y + tick_half, sp_pen
                            )
                            ln.setZValue(9999)
                            self._guide_lines.append(ln)
                            # 标签放在两根刻度线中间上方
                            lbl = QGraphicsSimpleTextItem(label)
                            lbl.setPos((xa + xb) / 2.0 - 10, y - tick_half - 22)
                            lbl.setZValue(9999)
                            lbl.setBrush(QBrush(QColor(255, 180, 60)))
                            f = lbl.font()
                            f.setPixelSize(16)
                            f.setBold(True)
                            lbl.setFont(f)
                            scene.addItem(lbl)
                            self._spacing_labels.append(lbl)
                else:
                    for ya, yb in [
                        (guide_spec.get("y1"), guide_spec.get("y2")),
                        (guide_spec.get("y3"), guide_spec.get("y4")),
                    ]:
                        if ya is not None and yb is not None:
                            x = guide_spec.get("x", 0)
                            ln = scene.addLine(
                                x - tick_half, ya, x + tick_half, ya, sp_pen
                            )
                            ln.setZValue(9999)
                            self._guide_lines.append(ln)
                            ln = scene.addLine(
                                x - tick_half, yb, x + tick_half, yb, sp_pen
                            )
                            ln.setZValue(9999)
                            self._guide_lines.append(ln)
                            lbl = QGraphicsSimpleTextItem(label)
                            lbl.setPos(x - tick_half - 34, (ya + yb) / 2.0 - 10)
                            lbl.setZValue(9999)
                            lbl.setBrush(QBrush(QColor(255, 180, 60)))
                            f = lbl.font()
                            f.setPixelSize(16)
                            f.setBold(True)
                            lbl.setFont(f)
                            scene.addItem(lbl)
                            self._spacing_labels.append(lbl)
            else:
                line = self._build_guide_line(
                    scene, visible_rect, extent, pen, guide_spec
                )
                if line is None:
                    continue
                line.setZValue(9999)
                self._guide_lines.append(line)

    def _clear_guide_lines(self):
        """清除所有辅助线和间距标签。"""
        scene = self.scene()
        for line in self._guide_lines:
            try:
                if scene is not None:
                    scene.removeItem(line)
            except (RuntimeError, AttributeError):
                pass
        self._guide_lines.clear()
        for label in self._spacing_labels:
            try:
                if scene is not None:
                    scene.removeItem(label)
            except (RuntimeError, AttributeError):
                pass
        self._spacing_labels.clear()

    # ------------------------------------------------------------------
    # 手柄命中检测
    # ------------------------------------------------------------------

    def _get_handle_at(self, pos: QPointF):
        ri = self._rotate_handle_info()
        rot_hit_r = ri["hit_radius"]
        dx = ri["rot_pos"].x() - pos.x()
        dy = ri["rot_pos"].y() - pos.y()
        if dx * dx + dy * dy <= rot_hit_r * rot_hit_r:
            return "rotate", (-1, -1)

        if self._show_white_box and self.geo.white_frame_local is not None:
            result = self._white_handle_at(pos)
            if result[0] is not None:
                return result
            if self._point_in_white_frame(pos):
                return "white_move", (0, 0)

        return None, (-1, -1)

    def _white_handle_at(self, pos: QPointF):
        mtx = self._white_handle_metrics()
        hr_sq = mtx["hit_radius"] ** 2

        for i, p in enumerate(self._white_corner_points()):
            if (p.x() - pos.x()) ** 2 + (p.y() - pos.y()) ** 2 <= hr_sq:
                return "white_corner", i

        for i, p in enumerate(self._white_edge_points()):
            if (p.x() - pos.x()) ** 2 + (p.y() - pos.y()) ** 2 <= hr_sq:
                return "white_edge", i

        return None, (-1, -1)

    def _point_in_white_frame(self, pos: QPointF) -> bool:
        quad = self.geo.white_frame_quad_local
        if quad is not None:
            poly = QPolygonF([QPointF(float(x), float(y)) for x, y in quad])
            return bool(poly.containsPoint(pos, Qt.FillRule.OddEvenFill))
        wf = self.geo.white_frame_local
        if wf is None:
            return False
        return wf[0] <= pos.x() <= wf[2] and wf[1] <= pos.y() <= wf[3]

    # ------------------------------------------------------------------
    # 提交入口
    # ------------------------------------------------------------------

    def _emit_region_update(self, event, new_data: dict):
        cb = self.geometry_callback
        idx = self.region_index
        self.region_data = copy.deepcopy(new_data)
        super().mouseReleaseEvent(event)
        self._in_callback = True
        try:
            cb(idx, new_data)
        finally:
            self._in_callback = False

    # ------------------------------------------------------------------
    # 鼠标交互
    # ------------------------------------------------------------------

    def hoverMoveEvent(self, event: QGraphicsSceneMouseEvent):
        try:
            if not self.scene():
                super().hoverMoveEvent(event)
                return
            if self._active_view_tool() in DRAWING_TOOLS:
                self._clear_hover_cursor()
                super().hoverMoveEvent(event)
                return

            if self.isSelected():
                handle, idx = self._get_handle_at(event.pos())
                cursor_map = {
                    "rotate": Qt.CursorShape.SizeAllCursor,
                    "white_move": Qt.CursorShape.SizeAllCursor,
                }
                if handle == "white_corner":
                    cursor_map["white_corner"] = (
                        Qt.CursorShape.SizeFDiagCursor
                        if idx in (0, 2)
                        else Qt.CursorShape.SizeBDiagCursor
                    )
                elif handle == "white_edge":
                    cursor_map["white_edge"] = (
                        Qt.CursorShape.SizeVerCursor
                        if idx in (0, 2)
                        else Qt.CursorShape.SizeHorCursor
                    )
                cursor = cursor_map.get(handle)
                if cursor:
                    self._apply_hover_cursor(cursor)
                else:
                    self._clear_hover_cursor()
            else:
                self._clear_hover_cursor()
            super().hoverMoveEvent(event)
        except Exception as e:
            logger.debug(f"[RegionTextItem] hoverMoveEvent: {e}")

    def hoverLeaveEvent(self, event):
        self._clear_hover_cursor()
        super().hoverLeaveEvent(event)

    def _apply_hover_cursor(self, shape):
        self.setCursor(shape)
        view = self._primary_view()
        if view is not None and self._active_view_tool() == "select":
            view.viewport().setCursor(QCursor(shape))

    def _clear_hover_cursor(self):
        self.unsetCursor()
        view = self._primary_view()
        if view is not None and self._active_view_tool() == "select":
            view.viewport().unsetCursor()

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent):
        try:
            if not self.scene():
                super().mousePressEvent(event)
                return

            local_pos = event.pos()

            if event.button() == Qt.MouseButton.LeftButton:
                view = self._primary_view()
                if not view or not hasattr(view, "model"):
                    super().mousePressEvent(event)
                    return

                was_selected = self.isSelected()
                handle, indices = (None, (-1, -1))
                if was_selected:
                    handle, indices = self._get_handle_at(local_pos)
                super().mousePressEvent(event)

                if was_selected and self.isSelected():
                    self._save_drag_start_state(event, local_pos, handle, indices)
                else:
                    self._reset_interaction_state()
                event.accept()
                return
            super().mousePressEvent(event)
        except Exception as e:
            logger.error(
                f"[RegionTextItem] mousePressEvent: {e}\n{traceback.format_exc()}"
            )

    def _save_drag_start_state(self, event, local_pos, handle, indices):
        """保存拖动开始时的所有状态。"""
        self._clear_drag_context()
        self._is_dragging = bool(handle)
        self._drag_start_pos = local_pos
        self._drag_start_scene_pos = event.scenePos()
        self._drag_start_polygons = [QPolygonF(p) for p in self.polygons]
        self._drag_start_rotation = self.rotation()
        self._drag_start_angle = self.rotation_angle
        self._drag_start_center = self._rotation_pivot_local()
        self._drag_start_scene_rect = self.sceneBoundingRect() if self.scene() else None
        self._drag_start_visual_center = QPointF(self.visual_center)

        if handle:
            self._interaction_mode = handle
            self._drag_handle_indices = indices

            if handle in ("white_corner", "white_edge"):
                self._capture_white_frame_drag_context()
                self._drag_start_white_handle_world = (
                    self._white_handle_world_at_start()
                )
            elif handle == "white_move":
                self._capture_white_frame_drag_context(capture_text_pos=True)
                self._capture_batch_drag_peers()
            elif handle == "rotate":
                self.setTransformOriginPoint(QPointF(0, 0))
                self._drag_start_pivot_scene = self.mapToScene(self._drag_start_center)
                vec = event.scenePos() - self._drag_start_pivot_scene
                self._drag_start_angle_rad = np.arctan2(vec.y(), vec.x())
                self._drag_last_angle_rad = self._drag_start_angle_rad
                self._drag_raw_rotation = self.rotation()
            else:
                self._reset_interaction_state()
        else:
            self._reset_interaction_state()

    def mouseMoveEvent(self, event: QGraphicsSceneMouseEvent):
        try:
            if self._interaction_mode == "none":
                super().mouseMoveEvent(event)
                return

            if self._interaction_mode == "rotate":
                self._handle_rotate_drag(event)
            elif self._interaction_mode in ("white_corner", "white_edge"):
                self._handle_white_frame_edit(event)
            elif self._interaction_mode == "white_move":
                self._handle_white_frame_move(event)
            else:
                super().mouseMoveEvent(event)
            event.accept()
        except Exception as e:
            logger.error(
                f"[RegionTextItem] mouseMoveEvent: {e}\n{traceback.format_exc()}"
            )

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent):
        if event.button() != Qt.MouseButton.LeftButton:
            # 拖拽过程中释放右键/中键：绝不提交几何、也不打断进行中的拖拽
            try:
                super().mouseReleaseEvent(event)
            except RuntimeError:
                pass
            return

        # 提交回调可能触发 regions_changed → item 重建，销毁本对象；
        # 回调返回后访问 self 必须先做存活检查，reset 只在最后调一次。
        mode = self._interaction_mode
        try:
            if mode == "rotate":
                self._commit_rotation(event)
            elif mode in ("white_corner", "white_edge", "white_move"):
                self._commit_white_frame(event, mode)
            else:
                super().mouseReleaseEvent(event)
        except RuntimeError:
            # item 已在回调里被销毁，任何后续访问都会从虚函数抛异常导致 abort
            return
        except Exception as e:
            logger.error(
                f"[RegionTextItem] mouseReleaseEvent: {e}\n{traceback.format_exc()}"
            )

        if sip.isdeleted(self):
            return
        try:
            self._reset_interaction_state()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # 旋转拖拽
    # ------------------------------------------------------------------

    def _handle_rotate_drag(self, event):
        """执行旋转拖拽逻辑，包含角度实时显示与吸附计算。"""
        center_scene = self._drag_start_pivot_scene
        vec = event.scenePos() - center_scene
        new_angle_rad = np.arctan2(vec.y(), vec.x())
        delta_rad = np.arctan2(
            np.sin(new_angle_rad - self._drag_last_angle_rad),
            np.cos(new_angle_rad - self._drag_last_angle_rad),
        )
        delta_deg = np.degrees(delta_rad)
        self._drag_last_angle_rad = new_angle_rad
        self._drag_raw_rotation += delta_deg
        new_rot = self._drag_raw_rotation

        if self._snap_enabled:
            # --- 角度吸附逻辑 ---
            snap_targets = [
                0.0,
                90.0,
                180.0,
                270.0,
                360.0,
                -90.0,
                -180.0,
                -270.0,
                -360.0,
            ]
            # 获取其他文本框的角度
            scene = self.scene()
            if scene is not None:
                for item in scene.items():
                    if isinstance(item, RegionTextItem) and item is not self:
                        snap_targets.append(item.rotation() % 360)
                        snap_targets.append((item.rotation() % 360) - 360)

            best_diff = 3.0  # 角度吸附阈值 3 度
            snapped_rot = new_rot
            normalized_rot = new_rot % 360
            for target in snap_targets:
                normalized_target = target % 360
                diff = min(
                    abs(normalized_rot - normalized_target),
                    360 - abs(normalized_rot - normalized_target),
                )
                if diff <= best_diff:
                    best_diff = diff
                    # 需要算出一个实际的旋转度数
                    # 尽量保持接近 new_rot 的那个圈数
                    rounds = round((new_rot - target) / 360.0)
                    snapped_rot = target + rounds * 360.0

            new_rot = snapped_rot
        self.setRotation(new_rot)

        # 保持白框中心（局部点）在场景中不动
        theta = np.radians(new_rot)
        cos_t, sin_t = np.cos(theta), np.sin(theta)
        px, py = self._drag_start_center.x(), self._drag_start_center.y()
        self.setPos(
            QPointF(
                center_scene.x() - (px * cos_t - py * sin_t),
                center_scene.y() - (px * sin_t + py * cos_t),
            )
        )
        self.visual_center = QPointF(self.pos())

        # 显示旋转角度
        rot_handle_scene = self.mapToScene(self._rotate_handle_info()["rot_pos"])
        self._show_angle_label(new_rot, rot_handle_scene)

        # ====== 旋转时的整框延长线（辅助对齐背景斜线） ======
        wf = self.geo.white_frame_local
        if wf is not None:
            left, top, right, bottom = wf
            pts = [
                self.mapToScene(QPointF(left, top)),
                self.mapToScene(QPointF(right, top)),
                self.mapToScene(QPointF(right, bottom)),
                self.mapToScene(QPointF(left, bottom)),
            ]
            rot_guides = [
                ((pts[0].x(), pts[0].y()), (pts[1].x(), pts[1].y())),
                ((pts[1].x(), pts[1].y()), (pts[2].x(), pts[2].y())),
                ((pts[2].x(), pts[2].y()), (pts[3].x(), pts[3].y())),
                ((pts[3].x(), pts[3].y()), (pts[0].x(), pts[0].y())),
            ]
            self._show_guide_lines(rot_guides, is_rotation=True)

    def _commit_rotation(self, event):
        new_angle = self.rotation()
        self.rotation_angle = float(new_angle)

        old_center = self.geo.center
        if not (isinstance(old_center, (list, tuple)) and len(old_center) >= 2):
            old_center = [self.visual_center.x(), self.visual_center.y()]
        delta_x = float(self.pos().x()) - float(old_center[0])
        delta_y = float(self.pos().y()) - float(old_center[1])

        new_lines = []
        for poly in self.region_data.get("lines", []):
            new_poly = []
            for p in poly:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    new_poly.append([float(p[0]) + delta_x, float(p[1]) + delta_y])
            if new_poly:
                new_lines.append(new_poly)

        new_cx, new_cy = float(self.pos().x()), float(self.pos().y())
        self.visual_center = QPointF(new_cx, new_cy)

        # 同步 geo 状态：更新 center、lines、angle，并重建 polygons_local 和白框
        self.geo.center = [new_cx, new_cy]
        self.geo.angle = float(new_angle)
        if new_lines:
            self.geo.lines = new_lines
        self.geo._rebuild_polygons_local()

        new_data = build_rotate_region_data(
            self.region_data,
            new_angle,
            new_center=[new_cx, new_cy],
            new_lines=new_lines or None,
        )
        self._emit_region_update(event, new_data)

    # ------------------------------------------------------------------
    # 白框编辑
    # ------------------------------------------------------------------

    def _handle_white_frame_edit(self, event: QGraphicsSceneMouseEvent):
        try:
            if (
                self._drag_handle_indices is None
                or self._drag_start_white_frame_local is None
            ):
                return

            if self.geo.white_frame_quad_local is not None:
                self._handle_perspective_corner_drag(event)
                return

            left0, top0, right0, bottom0 = self._drag_start_white_frame_local
            cx, cy = self.geo.center
            start_verts = [
                [left0 + cx, top0 + cy],
                [right0 + cx, top0 + cy],
                [right0 + cx, bottom0 + cy],
                [left0 + cx, bottom0 + cy],
            ]

            delta = event.scenePos() - self._drag_start_scene_pos
            if self._drag_start_white_handle_world is not None:
                bx, by = self._drag_start_white_handle_world
                mouse = (bx + delta.x(), by + delta.y())
            else:
                mouse = (event.scenePos().x(), event.scenePos().y())

            if self._is_center_scale_enabled():
                angle = self.rotation()
                local_mouse = (
                    rotate_point(mouse[0], mouse[1], -angle, cx, cy) if angle else mouse
                )
                nl, nt, nr, nb = calculate_center_scaled_rect(
                    self._drag_start_white_frame_local,
                    "corner" if self._interaction_mode == "white_corner" else "edge",
                    self._drag_handle_indices,
                    (local_mouse[0] - cx, local_mouse[1] - cy),
                )
            else:
                if self._interaction_mode == "white_corner":
                    new_verts = calculate_new_vertices_on_drag(
                        start_verts,
                        self._drag_handle_indices,
                        mouse,
                        self.rotation_angle,
                        (cx, cy),
                    )
                elif self._interaction_mode == "white_edge":
                    new_verts = calculate_new_edge_on_drag(
                        start_verts,
                        self._drag_handle_indices,
                        mouse,
                        self.rotation_angle,
                        (cx, cy),
                    )
                else:
                    return

                if not new_verts or len(new_verts) != 4:
                    return

                nl = min(p[0] for p in new_verts) - cx
                nr = max(p[0] for p in new_verts) - cx
                nt = min(p[1] for p in new_verts) - cy
                nb = max(p[1] for p in new_verts) - cy
            min_s = 8.0
            if nr - nl < min_s:
                e = (min_s - (nr - nl)) / 2.0
                nl -= e
                nr += e
            if nb - nt < min_s:
                e = (min_s - (nb - nt)) / 2.0
                nt -= e
                nb += e

            old_rect = self.sceneBoundingRect() if self.scene() else None
            self.prepareGeometryChange()
            self._shape_path = None
            self.geo.set_custom_white_frame_local([nl, nt, nr, nb])
            self.update()
            self._invalidate_scene_rect(old_rect)

        except Exception as e:
            logger.error(
                f"[RegionTextItem] _handle_white_frame_edit: {e}\n{traceback.format_exc()}"
            )

    def _handle_perspective_corner_drag(self, event: QGraphicsSceneMouseEvent):
        """透视模式：单个角点自由移动（局部坐标）。"""
        if self._interaction_mode != "white_corner":
            return
        if self._drag_start_white_frame_quad_local is None:
            return
        idx = self._drag_handle_indices
        if not (0 <= idx < 4):
            return
        local = self.mapFromScene(event.scenePos())
        quad = [list(p) for p in self._drag_start_white_frame_quad_local]
        quad[idx] = [float(local.x()), float(local.y())]
        # 自交 / 凹四边形会让 quadToQuad 和导出 homography 失败；无效时
        # 保留上一次有效状态，拖动不会跳成蝴蝶结。
        if not _is_valid_quad(quad):
            return
        old_rect = self.sceneBoundingRect() if self.scene() else None
        self.prepareGeometryChange()
        self._shape_path = None
        self.geo.set_custom_white_frame_quad(quad)
        if self._text_source_pixmap is not None:
            self.update_text_pixmap(self._text_source_pixmap, QPointF(0, 0))
        self.update()
        self._invalidate_scene_rect(old_rect)

    def _handle_white_frame_move(self, event: QGraphicsSceneMouseEvent):
        """执行白框平移逻辑，包含位置对齐吸附与辅助线显示。"""
        try:
            if self._drag_start_white_frame_local is None:
                return

            if self.geo.white_frame_quad_local is not None:
                self._handle_perspective_frame_move(event)
                return

            old_rect = self.sceneBoundingRect() if self.scene() else None
            scene_delta = event.scenePos() - self._drag_start_scene_pos

            # 场景位移 → 局部位移（逆旋转）
            angle_rad = np.radians(self.rotation())
            cos_a, sin_a = np.cos(angle_rad), np.sin(angle_rad)
            dx = scene_delta.x() * cos_a + scene_delta.y() * sin_a
            dy = -scene_delta.x() * sin_a + scene_delta.y() * cos_a

            left, top, right, bottom = self._drag_start_white_frame_local
            moved = [left + dx, top + dy, right + dx, bottom + dy]

            if self._snap_enabled:
                # --- 吸附：边缘 + 间距从同一位置独立计算，间距优先 ---
                my_points = self._get_white_frame_world_points_from_local(moved)
                targets = self._get_other_items_snap_targets()
                guide_specs = []
                edge_dx = edge_dy = 0.0
                if my_points and targets:
                    edge_dx, edge_dy, edge_guides = self._calculate_snap_offset(
                        my_points, targets
                    )
                    guide_specs.extend(edge_guides)
                spacing_dx, spacing_dy, spacing_guides = self._detect_spacing_snap(
                    my_points
                )
                guide_specs.extend(spacing_guides)
                if spacing_dx != 0.0 or spacing_dy != 0.0:
                    sldx = spacing_dx * cos_a + spacing_dy * sin_a
                    sldy = -spacing_dx * sin_a + spacing_dy * cos_a
                    moved = [
                        moved[0] + sldx,
                        moved[1] + sldy,
                        moved[2] + sldx,
                        moved[3] + sldy,
                    ]
                    dx += sldx
                    dy += sldy
                elif edge_dx != 0.0 or edge_dy != 0.0:
                    eldx = edge_dx * cos_a + edge_dy * sin_a
                    eldy = -edge_dx * sin_a + edge_dy * cos_a
                    moved = [
                        moved[0] + eldx,
                        moved[1] + eldy,
                        moved[2] + eldx,
                        moved[3] + eldy,
                    ]
                    dx += eldx
                    dy += eldy
                if guide_specs:
                    self._show_guide_lines(guide_specs)
                else:
                    self._clear_guide_lines()
                # --- 吸附逻辑结束 ---
            else:
                self._clear_guide_lines()

            self.prepareGeometryChange()
            self._shape_path = None
            self.geo.set_custom_white_frame_local(moved)
            # 轻量预览：仅平移文字层
            self.text_item.setPos(self._drag_start_text_item_pos + QPointF(dx, dy))
            self.update()
            self._invalidate_scene_rect(old_rect)

            # 批量移动其他选中项
            self._move_batch_peers(scene_delta.x(), scene_delta.y())

        except Exception as e:
            logger.error(
                f"[RegionTextItem] _handle_white_frame_move: {e}\n{traceback.format_exc()}"
            )

    def _handle_perspective_frame_move(self, event: QGraphicsSceneMouseEvent):
        """透视模式：整体平移四边形（局部坐标）。"""
        if self._drag_start_white_frame_quad_local is None:
            return
        old_rect = self.sceneBoundingRect() if self.scene() else None
        scene_delta = event.scenePos() - self._drag_start_scene_pos

        angle_rad = np.radians(self.rotation())
        cos_a, sin_a = np.cos(angle_rad), np.sin(angle_rad)
        dx = scene_delta.x() * cos_a + scene_delta.y() * sin_a
        dy = -scene_delta.x() * sin_a + scene_delta.y() * cos_a

        quad = [
            [x + dx, y + dy] for x, y in self._drag_start_white_frame_quad_local
        ]
        self.prepareGeometryChange()
        self._shape_path = None
        self.geo.set_custom_white_frame_quad(quad)
        self.text_item.setPos(self._drag_start_text_item_pos + QPointF(dx, dy))
        self.update()
        self._invalidate_scene_rect(old_rect)

        self._move_batch_peers(scene_delta.x(), scene_delta.y())

    def _commit_white_frame(self, event, edit_mode=None):
        scene = self.scene()
        if (
            scene
            and hasattr(self, "_drag_start_scene_rect")
            and self._drag_start_scene_rect is not None
        ):
            update_rect = self._drag_start_scene_rect.united(self.sceneBoundingRect())
            scene.invalidate(update_rect, QGraphicsScene.SceneLayer.ItemLayer)
            scene.update(update_rect)

        patch = self.geo.to_region_data_patch()
        new_data = build_white_frame_region_data(
            self.region_index,
            self.region_data,
            patch,
            self.geo.white_frame_local,
            old_white_frame_local=self._drag_start_white_frame_local,
            edit_mode=edit_mode,
            white_frame_quad_local=self.geo.white_frame_quad_local,
            old_white_frame_quad_local=self._drag_start_white_frame_quad_local,
        )
        self._emit_region_update(event, new_data)

        # 回调可能已销毁本 item：存活时才继续提交批量 peers
        if sip.isdeleted(self):
            return
        self._commit_batch_peers(event)

    def _white_handle_world_at_start(self):
        if self._drag_start_white_frame_local is None:
            return None
        left, top, right, bottom = self._drag_start_white_frame_local
        cx, cy = self.geo.center
        angle = self.rotation_angle

        quad = self._drag_start_white_frame_quad_local
        if quad is not None:
            if self._interaction_mode != "white_corner":
                return None
            idx = self._drag_handle_indices
            if not (0 <= idx < 4):
                return None
            point = (quad[idx][0] + cx, quad[idx][1] + cy)
            return self._rotated_world_point(point, cx, cy, angle)

        if self._interaction_mode == "white_corner":
            idx = self._drag_handle_indices
            corners = [
                (left + cx, top + cy),
                (right + cx, top + cy),
                (right + cx, bottom + cy),
                (left + cx, bottom + cy),
            ]
            if not (0 <= idx < 4):
                return None
            return self._rotated_world_point(corners[idx], cx, cy, angle)

        if self._interaction_mode == "white_edge":
            idx = self._drag_handle_indices
            edge_points = self._white_edge_world_points(
                left, top, right, bottom, cx, cy
            )
            if not (0 <= idx < 4):
                return None
            return self._rotated_world_point(edge_points[idx], cx, cy, angle)

        return None

    # ------------------------------------------------------------------
    # 场景刷新
    # ------------------------------------------------------------------

    def _invalidate_scene_rect(self, old_rect):
        if self.scene() and old_rect is not None:
            new_rect = self.sceneBoundingRect()
            update_rect = old_rect.united(new_rect)
            self.scene().invalidate(update_rect, QGraphicsScene.SceneLayer.ItemLayer)
            self.scene().update(update_rect)

    # ------------------------------------------------------------------
    # WYSIWYG 占位（实际渲染由 GraphicsView 驱动）
    # ------------------------------------------------------------------
