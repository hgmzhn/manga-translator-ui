from __future__ import annotations

import cv2
import numpy as np
from PyQt6.QtCore import QEvent, QPointF, Qt, pyqtSlot
from PyQt6.QtGui import (
    QColor,
    QCursor,
    QImage,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QGraphicsEllipseItem, QGraphicsView
from qfluentwidgets import Action, RoundMenu

from editor.image_utils import image_like_to_rgb_array
from editor.mask_region import local_rect_from_quad, normalize_mask_for_shape
from editor.render_text_value import region_has_translation
from services import get_config_service

from .graphics_items import RegionTextItem


class GraphicsViewInputMixin:
    # 视图缩放上下限：防止滚轮缩放跑飞（极小 lod 还会造成 item 描边溢出 boundingRect 残影）
    MIN_VIEW_SCALE = 0.05
    MAX_VIEW_SCALE = 50.0

    def _region_item_at_view_pos(self, view_pos):
        item_at_pos = self.itemAt(view_pos)
        check_item = item_at_pos
        while check_item:
            if isinstance(check_item, RegionTextItem):
                return check_item
            check_item = check_item.parentItem()
        return None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._emit_view_state_changed()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self._emit_view_state_changed()

    def _apply_zoom(self, factor: float):
        """按倍率缩放视图，并钳制在 [MIN_VIEW_SCALE, MAX_VIEW_SCALE]。"""
        current = abs(float(self.transform().m11()))
        if current <= 0.0:
            current = 1.0
        target = min(max(current * factor, self.MIN_VIEW_SCALE), self.MAX_VIEW_SCALE)
        effective = target / current
        if abs(effective - 1.0) > 1e-9:
            self.scale(effective, effective)
        self._update_cursor()
        self._emit_view_state_changed()

    def _scroll_canvas_vertically(
        self, event, angle_delta: int, pixel_delta: int = 0
    ) -> None:
        """按滚轮步进垂直滚动画布；若无滚动条（如轻量单测桩）则退回父类处理。"""
        vbar = self.verticalScrollBar() if hasattr(self, "verticalScrollBar") else None
        viewport = self.viewport() if hasattr(self, "viewport") else None
        if vbar is None or viewport is None:
            super().wheelEvent(event)
            return

        if pixel_delta != 0:
            vbar.setValue(vbar.value() - int(pixel_delta))
            event.accept()
            return

        vp_h = max(1, int(viewport.height()))
        step_px = max(96.0, float(vp_h) * 0.16)
        delta_px = int(round((float(angle_delta) / 120.0) * step_px))
        if delta_px == 0:
            delta_px = 1 if angle_delta > 0 else -1
        vbar.setValue(vbar.value() - delta_px)
        event.accept()

    def wheelEvent(self, event):
        angle_delta = event.angleDelta()
        delta_y = int(angle_delta.y())
        delta_x = int(angle_delta.x())
        pixel_y = 0
        pixel_x = 0
        if hasattr(event, "pixelDelta"):
            pixel_delta = event.pixelDelta()
            pixel_y = int(pixel_delta.y())
            pixel_x = int(pixel_delta.x())

        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        alt_pressed = bool(modifiers & Qt.KeyboardModifier.AltModifier)
        long_strip_mode = bool(getattr(self, "_long_strip_mode", False))

        # 普通模式：裸滚轮缩放，Alt+滚轮垂直滚动；
        # 长条模式：裸滚轮垂直滚动，Alt+滚轮缩放（避免抢占 Ctrl+滚轮 调字号）。
        want_zoom = (not long_strip_mode and not alt_pressed) or (
            long_strip_mode and alt_pressed
        )

        if not want_zoom:
            if alt_pressed:
                # Windows/Qt 下按住 Alt 滚动纵轮常被映射为横向 delta_x，统一兜底读取
                scroll_pixel = pixel_y if pixel_y != 0 else pixel_x
                scroll_angle = delta_y if delta_y != 0 else delta_x
                if scroll_pixel != 0 or scroll_angle != 0:
                    self._scroll_canvas_vertically(event, scroll_angle, scroll_pixel)
                    return
                super().wheelEvent(event)
                return

            # 长条模式裸滚轮：触控板像素级滚动或横向滚动交给 Qt 原生处理（保留惯性），
            # 鼠标有级纵轮按视口比例加速垂直滚动，浏览长条更跟手。
            if pixel_y != 0 or (delta_y == 0 and (delta_x != 0 or pixel_x != 0)):
                super().wheelEvent(event)
                return
            if delta_y != 0:
                self._scroll_canvas_vertically(event, delta_y, 0)
                return
            super().wheelEvent(event)
            return

        zoom_delta = delta_y
        if zoom_delta == 0:
            if alt_pressed and delta_x != 0:
                zoom_delta = delta_x
            elif pixel_y != 0 and abs(pixel_y) >= abs(pixel_x):
                zoom_delta = pixel_y
            elif alt_pressed and pixel_x != 0:
                zoom_delta = pixel_x

        if zoom_delta == 0:
            # 横向滚轮/触摸板：不是缩放手势，交回默认处理
            super().wheelEvent(event)
            return

        if hasattr(event, "phase") and event.phase() == Qt.ScrollPhase.ScrollMomentum:
            # 忽略 macOS 触控板抬手后的惯性阶段，避免缩放继续滑飞
            event.accept()
            return

        zoom_in_factor = 1.15
        steps = max(-1.0, min(1.0, zoom_delta / 120.0))
        self._apply_zoom(zoom_in_factor ** steps)
        event.accept()

    # ------------------------- 统一交互终结 -------------------------

    def _has_active_interaction(self) -> bool:
        return bool(
            self.selection_manager.is_box_selecting
            or self._is_drawing
            or self._is_drawing_textbox
            or self._clone_drawing
            or self._region_drag_active
            or self._hand_scroll_active
        )

    def _cancel_active_interaction(
        self,
        commit: bool,
        *,
        ctrl_pressed: bool = False,
        allow_tool_switch: bool = True,
    ):
        """Finish or discard every in-progress canvas interaction."""
        if self.selection_manager.is_box_selecting:
            if commit:
                self.selection_manager.finish_box_select(ctrl_pressed)
            else:
                self.selection_manager.cancel_box_select()

        if self._is_drawing_textbox:
            if commit:
                self._finish_textbox_drawing(switch_to_select=allow_tool_switch)
            else:
                self._abort_textbox_drawing()

        if self._clone_drawing or self._is_drawing:
            self._end_stroke(commit)

        if self._region_drag_active:
            self.region_drag_finished.emit()
        self._region_drag_candidate = False
        self._region_drag_active = False
        self._potential_drag = False
        self._drag_start_pos = None

        self._end_hand_scroll()

    # ------------------------- 中键 / 空格+左键平移（对称合成左键） -------------------------

    def _begin_hand_scroll(
        self,
        event,
        trigger_button: Qt.MouseButton = Qt.MouseButton.MiddleButton,
    ):
        """中键或空格+左键按下：切 ScrollHandDrag 并合成左键 press 喂给 QGraphicsView。"""
        if self._hand_scroll_active:
            return
        self._hand_scroll_active = True
        self._hand_scroll_button = trigger_button
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            event.position(),
            event.globalPosition(),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            event.modifiers(),
        )
        super().mousePressEvent(press)
        self._update_cursor()

    def _end_hand_scroll(self, event=None):
        """与 _begin_hand_scroll 对称：合成左键 release 喂给 QGraphicsView，
        让内部 handScrolling 状态正常复位，然后才切回 NoDrag。"""
        if not self._hand_scroll_active:
            return
        self._hand_scroll_active = False
        self._hand_scroll_button = None
        if event is not None:
            position = event.position()
            global_position = event.globalPosition()
            modifiers = event.modifiers()
        else:
            global_pos = QCursor.pos()
            position = QPointF(self.viewport().mapFromGlobal(global_pos))
            global_position = QPointF(global_pos)
            modifiers = Qt.KeyboardModifier.NoModifier
        release = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            position,
            global_position,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            modifiers,
        )
        super().mouseReleaseEvent(release)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self._update_cursor()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._has_active_interaction():
            self._cancel_active_interaction(commit=False)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            if event.isAutoRepeat():
                event.accept()
                return
            if not self._has_active_interaction():
                self._space_pan_key_down = True
                self._update_cursor()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Space:
            if event.isAutoRepeat():
                event.accept()
                return
            self._space_pan_key_down = False
            if (
                self._hand_scroll_active
                and self._hand_scroll_button == Qt.MouseButton.LeftButton
            ):
                self._end_hand_scroll()
            else:
                self._update_cursor()
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        # 模态框/窗口失活/焦点转移都会吞掉后续 release：统一丢弃进行中交互与空格平移态
        self._space_pan_key_down = False
        self._cancel_active_interaction(commit=False)
        self._update_cursor()
        super().focusOutEvent(event)

    def mousePressEvent(self, event):
        if self.editor_view is not None:
            self.editor_view.force_save_property_panel_edits()

        self.setFocus()

        if (
            getattr(self, "_space_pan_key_down", False)
            and event.button() == Qt.MouseButton.LeftButton
            and not self._has_active_interaction()
        ):
            self._begin_hand_scroll(event, trigger_button=Qt.MouseButton.LeftButton)
            event.accept()
            return

        # 点按命中目标不是贴片（文本框/空白等）时，隐藏贴片选中手柄
        if hasattr(self, "clear_paste_overlay_selection_for_press"):
            self.clear_paste_overlay_selection_for_press(event)

        if (
            self._active_tool == "draw_textbox"
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._start_drawing_textbox(event.pos())
            event.accept()
            return

        if self._active_tool == "clone":
            if event.button() == Qt.MouseButton.RightButton:
                self._set_clone_sample_point(event.pos())
                event.accept()
                return
            if event.button() == Qt.MouseButton.LeftButton:
                self._start_clone_stroke(event.pos())
                event.accept()
                return

        if (
            self._active_tool
            in ["pen", "eraser", "brush", "paint", "paint_erase", "stamp_erase"]
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._start_drawing(event.pos())
            event.accept()
            return

        if event.button() == Qt.MouseButton.MiddleButton:
            self._begin_hand_scroll(event)
        elif event.button() == Qt.MouseButton.RightButton:
            clicked_region_item = self._region_item_at_view_pos(event.pos())
            if clicked_region_item is not None:
                ctrl_pressed = bool(
                    event.modifiers() & Qt.KeyboardModifier.ControlModifier
                )
                if not clicked_region_item.isSelected():
                    if not ctrl_pressed:
                        self.scene.clearSelection()
                    clicked_region_item.setSelected(True)
                event.accept()
                return
            super().mousePressEvent(event)
        elif event.button() == Qt.MouseButton.LeftButton:
            item_at_pos = self.itemAt(event.pos())

            clicked_region_item = self._region_item_at_view_pos(event.pos()) is not None
            self._region_drag_candidate = bool(clicked_region_item)
            self._region_drag_active = False
            self._drag_start_pos = event.pos() if clicked_region_item else None

            if item_at_pos is None or item_at_pos == self._image_item:
                self.blank_canvas_pressed.emit()
                self.selection_manager.start_box_select(self.mapToScene(event.pos()))
                event.accept()
                return

            if clicked_region_item:
                super().mousePressEvent(event)
            else:
                super().mousePressEvent(event)
                ctrl_pressed = bool(
                    event.modifiers() & Qt.KeyboardModifier.ControlModifier
                )
                if not ctrl_pressed:
                    self.scene.clearSelection()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._active_tool == "clone":
            image_pos = self._scene_to_image_point(self.mapToScene(event.pos()))
            self._update_clone_marker(image_pos)
            if self._clone_drawing and bool(
                event.buttons() & Qt.MouseButton.LeftButton
            ):
                self._clone_dab_segment(image_pos)
                event.accept()
                return

        if self.selection_manager.is_box_selecting:
            current_pos = self.mapToScene(event.pos())
            if self.selection_manager.update_box_select(current_pos):
                event.accept()
                return
            return

        if self._is_drawing_textbox:
            self._update_textbox_drawing(event.pos())
            event.accept()
            return

        if self._is_drawing:
            self._update_preview_drawing(event.pos())
        if (
            self._region_drag_candidate
            and not self._region_drag_active
            and self._drag_start_pos is not None
            and bool(event.buttons() & Qt.MouseButton.LeftButton)
        ):
            delta = event.pos() - self._drag_start_pos
            if abs(delta.x()) + abs(delta.y()) >= self._drag_threshold:
                self._region_drag_active = True
                self.region_drag_started.emit()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._hand_scroll_active and event.button() == (
            getattr(self, "_hand_scroll_button", None) or Qt.MouseButton.MiddleButton
        ):
            self._end_hand_scroll(event)
            event.accept()
            return

        if event.button() == Qt.MouseButton.LeftButton:
            # 这三种交互原本各自 accept 并 return，保持该行为
            exclusive = (
                self.selection_manager.is_box_selecting
                or self._is_drawing_textbox
                or self._clone_drawing
            )
            ctrl_pressed = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            self._cancel_active_interaction(commit=True, ctrl_pressed=ctrl_pressed)
            if exclusive:
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def _show_stroke_preview(self) -> QPixmap:
        pixmap = QPixmap(self._image_item.pixmap().size())
        pixmap.fill(Qt.GlobalColor.transparent)
        if self._preview_item is None:
            self._preview_item = self.scene.addPixmap(pixmap)
            self._preview_item.setTransformationMode(
                Qt.TransformationMode.SmoothTransformation
            )
            # 预览应该在蒙版之上、文字之下，避免盖住文本渲染
            self._preview_item.setZValue(12)
            self._scale_mask_item(self._preview_item)
        else:
            self._preview_item.setPixmap(pixmap)
        self._preview_item.setVisible(True)
        return pixmap

    def _start_drawing(self, pos):
        if self._image_item is None:
            return
        mask_shape = self._get_edit_mask_shape()
        if mask_shape is None:
            return
        self._is_drawing = True
        self._current_stroke_size = self._brush_size
        self._current_draw_scene_points = []
        self._current_draw_mask_points = []
        self._current_draw_mask_shape = mask_shape

        scene_point = self.mapToScene(pos)
        self._append_draw_point(scene_point)

        self._show_stroke_preview()
        self._redraw_preview_drawing()

    def _update_preview_drawing(self, pos):
        if not self._is_drawing:
            return
        self._append_draw_point(self.mapToScene(pos))
        self._redraw_preview_drawing()

    def _redraw_preview_drawing(self):
        if self._preview_item is None:
            return

        pixmap = self._preview_item.pixmap()
        pixmap.fill(Qt.GlobalColor.transparent)
        if self._current_draw_scene_points:
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            stroke_size = getattr(self, "_current_stroke_size", None) or self._brush_size

            if self._active_tool == "paint":
                preview_color = QColor(self._brush_color)
                if not preview_color.isValid():
                    preview_color = QColor(255, 0, 0, 200)
                else:
                    preview_color.setAlpha(220)
                preview_pen = QPen(
                    preview_color,
                    stroke_size,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            elif self._active_tool in ("paint_erase", "stamp_erase"):
                preview_pen = QPen(
                    QColor(0, 200, 255, 120),
                    stroke_size,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            elif self._active_tool in ["pen", "brush"]:
                preview_pen = QPen(
                    QColor(255, 0, 0, 128),
                    stroke_size,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            else:
                preview_pen = QPen(
                    QColor(0, 150, 255, 100),
                    stroke_size,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            painter.setPen(preview_pen)

            draw_points = [
                self._scene_to_image_point(point)
                for point in self._current_draw_scene_points
            ]
            if len(draw_points) == 1:
                radius = max(1.0, self._brush_size / 2.0)
                painter.drawEllipse(draw_points[0], radius, radius)
            else:
                for idx in range(1, len(draw_points)):
                    painter.drawLine(draw_points[idx - 1], draw_points[idx])

            painter.end()

        self._preview_item.setPixmap(pixmap)
        self.scene.update()
        self.viewport().update()

    def _get_edit_mask_shape(self):
        # paint / stamp 模式：始终匹配底图像素尺寸
        if self._active_tool in ("paint", "paint_erase", "stamp_erase"):
            if self._image_item is None:
                return None
            pixmap = self._image_item.pixmap()
            return pixmap.height(), pixmap.width()

        current_mask = self.model.get_refined_mask()
        if current_mask is not None:
            mask = np.array(current_mask)
            if mask.ndim == 3:
                mask = mask[:, :, 0]
            if mask.ndim == 2 and mask.size > 0:
                return mask.shape[0], mask.shape[1]
        if self._image_item is None:
            return None
        return self._image_item.pixmap().height(), self._image_item.pixmap().width()

    def _scene_to_image_point(self, scene_point: QPointF) -> QPointF:
        if self._image_item is None:
            return scene_point
        image_point = self._image_item.mapFromScene(scene_point)
        image_w = self._image_item.pixmap().width()
        image_h = self._image_item.pixmap().height()
        if image_w <= 0 or image_h <= 0:
            return QPointF(0.0, 0.0)
        x = min(max(float(image_point.x()), 0.0), float(image_w - 1))
        y = min(max(float(image_point.y()), 0.0), float(image_h - 1))
        return QPointF(x, y)

    def _scene_to_mask_point(self, scene_point: QPointF, mask_shape: tuple[int, int]):
        if self._image_item is None:
            return None
        mask_h, mask_w = mask_shape
        if mask_h <= 0 or mask_w <= 0:
            return None

        image_point = self._scene_to_image_point(scene_point)
        image_w = self._image_item.pixmap().width()
        image_h = self._image_item.pixmap().height()
        if image_w <= 0 or image_h <= 0:
            return None

        x_ratio = float(image_point.x()) / float(max(image_w - 1, 1))
        y_ratio = float(image_point.y()) / float(max(image_h - 1, 1))
        x_mask = int(round(x_ratio * float(max(mask_w - 1, 0))))
        y_mask = int(round(y_ratio * float(max(mask_h - 1, 0))))
        x_mask = min(max(x_mask, 0), mask_w - 1)
        y_mask = min(max(y_mask, 0), mask_h - 1)
        return x_mask, y_mask

    def _append_draw_point(self, scene_point: QPointF):
        if not self._is_drawing or self._current_draw_mask_shape is None:
            return
        self._current_draw_scene_points.append(scene_point)
        mask_point = self._scene_to_mask_point(
            scene_point, self._current_draw_mask_shape
        )
        if mask_point is None:
            return
        if (
            not self._current_draw_mask_points
            or self._current_draw_mask_points[-1] != mask_point
        ):
            self._current_draw_mask_points.append(mask_point)

    def _build_stroke_mask(
        self, points: list[tuple[int, int]], mask_shape: tuple[int, int]
    ) -> np.ndarray:
        mask_h, mask_w = mask_shape
        stroke_mask = np.zeros((mask_h, mask_w), dtype=np.uint8)
        if not points:
            return stroke_mask

        image_w = self._image_item.pixmap().width() if self._image_item else mask_w
        image_h = self._image_item.pixmap().height() if self._image_item else mask_h
        scale_x = float(mask_w) / float(max(image_w, 1))
        scale_y = float(mask_h) / float(max(image_h, 1))
        stroke_brush_size = (
            getattr(self, "_current_stroke_size", None) or self._brush_size
        )
        stroke_size = max(1, int(round(stroke_brush_size * (scale_x + scale_y) * 0.5)))
        radius = max(1, stroke_size // 2)

        if len(points) == 1:
            cv2.circle(
                stroke_mask, points[0], radius, 255, thickness=-1, lineType=cv2.LINE_8
            )
            return stroke_mask

        for idx in range(1, len(points)):
            cv2.line(
                stroke_mask,
                points[idx - 1],
                points[idx],
                255,
                thickness=stroke_size,
                lineType=cv2.LINE_8,
            )
        for point in points:
            cv2.circle(
                stroke_mask, point, radius, 255, thickness=-1, lineType=cv2.LINE_8
            )
        return stroke_mask

    def _commit_drawing(self):
        if not self._current_draw_mask_points or self._current_draw_mask_shape is None:
            return

        if self._active_tool in ("paint", "paint_erase", "stamp_erase"):
            self._commit_paint_overlay_stroke()
            return

        current_mask = self.model.get_refined_mask()
        old_mask_np = (
            normalize_mask_for_shape(current_mask, self._current_draw_mask_shape)
            if current_mask is not None
            else None
        )
        base_mask = normalize_mask_for_shape(
            current_mask, self._current_draw_mask_shape
        )
        stroke_mask = self._build_stroke_mask(
            self._current_draw_mask_points, self._current_draw_mask_shape
        )

        new_mask_np = base_mask.copy()
        if self._active_tool in ("pen", "brush"):
            new_mask_np[stroke_mask > 0] = 255
        elif self._active_tool == "eraser":
            new_mask_np[stroke_mask > 0] = 0
        else:
            return

        mask_changed = (old_mask_np is None and np.any(new_mask_np)) or (
            old_mask_np is not None and not np.array_equal(old_mask_np, new_mask_np)
        )
        if not self.controller:
            return
        repair_mask = stroke_mask if self._active_tool in ("pen", "brush") and np.any(stroke_mask) else None
        if not mask_changed:
            if repair_mask is not None:
                self.model.set_refined_mask(new_mask_np, repair=repair_mask)
            return

        from editor.commands import MaskEditCommand

        command = MaskEditCommand(self.model, old_mask_np, new_mask_np, repair_mask)
        self.controller.execute_command(command)

    def _commit_paint_overlay_stroke(self):
        """Apply the current paint or eraser stroke to its overlay."""
        layer = "stamp" if self._active_tool == "stamp_erase" else "paint"
        try:
            shape = self._current_draw_mask_shape
            stroke_mask = self._build_stroke_mask(self._current_draw_mask_points, shape)
            if not np.any(stroke_mask):
                return

            old_overlay, new_overlay = self._prepare_overlay_pair(shape, layer)
            pixel_mask = stroke_mask > 0
            if self._active_tool == "paint":
                color = QColor(self._brush_color)
                if not color.isValid():
                    color = QColor(255, 0, 0)
                new_overlay[pixel_mask, :3] = color.red(), color.green(), color.blue()
                new_overlay[pixel_mask, 3] = 255
            else:  # paint_erase / stamp_erase
                new_overlay[pixel_mask] = 0
            self._execute_overlay_edit(old_overlay, new_overlay, layer)
        except Exception as e:
            self.logger.error("Paint overlay stroke failed: %s", e, exc_info=True)

    def _prepare_overlay_pair(self, shape: tuple[int, int], layer: str):
        """Return the model's immutable RGBA overlay and a writable copy."""
        h, w = shape
        overlay = (
            self.model.get_stamp_overlay_image()
            if layer == "stamp"
            else self.model.get_paint_overlay_image()
        )
        if overlay is None:
            return None, np.zeros((h, w, 4), dtype=np.uint8)
        old_overlay = np.asarray(overlay)
        if old_overlay.shape != (h, w, 4):
            return None, np.zeros((h, w, 4), dtype=np.uint8)
        return old_overlay, old_overlay.copy()

    def _execute_overlay_edit(
        self,
        old_overlay,
        new_overlay,
        layer: str,
        *,
        skip_empty_initial: bool = False,
    ) -> None:
        if old_overlay is not None and np.array_equal(old_overlay, new_overlay):
            return
        if (
            skip_empty_initial
            and old_overlay is None
            and not np.any(new_overlay[..., 3])
        ):
            return
        if not self.controller:
            return

        from editor.commands import PaintOverlayEditCommand

        self.controller.execute_command(
            PaintOverlayEditCommand(
                model=self.model,
                old_overlay=old_overlay,
                new_overlay=new_overlay,
                layer=layer,
            )
        )

    # ------------------------- 仿制印章 -------------------------

    def _set_clone_sample_point(self, view_pos):
        """右键取样：记录取样点并清空偏移锁（再次落笔时重新锁定相对位移）。"""
        if self._image_item is None:
            return
        self._clone_sample_image_point = self._scene_to_image_point(
            self.mapToScene(view_pos)
        )
        self._clone_offset = None
        self._update_clone_marker(None)

    def _update_clone_marker(self, cursor_image_point):
        """更新取样圈位置：偏移锁定后跟随光标（src = 光标 + offset），否则停在取样点。"""
        if self._clone_sample_image_point is None or self._image_item is None:
            self._clear_clone_marker()
            return
        if self._clone_offset is not None and cursor_image_point is not None:
            center_x = cursor_image_point.x() + self._clone_offset[0]
            center_y = cursor_image_point.y() + self._clone_offset[1]
        else:
            center_x = self._clone_sample_image_point.x()
            center_y = self._clone_sample_image_point.y()

        # 取样圈是场景顶层 item：挂在底图下 Z 值只在父项内部生效，
        # 会被 overlay/mask/preview 图层盖住
        marker = self._clone_marker_item
        marker_alive = marker is not None
        if marker_alive:
            try:
                marker_alive = marker.scene() is self.scene
            except RuntimeError:
                marker_alive = False
        if not marker_alive:
            self._clear_clone_marker()
            marker = QGraphicsEllipseItem()
            pen = QPen(QColor(239, 68, 68, 240), 0)
            pen.setStyle(Qt.PenStyle.DashLine)
            marker.setPen(pen)
            marker.setBrush(Qt.GlobalColor.transparent)
            marker.setZValue(10_000)
            self.scene.addItem(marker)
            self._clone_marker_item = marker

        # 图像像素坐标 → 场景坐标（底图可能带降采样补偿变换）
        radius = max(2.0, self._brush_size / 2.0)
        center_scene = self._image_item.mapToScene(QPointF(center_x, center_y))
        edge_x = self._image_item.mapToScene(QPointF(center_x + radius, center_y))
        edge_y = self._image_item.mapToScene(QPointF(center_x, center_y + radius))
        rx = abs(edge_x.x() - center_scene.x()) or radius
        ry = abs(edge_y.y() - center_scene.y()) or radius
        marker.setRect(center_scene.x() - rx, center_scene.y() - ry, rx * 2, ry * 2)

    def _clear_clone_marker(self):
        if self._clone_marker_item is not None:
            try:
                scene = self._clone_marker_item.scene()
                if scene is not None:
                    scene.removeItem(self._clone_marker_item)
            except RuntimeError:
                pass
            self._clone_marker_item = None

    def _start_clone_stroke(self, view_pos):
        """左键按下：偏移未锁定时用（取样点 - 落笔点）锁定；随后逐点实时盖印。"""
        if self._clone_sample_image_point is None or self._image_item is None:
            return
        pos = self._scene_to_image_point(self.mapToScene(view_pos))
        if self._clone_offset is None:
            self._clone_offset = (
                int(round(self._clone_sample_image_point.x() - pos.x())),
                int(round(self._clone_sample_image_point.y() - pos.y())),
            )

        pixmap = self._image_item.pixmap()
        h, w = pixmap.height(), pixmap.width()
        if h <= 0 or w <= 0:
            return
        old_overlay, working = self._prepare_overlay_pair((h, w), "stamp")
        composite = self._build_clone_composite_rgb((h, w), working)
        if composite is None:
            return
        self._clone_old_overlay = old_overlay
        self._clone_working_overlay = working
        self._clone_composite = composite
        self._clone_last_dab = None
        self._clone_drawing = True

        # 与其它绘制工具共用预览 item，自维护一张持久 pixmap 做增量盖印；
        # 印章层处于隐藏状态时不显示拖拽预览，避免松手后整笔"突然消失"的违和感
        stamp_visible = bool(self.overlay_layers.stamp_overlay.layer_visible)
        self._clone_preview_pixmap = self._show_stroke_preview()
        if self._preview_item is not None and not stamp_visible:
            self._preview_item.setVisible(False)
        self._clone_dab_segment(pos)

    def _build_clone_composite_rgb(self, shape: tuple[int, int], working_overlay):
        """按当前双底图层和用户透明度构造仿制印章的可见取样源。"""
        if self._image_item is None:
            return None
        layers = self.model.get_display_layers()
        if layers is None or layers.identity != self.model.get_document_identity():
            return None

        h, w = shape

        def _rgb(image):
            array = image_like_to_rgb_array(image, copy=False)
            if array is None:
                return None
            if array.shape[:2] != (h, w):
                array = cv2.resize(array, (w, h), interpolation=cv2.INTER_LINEAR)
            return array

        inpaint_rgb = _rgb(layers.inpaint_display_image)
        source_rgb = _rgb(layers.source_image)
        if inpaint_rgb is None or source_rgb is None:
            return None

        source_opacity = max(0.0, min(1.0, float(layers.source_opacity)))
        if source_opacity <= 0.0 or layers.source_image is layers.inpaint_display_image:
            composite = inpaint_rgb.astype(np.float32)
        elif source_opacity >= 1.0:
            composite = source_rgb.astype(np.float32)
        else:
            composite = (
                inpaint_rgb.astype(np.float32) * (1.0 - source_opacity)
                + source_rgb.astype(np.float32) * source_opacity
            )

        for overlay in (self.model.get_paint_overlay_image(), working_overlay):
            if overlay is None:
                continue
            array = np.asarray(overlay)
            if array.ndim != 3 or array.shape[2] != 4 or array.shape[:2] != (h, w):
                continue
            alpha = array[..., 3:4].astype(np.float32) / 255.0
            composite = (
                composite * (1.0 - alpha) + array[..., :3].astype(np.float32) * alpha
            )
        return np.clip(composite, 0, 255).astype(np.uint8)

    def _clone_dab_segment(self, image_pos):
        """从上一个 dab 点插值到当前点，逐点盖印，并增量刷新预览。"""
        if not self._clone_drawing or self._clone_composite is None:
            return
        px, py = float(image_pos.x()), float(image_pos.y())
        points = []
        last = self._clone_last_dab
        if last is None:
            points.append((px, py))
        else:
            dist = ((px - last[0]) ** 2 + (py - last[1]) ** 2) ** 0.5
            spacing = max(1.0, self._brush_size / 4.0)
            steps = max(1, int(dist / spacing))
            for i in range(1, steps + 1):
                t = i / steps
                points.append(
                    (last[0] + (px - last[0]) * t, last[1] + (py - last[1]) * t)
                )
        self._clone_last_dab = (px, py)

        dirty = []
        for x, y in points:
            rect = self._clone_dab(x, y)
            if rect is not None:
                dirty.append(rect)
        if dirty:
            self._refresh_clone_preview(dirty)

    def _clone_dab(self, px: float, py: float):
        """单次盖印：硬边像素圆，从合成源按锁定偏移取样写入工作层与合成源。"""
        working = self._clone_working_overlay
        composite = self._clone_composite
        if working is None or composite is None or self._clone_offset is None:
            return None
        h, w = composite.shape[:2]
        r = max(0.5, self._brush_size / 2.0)
        # 像素格子对齐（同参考实现），保证印章边缘不随移动方向变化
        snap_x = float(np.floor(px)) + 0.5
        snap_y = float(np.floor(py)) + 0.5
        left = int(np.floor(snap_x - r))
        top = int(np.floor(snap_y - r))
        right = int(np.ceil(snap_x + r))
        bottom = int(np.ceil(snap_y + r))

        ox, oy = self._clone_offset  # src = dest + offset
        # 目标窗口与取样窗口同时裁进图像边界
        x0 = max(left, 0, -ox)
        y0 = max(top, 0, -oy)
        x1 = min(right, w, w - ox)
        y1 = min(bottom, h, h - oy)
        if x0 >= x1 or y0 >= y1:
            return None

        yy, xx = np.ogrid[y0:y1, x0:x1]
        mask = ((xx + 0.5) - snap_x) ** 2 + ((yy + 0.5) - snap_y) ** 2 <= r * r
        if not np.any(mask):
            # 1 像素单点保底
            cx, cy = int(np.floor(px)), int(np.floor(py))
            if not (x0 <= cx < x1 and y0 <= cy < y1):
                return None
            mask = np.zeros((y1 - y0, x1 - x0), dtype=bool)
            mask[cy - y0, cx - x0] = True

        src_patch = composite[y0 + oy : y1 + oy, x0 + ox : x1 + ox].copy()
        dest_work = working[y0:y1, x0:x1]
        dest_work[mask, :3] = src_patch[mask]
        dest_work[mask, 3] = 255
        composite[y0:y1, x0:x1][mask] = src_patch[mask]
        return (x0, y0, x1, y1)

    def _refresh_clone_preview(self, dirty_rects):
        """把工作层的脏区增量画进预览 pixmap 并提交显示。"""
        if self._preview_item is None or self._clone_preview_pixmap is None:
            return
        working = self._clone_working_overlay
        if working is None:
            return
        painter = QPainter(self._clone_preview_pixmap)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        for x0, y0, x1, y1 in dirty_rects:
            patch = np.ascontiguousarray(working[y0:y1, x0:x1])
            patch_h, patch_w = patch.shape[:2]
            patch_image = QImage(
                patch.data, patch_w, patch_h, patch_w * 4, QImage.Format.Format_RGBA8888
            )
            painter.drawImage(x0, y0, patch_image)
        painter.end()
        self._preview_item.setPixmap(self._clone_preview_pixmap)
        self.scene.update()
        self.viewport().update()

    def _commit_clone_stroke(self):
        """Commit one clone stroke to the stamp overlay."""
        try:
            new_overlay = self._clone_working_overlay
            if new_overlay is None:
                return
            self._execute_overlay_edit(
                self._clone_old_overlay,
                new_overlay,
                "stamp",
                skip_empty_initial=True,
            )
        except Exception as e:
            self.logger.error("Clone stamp stroke failed: %s", e, exc_info=True)

    def _end_stroke(self, commit: bool) -> None:
        """Commit or discard a stroke, then release all shared preview state."""
        was_clone_drawing = bool(self._clone_drawing)
        try:
            if commit:
                if self._clone_drawing:
                    self._commit_clone_stroke()
                if self._is_drawing:
                    self._commit_drawing()
        finally:
            self._is_drawing = False
            self._current_stroke_size = None
            self._current_draw_scene_points = []
            self._current_draw_mask_points = []
            self._current_draw_mask_shape = None
            self._clone_drawing = False
            self._clone_old_overlay = None
            self._clone_working_overlay = None
            self._clone_composite = None
            self._clone_last_dab = None
            self._clone_preview_pixmap = None
            self._clear_preview()
            if was_clone_drawing:
                self._clone_offset = None
                if (
                    self._active_tool == "clone"
                    and self._clone_sample_image_point is not None
                ):
                    self._update_clone_marker(None)

    def _clear_preview(self):
        """移除预览 item 并置 None，与两个创建路径（懒创建）保持对称。

        注意不能 pixmap().fill()：QPixmap 隐式共享，fill 的是取出的副本，
        item 上的真像素不变，下次 setVisible(True) 时旧笔迹会整条闪回。
        """
        if self._preview_item is None:
            return
        try:
            if self._preview_item.scene() is not None:
                self.scene.removeItem(self._preview_item)
        except RuntimeError:
            pass
        self._preview_item = None
        self.scene.update()
        self.viewport().update()

    @staticmethod
    def _is_eraser_tool(tool: str) -> bool:
        """判断工具是否属于橡皮擦类型。"""
        return tool in ("eraser", "paint_erase", "stamp_erase")

    @pyqtSlot(str)
    def _on_active_tool_changed(self, tool: str):
        if tool == self._active_tool:
            return
        # 先按旧工具语义提交进行中的笔画/框选，再切换 _active_tool，
        # 绝不能让旧笔画落进新工具的提交分支
        self._cancel_active_interaction(commit=True, allow_tool_switch=False)
        self._active_tool = tool
        if tool != "clone":
            self._clone_sample_image_point = None
            self._clone_offset = None
            self._clear_clone_marker()
        if hasattr(self, "model") and self.model is not None:
            if self._is_eraser_tool(tool):
                self._brush_size = self.model.get_eraser_size()
            else:
                self._brush_size = self.model.get_brush_size()
        self._update_cursor()
        self.viewport().update()

    @pyqtSlot(int)
    def _on_brush_size_changed(self, size: int):
        """当画笔尺寸改变时，若当前处于画笔类工具，确保画布采用当前活动工具组的尺寸。"""
        if not self._is_eraser_tool(self._active_tool):
            if hasattr(self, "model") and self.model is not None:
                self._brush_size = self.model.get_brush_size()
            else:
                self._brush_size = size
            self._update_cursor()
            if (
                self._active_tool == "clone"
                and self._clone_sample_image_point is not None
            ):
                cursor_image_point = None
                if self._clone_offset is not None and self._image_item is not None:
                    vp = self.viewport()
                    if vp is not None:
                        cursor_image_point = self._scene_to_image_point(
                            self.mapToScene(vp.mapFromGlobal(QCursor.pos()))
                        )
                self._update_clone_marker(cursor_image_point)

    @pyqtSlot(int)
    def _on_eraser_size_changed(self, size: int):
        """当橡皮擦尺寸改变时，若当前处于橡皮擦工具，确保画布采用当前活动工具组的尺寸。"""
        if self._is_eraser_tool(self._active_tool):
            if hasattr(self, "model") and self.model is not None:
                self._brush_size = self.model.get_eraser_size()
            else:
                self._brush_size = size
            self._update_cursor()

    @pyqtSlot(str)
    def _on_brush_color_changed(self, color: str):
        self._brush_color = color or "#ffffff"
        # 只有当前是 paint 工具时刷新光标
        if self._active_tool == "paint":
            self._update_cursor()

    def _update_cursor(self):
        if getattr(self, "_hand_scroll_active", False):
            cursor = QCursor(Qt.CursorShape.ClosedHandCursor)
            self.setCursor(cursor)
            self.viewport().setCursor(cursor)
            return
        if getattr(self, "_space_pan_key_down", False):
            cursor = QCursor(Qt.CursorShape.OpenHandCursor)
            self.setCursor(cursor)
            self.viewport().setCursor(cursor)
            return
        if self._active_tool in [
            "pen",
            "eraser",
            "brush",
            "paint",
            "paint_erase",
            "clone",
            "stamp_erase",
        ]:
            size = max(10, int(self._brush_size * self.transform().m11()))
            cursor_size = size + 6
            pixmap = QPixmap(cursor_size, cursor_size)
            pixmap.fill(Qt.GlobalColor.transparent)

            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            center = cursor_size // 2
            radius = size // 2

            painter.setPen(QPen(Qt.GlobalColor.black, 2))
            painter.setBrush(Qt.GlobalColor.transparent)
            painter.drawEllipse(
                center - radius, center - radius, radius * 2, radius * 2
            )

            if self._active_tool == "paint":
                inner_color = QColor(self._brush_color)
                if not inner_color.isValid():
                    inner_color = QColor(255, 0, 0)
            elif self._active_tool == "clone":
                inner_color = QColor(0, 200, 120)
            elif self._active_tool in ["pen", "brush"]:
                inner_color = QColor(Qt.GlobalColor.red)
            elif self._active_tool in ("paint_erase", "stamp_erase"):
                inner_color = QColor(0, 200, 255)
            else:
                inner_color = QColor(Qt.GlobalColor.blue)
            painter.setPen(QPen(inner_color, 1))
            painter.drawEllipse(
                center - radius + 1,
                center - radius + 1,
                (radius - 1) * 2,
                (radius - 1) * 2,
            )
            painter.end()

            cursor = QCursor(pixmap, center, center)
            self.setCursor(cursor)
            self.viewport().setCursor(cursor)
        elif self._active_tool == "draw_textbox":
            cursor = QCursor(Qt.CursorShape.CrossCursor)
            self.setCursor(cursor)
            self.viewport().setCursor(cursor)
        else:
            self.unsetCursor()
            self.viewport().unsetCursor()

    def enterEvent(self, event):
        self._update_cursor()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.unsetCursor()
        self.viewport().unsetCursor()
        super().leaveEvent(event)

    @pyqtSlot()
    def zoom_in(self):
        self._apply_zoom(1.15)

    @pyqtSlot()
    def zoom_out(self):
        self._apply_zoom(1 / 1.15)

    def fit_to_width_top(self):
        """长条漫模式适配：按视口宽度缩放并定位到图片顶部。"""
        if self._image_item is None:
            return
        img_rect = self._image_item.sceneBoundingRect()
        vp = self.viewport()
        vp_w = vp.width() if vp is not None else 0
        vp_h = vp.height() if vp is not None else 0
        if (
            not img_rect.isValid()
            or img_rect.width() <= 0
            or img_rect.height() <= 0
            or vp_w <= 0
            or vp_h <= 0
        ):
            self.fitInView(self._image_item, Qt.AspectRatioMode.KeepAspectRatio)
            self._update_cursor()
            self._emit_view_state_changed()
            return

        # 预留竖向滚动条与左右留白，避免适宽后出现多余横向滚动条
        usable_w = max(1.0, float(vp_w) * 0.92)
        fit_width_scale = usable_w / float(img_rect.width())
        max_auto_scale = min(self.MAX_VIEW_SCALE, 2.0)
        target_scale = min(max(fit_width_scale, self.MIN_VIEW_SCALE), max_auto_scale)

        self.resetTransform()
        self.scale(target_scale, target_scale)

        scaled_h = float(img_rect.height()) * target_scale
        if scaled_h <= float(vp_h):
            target_y = img_rect.center().y()
        else:
            top_pad_scene = min(24.0 / target_scale, float(img_rect.height()) * 0.05)
            target_y = (
                img_rect.top()
                + (float(vp_h) / (2.0 * target_scale))
                - top_pad_scene
            )
        self.centerOn(img_rect.center().x(), target_y)
        self._update_cursor()
        self._emit_view_state_changed()

    @pyqtSlot()
    def fit_to_window(self):
        if self._image_item is None:
            return
        if getattr(self, "_long_strip_mode", False):
            self.fit_to_width_top()
            return
        self.fitInView(self._image_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._update_cursor()
        self._emit_view_state_changed()

    def _populate_context_menu(self, menu, selected_regions) -> None:
        selection_count = len(selected_regions)
        translate = getattr(self.editor_view, "_t", lambda key, **kwargs: key)

        def add_item(text: str, slot):
            action = Action(text, self)
            action.triggered.connect(slot)
            menu.addAction(action)

        if selection_count > 0:
            add_item(
                f"🔍 {translate('OCR Selected Regions')}", self._ocr_selected_regions
            )
            add_item(
                f"🌐 {translate('Translate Selected Regions')}",
                self._translate_selected_regions,
            )
            menu.addSeparator()

            add_item(
                f"🧽 {translate('Erase Text in Region')}",
                self._erase_text_in_selected_regions,
            )
            add_item(
                f"🖌️ {translate('Mask Whole Region Box')}",
                self._mask_selected_region_boxes,
            )
            menu.addSeparator()

            add_item(f"📋 {translate('Copy Region')}", self._copy_selected_region)
            if selection_count == 1:
                add_item(f"🎨 {translate('Paste Style')}", self._paste_region_style)

            has_rect, has_perspective = self.get_selected_perspective_state()
            if has_rect or has_perspective:
                menu.addSeparator()
                if has_rect:
                    add_item(
                        f"📐 {translate('Convert Text Box to Perspective')}",
                        self._convert_selected_to_perspective,
                    )
                if has_perspective:
                    add_item(
                        f"⬜ {translate('Reset Text Box to Rectangle')}",
                        self._reset_selected_to_rect,
                    )

            menu.addSeparator()

            add_item(
                f"🗑️ {translate('Delete Selected Regions', count=selection_count)}",
                self._delete_selected_regions,
            )
        else:
            add_item(f"➕ {translate('Add Text Box')}", self._add_text_box)
            add_item(f"📋 {translate('Paste Region')}", self._paste_region)
            menu.addSeparator()
            add_item(f"🔄 {translate('Refresh View')}", self._refresh_view)

    def contextMenuEvent(self, event):
        # 仿制印章模式下右键用于取样，完全屏蔽右键菜单
        if self._active_tool == "clone":
            event.accept()
            return
        # menu.exec 会抓走鼠标，进行中交互的 release 必然丢失：先统一丢弃
        self._cancel_active_interaction(commit=False)
        selected_regions = self.model.get_selection()
        menu = RoundMenu(parent=self)
        self._populate_context_menu(menu, selected_regions)
        menu.exec(event.globalPos())

    @staticmethod
    def _region_has_text_or_translation(region_data) -> bool:
        """判断文本框是否已有原文或可渲染译文（区分仅检测/空白框与已识别/已翻译框）。"""
        if not isinstance(region_data, dict):
            return False
        text = region_data.get("text")
        if isinstance(text, str) and text.strip():
            return True
        texts = region_data.get("texts")
        if isinstance(texts, (list, tuple)):
            for part in texts:
                if isinstance(part, str) and part.strip():
                    return True
        return region_has_translation(region_data)

    def _get_item_region_data(self, item):
        region_index = getattr(item, "region_index", None)
        model = getattr(self, "model", None)
        if model is not None and isinstance(region_index, int):
            get_region = getattr(model, "get_region_by_index", None)
            if callable(get_region):
                region_data = get_region(region_index)
                if isinstance(region_data, dict):
                    return region_data
        return getattr(item, "region_data", None)

    def _convert_selected_to_perspective(self):
        commit_edits = getattr(self.controller, "commit_pending_edits", None)
        if callable(commit_edits):
            commit_edits()
        candidates = []
        for item in getattr(self, "_region_items", ()):
            if item is None:
                continue
            try:
                if (
                    item.scene() is not None
                    and item.isSelected()
                    and not item.is_perspective()
                    and getattr(getattr(item, "geo", None), "white_frame_local", None)
                    is not None
                ):
                    candidates.append(
                        (
                            getattr(item, "region_index", None),
                            item,
                            self._get_item_region_data(item),
                        )
                    )
            except RuntimeError:
                continue

        if not self.convert_selected_to_perspective():
            return

        has_unrecognized_box = False
        current_items = getattr(self, "_region_items", ())
        for region_index, orig_item, orig_data in candidates:
            live_item = orig_item
            if (
                isinstance(region_index, int)
                and 0 <= region_index < len(current_items)
                and current_items[region_index] is not None
            ):
                live_item = current_items[region_index]
            try:
                if live_item.scene() is not None and live_item.is_perspective():
                    region_data = self._get_item_region_data(live_item)
                    if region_data is None:
                        region_data = orig_data
                    if not self._region_has_text_or_translation(region_data):
                        has_unrecognized_box = True
                        break
            except RuntimeError:
                continue

        translate = getattr(self.editor_view, "_t", lambda key, **kwargs: key)
        get_toast = getattr(self.controller, "get_toast_manager", None)
        toast_manager = get_toast() if callable(get_toast) else None
        if toast_manager is not None:
            if has_unrecognized_box:
                show_warn = (
                    getattr(toast_manager, "show_warning", None)
                    or toast_manager.show_info
                )
                show_warn(
                    translate(
                        "Perspective warp is recommended after OCR/translation; distorting corners early may hurt OCR (right-click to reset to rectangle)"
                    ),
                    4500,
                )
            else:
                toast_manager.show_info(
                    translate(
                        "Perspective warp active: drag the 4 diamond corners freely; right-click to reset to rectangle"
                    ),
                    2800,
                )

    def _reset_selected_to_rect(self):
        self.reset_selected_to_rect()

    def _ocr_selected_regions(self):
        selected_regions = self.model.get_selection()
        if self.controller and selected_regions:
            self.controller.ocr_regions(selected_regions)

    def _translate_selected_regions(self):
        selected_regions = self.model.get_selection()
        if self.controller and selected_regions:
            self.controller.translate_regions(selected_regions)

    def _copy_selected_region(self):
        selected_regions = self.model.get_selection()
        if selected_regions and self.controller:
            self.controller.copy_regions(selected_regions)

    def _erase_text_in_selected_regions(self):
        selected_regions = self.model.get_selection()
        if selected_regions and self.controller:
            self.controller.erase_text_in_regions(selected_regions)

    def _mask_selected_region_boxes(self):
        selected_regions = self.model.get_selection()
        if selected_regions and self.controller:
            self.controller.mask_whole_regions(selected_regions)

    def _paste_region_style(self):
        selected_regions = self.model.get_selection()
        if len(selected_regions) == 1 and self.controller:
            self.controller.paste_region_style(selected_regions[0])

    def _delete_selected_regions(self):
        if self.controller:
            self.controller.delete_regions(self.model.get_selection())

    def _add_text_box(self):
        if self.controller:
            self.controller.enter_drawing_mode()

    def _paste_region(self):
        if self.controller and self._image_item:
            mouse_pos_scene = self.mapToScene(self.mapFromGlobal(QCursor.pos()))
            mouse_pos_image = self._image_item.mapFromScene(mouse_pos_scene)
            self.controller.paste_region(mouse_pos_image)

    def _refresh_view(self):
        self.scene.update()
        self.update()

    def _start_drawing_textbox(self, pos):
        if self._image_item is None:
            return

        self._is_drawing_textbox = True
        self._textbox_start_pos = self.mapToScene(pos)

        if self._textbox_preview_item is None:
            pen = QPen(QColor(255, 0, 0, 200))
            pen.setWidth(2)
            pen.setStyle(Qt.PenStyle.DashLine)
            brush = QColor(255, 0, 0, 50)
            self._textbox_preview_item = self.scene.addRect(0, 0, 0, 0, pen, brush)
            self._textbox_preview_item.setZValue(200)

        self._textbox_preview_item.setRect(0, 0, 0, 0)
        self._textbox_preview_item.setVisible(True)

    def _update_textbox_drawing(self, pos):
        if not self._is_drawing_textbox or self._textbox_start_pos is None:
            return

        current_pos = self.mapToScene(pos)
        x1, y1 = self._textbox_start_pos.x(), self._textbox_start_pos.y()
        x2, y2 = current_pos.x(), current_pos.y()
        left = min(x1, x2)
        top = min(y1, y2)
        width = abs(x2 - x1)
        height = abs(y2 - y1)

        if self._textbox_preview_item:
            self._textbox_preview_item.setRect(left, top, width, height)

    def _abort_textbox_drawing(self):
        """丢弃进行中的文本框绘制：清状态 + 隐藏预览矩形。"""
        self._is_drawing_textbox = False
        self._textbox_start_pos = None
        if self._textbox_preview_item is not None:
            self._textbox_preview_item.setVisible(False)
            self._textbox_preview_item.setRect(0, 0, 0, 0)

    def _finish_textbox_drawing(self, switch_to_select: bool = True):
        if not self._is_drawing_textbox or self._textbox_start_pos is None:
            return

        rect = self._textbox_preview_item.rect() if self._textbox_preview_item else None
        self._abort_textbox_drawing()

        min_size = 20
        if rect is None or rect.width() < min_size or rect.height() < min_size:
            return

        self._create_new_text_region(rect)
        if switch_to_select:
            self.model.set_active_tool("select")

    def _create_new_text_region(self, rect):
        if not self._image_item:
            return

        image_transform = self._image_item.transform()
        try:
            inverse_transform = image_transform.inverted()[0]

            template_angle = 0
            if self.controller:
                selected_regions = self.model.get_selection()
                if selected_regions:
                    template_region = self.model.get_region_by_index(
                        selected_regions[-1]
                    )
                    if template_region:
                        template_angle = template_region.get("angle", 0)

            rect_center_x = (rect.left() + rect.right()) / 2
            rect_center_y = (rect.top() + rect.bottom()) / 2
            rect_width = rect.right() - rect.left()
            rect_height = rect.bottom() - rect.top()

            half_width = rect_width / 2
            half_height = rect_height / 2
            unrotated_relative_points = [
                (-half_width, -half_height),
                (half_width, -half_height),
                (half_width, half_height),
                (-half_width, half_height),
            ]
            relative_points = list(unrotated_relative_points)

            if template_angle != 0:
                import math

                cos_a = math.cos(math.radians(template_angle))
                sin_a = math.sin(math.radians(template_angle))
                rotated_points = []
                for x, y in relative_points:
                    new_x = x * cos_a - y * sin_a
                    new_y = x * sin_a + y * cos_a
                    rotated_points.append((new_x, new_y))
                relative_points = rotated_points

            scene_points = [
                QPointF(rect_center_x + x, rect_center_y + y)
                for x, y in relative_points
            ]
            image_points = []
            for point in scene_points:
                image_point = inverse_transform.map(point)
                image_points.append([image_point.x(), image_point.y()])

            if template_angle != 0:
                unrotated_image_points = []
                for x, y in unrotated_relative_points:
                    img_pt = inverse_transform.map(
                        QPointF(rect_center_x + x, rect_center_y + y)
                    )
                    unrotated_image_points.append([img_pt.x(), img_pt.y()])
            else:
                unrotated_image_points = image_points

            center_scene = QPointF(rect_center_x, rect_center_y)
            center_image = inverse_transform.map(center_scene)
            cx, cy = center_image.x(), center_image.y()

            xs = [p[0] for p in image_points]
            ys = [p[1] for p in image_points]
            # white_frame_rect_local 存的是「未旋转的局部矩形」：显示和整框涂抹
            # 都会再按 angle 旋转一次。这里若写旋转后四角的外接框，90° 模板下
            # 80×40 的框会被存成 40×80，再转一次变成 80×40，与用户刚画的框、
            # 与下面写入 lines 的多边形都不一致。
            local_rect = local_rect_from_quad(image_points)
            if local_rect is None:
                local_rect = [
                    min(xs) - cx,
                    min(ys) - cy,
                    max(xs) - cx,
                    max(ys) - cy,
                ]
            white_frame_rect_local = local_rect
            box_w = max(xs) - min(xs)
            box_h = max(ys) - min(ys)
            inferred_direction = "vertical" if box_h > box_w else "horizontal"

            template_data = {}
            if self.controller:
                selected_regions = self.model.get_selection()
                if selected_regions:
                    template_region = self.model.get_region_by_index(
                        selected_regions[-1]
                    )
                    if template_region:
                        template_data = {
                            "font_family": template_region.get("font_family", "Arial"),
                            "font_size": template_region.get("font_size", 24),
                            "font_color": template_region.get("font_color", "#000000"),
                            "bg_colors": template_region.get(
                                "bg_colors",
                                template_region.get("bg_color", [255, 255, 255]),
                            ),
                            "alignment": template_region.get("alignment", "center"),
                            "direction": template_region.get("direction", "auto"),
                            "angle": template_region.get("angle", 0),
                            "letter_spacing": template_region.get(
                                "letter_spacing", 1.0
                            ),
                        }

            config = get_config_service().get_config()
            # 新建文本框的字体和对齐方式应与排版设置保持一致。
            # font_family 为空时交给渲染器使用其默认字体。
            default_font_family = getattr(config.render, "font_family", "") or ""
            default_alignment = getattr(config.render, "alignment", "auto") or "auto"
            default_line_spacing = (
                config.render.line_spacing
                if hasattr(config.render, "line_spacing")
                else 1.0
            )
            default_letter_spacing = (
                config.render.letter_spacing
                if hasattr(config.render, "letter_spacing")
                else 1.0
            )
            default_stroke_width = (
                config.render.stroke_width
                if hasattr(config.render, "stroke_width")
                else 0.07
            )
            if default_line_spacing is None:
                default_line_spacing = 1.0
            if default_letter_spacing is None:
                default_letter_spacing = 1.0
            if default_stroke_width is None:
                default_stroke_width = 0.07

            new_region_data = {
                "text": "",
                "texts": [""],
                "translation": "",
                "translation_raw": "",
                "polygons": [unrotated_image_points],
                "lines": [unrotated_image_points],
                "white_frame_rect_local": white_frame_rect_local,
                "has_custom_white_frame": True,
                "center": [cx, cy],
                "font_family": default_font_family,
                "font_size": template_data.get("font_size", 24),
                "font_color": template_data.get("font_color", "#000000"),
                "bg_colors": template_data.get("bg_colors", [255, 255, 255]),
                "alignment": default_alignment,
                "direction": inferred_direction,
                "angle": template_data.get("angle", 0),
                "line_spacing": default_line_spacing,
                "letter_spacing": template_data.get(
                    "letter_spacing", default_letter_spacing
                ),
                "stroke_width": default_stroke_width,
            }

            if self.controller:
                from editor.commands import AddRegionCommand

                self._clear_pending_geometry_edits()
                command = AddRegionCommand(
                    model=self.model,
                    region_data=new_region_data,
                    description="Add New Text Box",
                )
                self.controller.execute_command(command)
                new_index = len(self.model.get_regions()) - 1
                self.model.set_selection([new_index])
                self.viewport().update()
                self.scene.update()

        except Exception as e:
            self.logger.error("Failed to create text region: %s", e, exc_info=True)
