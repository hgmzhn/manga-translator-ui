from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

import numpy as np
import torch

from editor.commands import MaskEditCommand
from services import get_config_service

from .document_state import normalize_binary_mask
from .image_utils import image_like_to_rgb_array
from .mask_region import build_regions_mask, normalize_mask_for_shape
from .inpaint_state import (
    InpaintArtifact,
    InpaintConfigSnapshot,
    InpaintKey,
    InpaintRequest,
    MaskDelta,
)

if TYPE_CHECKING:
    from .editor_controller import EditorController


@dataclass(frozen=True, slots=True)
class _InpaintFailure:
    key: InpaintKey
    error: str = ""


@dataclass(frozen=True, slots=True)
class _InpaintCancelled:
    key: InpaintKey


class EditorControllerInpaintService:
    """蒙版与 inpaint 流程；可变请求状态只存放在 EditorSession。"""

    _CROP_PADDING = 50
    _FULL_INPAINT_CROP_AREA_RATIO = 0.75
    _PROGRESS_TOAST_DELAY_MS = 400

    def __init__(self, controller: "EditorController"):
        self.controller = controller
        self._inpaint_toast: Any = None
        self._inpaint_toast_key: Optional[InpaintKey] = None
        self._inpaint_toast_timer: Any = None

    @property
    def logger(self):
        return self.controller.logger

    @property
    def model(self):
        return self.controller.model

    @property
    def async_service(self):
        return self.controller.async_service

    @staticmethod
    def normalize_binary_mask(mask: Optional[np.ndarray]) -> Optional[np.ndarray]:
        return normalize_binary_mask(mask)

    def _current_mask(self) -> Optional[np.ndarray]:
        return self.normalize_binary_mask(self.model.get_effective_mask())

    def _get_base_image_array(self, key: InpaintKey) -> Optional[np.ndarray]:
        identity = self.model.get_document_identity()
        if identity is None or identity[0] != key.document_id:
            return None
        source_rgb = self.model.get_source_rgb()
        if (
            not isinstance(source_rgb, np.ndarray)
            or source_rgb.ndim != 3
            or source_rgb.shape[2] != 3
            or source_rgb.dtype != np.uint8
        ):
            return None
        return source_rgb

    def _snapshot_inpaint_config(self) -> InpaintConfigSnapshot:
        config = get_config_service().get_config()
        inpainter = config.inpainter
        device = "cuda" if config.cli.use_gpu and torch.cuda.is_available() else "cpu"
        inpainter_val = getattr(inpainter, "inpainter", "lama_large")
        if hasattr(inpainter_val, "value"):
            inpainter_str = str(inpainter_val.value)
        else:
            inpainter_str = str(inpainter_val)
        raw_flux_steps = getattr(inpainter, "flux2_klein_steps", 20)
        flux2_klein_steps = max(
            1, min(100, int(20 if raw_flux_steps is None else raw_flux_steps))
        )
        return InpaintConfigSnapshot(
            inpainter=inpainter_str,
            inpainting_precision=str(inpainter.inpainting_precision),
            force_use_torch_inpainting=bool(inpainter.force_use_torch_inpainting),
            inpainting_size=int(inpainter.inpainting_size),
            device=device,
            blur_radius=int(getattr(inpainter, "blur_radius", 0) or 0),
            flux2_klein_steps=flux2_klein_steps,
        )

    def build_inpaint_request(self, mask, delta: MaskDelta) -> Optional[InpaintRequest]:
        key = self.model.get_inpaint_key()
        supplied_mask = self.normalize_binary_mask(mask)
        current_mask = self._current_mask()
        if (
            supplied_mask is None
            or current_mask is None
            or supplied_mask.shape != current_mask.shape
            or not np.array_equal(supplied_mask, current_mask)
            or not np.any(current_mask)
            or not isinstance(delta, MaskDelta)
            or delta.mask_revision != key.mask_revision
            or delta.added.shape != current_mask.shape
            or delta.removed.shape != current_mask.shape
            or (not np.any(delta.added) and not np.any(delta.removed))
        ):
            return None

        image = self._get_base_image_array(key)
        if image is None or key != self.model.get_inpaint_key():
            return None
        if (
            image.shape[0] != current_mask.shape[0]
            or image.shape[1] != current_mask.shape[1]
        ):
            # 图片与蒙版不同坐标空间时，增量裁剪会切错区域、全页修复会喂错尺寸。
            # 与其发出坏请求，不如拒绝并留下日志。
            self.logger.warning(
                "Inpaint skipped: mask shape %s does not match image %s.",
                current_mask.shape,
                image.shape[:2],
            )
            return None
        previous = self.model.get_committed_inpaint_artifact()
        if previous is not None and previous.key.document_id != key.document_id:
            previous = None
        effective_delta = delta
        if previous is not None and previous.mask.shape == current_mask.shape:
            added = np.where((current_mask > 0) & (previous.mask == 0), 255, 0).astype(
                np.uint8
            )
            effective_delta = MaskDelta(
                added=np.maximum(added, delta.added),
                removed=np.where(
                    (previous.mask > 0) & (current_mask == 0), 255, 0
                ).astype(np.uint8),
                mask_revision=key.mask_revision,
            )
            if not np.any(effective_delta.added) and not np.any(
                effective_delta.removed
            ):
                return None
        return InpaintRequest(
            key=key,
            image=image,
            mask=current_mask,
            delta=effective_delta,
            previous_artifact=previous,
            config=self._snapshot_inpaint_config(),
        )

    def build_full_inpaint_request(self, mask) -> Optional[InpaintRequest]:
        """Snapshot a full repair that can outlive the active document."""
        key = self.model.get_inpaint_key()
        supplied_mask = self.normalize_binary_mask(mask)
        current_mask = self._current_mask()
        if (
            supplied_mask is None
            or current_mask is None
            or supplied_mask.shape != current_mask.shape
            or not np.array_equal(supplied_mask, current_mask)
            or not np.any(current_mask)
        ):
            return None
        image = self._get_base_image_array(key)
        if image is None or key != self.model.get_inpaint_key():
            return None
        return InpaintRequest(
            key=key,
            image=image,
            mask=current_mask,
            delta=MaskDelta(
                added=current_mask,
                removed=np.zeros_like(current_mask),
                mask_revision=key.mask_revision,
            ),
            previous_artifact=None,
            config=self._snapshot_inpaint_config(),
        )

    def _get_toast_manager(self):
        getter = getattr(self.controller, "get_toast_manager", None)
        return getter() if callable(getter) else None

    def clear_inpaint_feedback(self) -> None:
        """取消延迟进度提示并关闭当前“正在修复...”提示。"""
        self._inpaint_toast_key = None
        timer = self._inpaint_toast_timer
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        toast = self._inpaint_toast
        self._inpaint_toast = None
        if toast is not None:
            try:
                toast.close()
            except Exception:
                pass

    def _schedule_inpaint_progress_toast(self, key: InpaintKey) -> None:
        toast_manager = self._get_toast_manager()
        if toast_manager is None:
            self.clear_inpaint_feedback()
            return

        self._inpaint_toast_key = key
        toast = self._inpaint_toast
        if toast is not None:
            try:
                if getattr(toast, "isVisible", lambda: True)():
                    if self._inpaint_toast_timer is not None:
                        self._inpaint_toast_timer.stop()
                    return
            except Exception:
                pass
            self._inpaint_toast = None

        from PyQt6.QtCore import QCoreApplication, QObject, QTimer

        if QCoreApplication.instance() is None:
            return
        timer = self._inpaint_toast_timer
        if timer is None:
            parent = self.controller if isinstance(self.controller, QObject) else None
            timer = QTimer(parent)
            timer.setSingleShot(True)
            timer.timeout.connect(self._show_inpaint_progress_toast_if_active)
            self._inpaint_toast_timer = timer
        timer.start(self._PROGRESS_TOAST_DELAY_MS)

    def _show_inpaint_progress_toast_if_active(self) -> None:
        key = self._inpaint_toast_key
        if key is None or self.model.get_inpaint_key() != key:
            self.clear_inpaint_feedback()
            return
        if self.model.get_ready_inpaint_artifact() is not None:
            self.clear_inpaint_feedback()
            return
        if self._inpaint_toast is not None:
            return
        toast_manager = self._get_toast_manager()
        if toast_manager is None:
            self.clear_inpaint_feedback()
            return
        self._inpaint_toast = toast_manager.show_info("正在修复...", duration=0)

    def _show_inpaint_error_toast(self, error: str) -> None:
        toast_manager = self._get_toast_manager()
        if toast_manager is None:
            return
        lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
        detail = lines[0] if lines else ""
        if len(detail) > 120:
            detail = detail[:117] + "..."
        message = f"修复失败：{detail}" if detail else "修复失败"
        toast_manager.show_error(message, 5000)

    def _safe_emit_inpaint_result(self, payload: object) -> None:
        try:
            self.controller._inpaint_result_ready.emit(payload)
        except RuntimeError:
            pass

    def apply_inpaint_result(self, result: object) -> None:
        if isinstance(result, _InpaintCancelled):
            if result.key == self._inpaint_toast_key:
                self.clear_inpaint_feedback()
            return
        if isinstance(result, _InpaintFailure):
            failed_active = self.model.fail_inpaint(result.key)
            if failed_active or result.key == self._inpaint_toast_key:
                self.clear_inpaint_feedback()
            if failed_active:
                self._show_inpaint_error_toast(result.error)
            return
        if not isinstance(result, InpaintArtifact):
            return
        installed = self.model.install_inpaint_artifact(result)
        if installed or result.key == self._inpaint_toast_key:
            self.clear_inpaint_feedback()
        if not installed:
            self.logger.debug(
                "Ignoring stale inpaint result (key %s, current %s)",
                result.key,
                self.model.get_inpaint_key(),
            )

    def _start_inpaint_request(self, mask, delta: MaskDelta) -> None:
        request = self.build_inpaint_request(mask, delta)
        if request is None:
            self.clear_inpaint_feedback()
            return
        future = self.async_service.submit_task(self.async_inpaint(request))
        if not self.model.begin_inpaint(request.key, future):
            self.clear_inpaint_feedback()
            return
        self._schedule_inpaint_progress_toast(request.key)
        future.add_done_callback(
            lambda completed, key=request.key: self._emit_inpaint_result(completed, key)
        )

    def _emit_inpaint_result(self, future, key: InpaintKey) -> None:
        try:
            result = future.result()
        except concurrent.futures.CancelledError:
            self._safe_emit_inpaint_result(_InpaintCancelled(key))
            return
        except Exception as e:
            self.logger.error(f"Inpainting failed: {e}", exc_info=True)
            self._safe_emit_inpaint_result(_InpaintFailure(key, str(e)))
            return
        if result is None:
            self._safe_emit_inpaint_result(_InpaintFailure(key))
        else:
            self._safe_emit_inpaint_result(result)

    def ensure_current_mask_inpaint(self) -> None:
        """Start one full repair for a loaded non-empty mask without an artifact."""
        if self.model.get_ready_inpaint_artifact() is not None:
            return
        current_mask = self._current_mask()
        key = self.model.get_inpaint_key()
        if current_mask is None or not np.any(current_mask):
            return
        delta = MaskDelta(
            added=current_mask,
            removed=np.zeros_like(current_mask),
            mask_revision=key.mask_revision,
        )
        self.on_effective_mask_delta_changed(current_mask, delta)

    def on_effective_mask_delta_changed(self, mask, delta: MaskDelta) -> None:
        supplied_mask = self.normalize_binary_mask(mask)
        current_mask = self._current_mask()
        key = self.model.get_inpaint_key()
        if (
            not isinstance(delta, MaskDelta)
            or delta.mask_revision != key.mask_revision
            or (supplied_mask is None) != (current_mask is None)
            or (
                supplied_mask is not None
                and current_mask is not None
                and (
                    supplied_mask.shape != current_mask.shape
                    or not np.array_equal(supplied_mask, current_mask)
                )
            )
        ):
            return
        if current_mask is None or not np.any(current_mask):
            self.clear_inpaint_feedback()
            return

        # Undo to the retained mask can reuse its immutable artifact directly.
        committed = self.model.get_committed_inpaint_artifact()
        if (
            committed is not None
            and committed.key.document_id == key.document_id
            and committed.mask.shape == current_mask.shape
            and np.array_equal(committed.mask, current_mask)
            and not np.any(delta.added)
        ):
            if self.model.install_inpaint_artifact(
                InpaintArtifact(key, current_mask, committed.image)
            ):
                self.clear_inpaint_feedback()
                return
        self._start_inpaint_request(current_mask, delta)

    @staticmethod
    def _is_blur_inpainter(inpainter: Any) -> bool:
        if inpainter is None:
            return False
        val = inpainter.value if hasattr(inpainter, "value") else str(inpainter)
        val = str(val).lower().strip()
        return val == "blur" or val.endswith(".blur")

    @staticmethod
    async def _dispatch_inpaint(
        request: InpaintRequest, image: np.ndarray, mask: np.ndarray
    ) -> Optional[np.ndarray]:
        from manga_translator.config import Inpainter, InpainterConfig, InpaintPrecision
        from manga_translator.inpainting import dispatch as inpaint_dispatch

        inpainter_config = InpainterConfig()
        inpainter_config.inpainting_precision = InpaintPrecision(
            request.config.inpainting_precision
        )
        inpainter_config.force_use_torch_inpainting = (
            request.config.force_use_torch_inpainting
        )
        inpainter_config.blur_radius = getattr(request.config, "blur_radius", 0) or 0
        raw_flux_steps = getattr(request.config, "flux2_klein_steps", 20)
        inpainter_config.flux2_klein_steps = max(
            1, min(100, int(20 if raw_flux_steps is None else raw_flux_steps))
        )
        raw_inpainter = request.config.inpainter
        if hasattr(raw_inpainter, "value"):
            raw_value = str(raw_inpainter.value)
        else:
            raw_value = str(raw_inpainter)
        if "." in raw_value:
            raw_value = raw_value.split(".", 1)[1]
        try:
            inpainter_key = Inpainter(raw_value)
        except ValueError:
            try:
                inpainter_key = Inpainter[raw_value]
            except KeyError:
                inpainter_key = Inpainter.lama_large
        result = await inpaint_dispatch(
            inpainter_key=inpainter_key,
            image=image,
            mask=mask,
            config=inpainter_config,
            inpainting_size=request.config.inpainting_size,
            device=request.config.device,
        )
        rgb = None if result is None else image_like_to_rgb_array(result, copy=True)
        if rgb is not None:
            rgb.setflags(write=False)
        return rgb

    @classmethod
    def _padded_mask_bounds(
        cls, mask: np.ndarray, *, padding: Optional[int] = None
    ) -> Optional[tuple[int, int, int, int]]:
        ys, xs = np.where(mask > 0)
        if ys.size == 0:
            return None
        pad = cls._CROP_PADDING if padding is None else max(0, int(padding))
        height, width = mask.shape
        y_min = max(0, int(np.min(ys)) - pad)
        y_max = min(height, int(np.max(ys)) + pad + 1)
        x_min = max(0, int(np.min(xs)) - pad)
        x_max = min(width, int(np.max(xs)) + pad + 1)
        return y_min, y_max, x_min, x_max

    @classmethod
    async def _full_inpaint(cls, request: InpaintRequest) -> Optional[InpaintArtifact]:
        current_mask = request.mask
        if not cls._is_blur_inpainter(request.config.inpainter):
            bounds = cls._padded_mask_bounds(current_mask)
            if bounds is not None:
                y_min, y_max, x_min, x_max = bounds
                height, width = current_mask.shape
                crop_area = (y_max - y_min) * (x_max - x_min)
                if crop_area < int(height * width * cls._FULL_INPAINT_CROP_AREA_RATIO):
                    full_result = request.image.copy()
                    bbox_result = await cls._dispatch_inpaint(
                        request,
                        full_result[y_min:y_max, x_min:x_max].copy(),
                        current_mask[y_min:y_max, x_min:x_max].copy(),
                    )
                    if bbox_result is None:
                        return None
                    full_result[y_min:y_max, x_min:x_max] = bbox_result
                    full_result.setflags(write=False)
                    return InpaintArtifact(request.key, current_mask, full_result)

        result = await cls._dispatch_inpaint(
            request, request.image.copy(), current_mask.copy()
        )
        if result is None:
            return None
        return InpaintArtifact(request.key, current_mask, result)

    @staticmethod
    async def async_inpaint(request: InpaintRequest) -> Optional[InpaintArtifact]:
        """执行完整或增量修复；除不可变 request 外不读取实时状态。"""
        current_mask = request.mask
        previous = request.previous_artifact
        if (
            previous is None
            or previous.image.shape != request.image.shape
            or previous.mask.shape != current_mask.shape
            or previous.key.document_id != request.key.document_id
            or EditorControllerInpaintService._is_blur_inpainter(request.config.inpainter)
        ):
            return await EditorControllerInpaintService._full_inpaint(request)

        added_areas = request.delta.added
        removed_areas = request.delta.removed
        if not np.any(added_areas) and not np.any(removed_areas):
            return InpaintArtifact(request.key, current_mask, previous.image)

        full_result = previous.image.copy()
        unmasked_pixels = None
        if np.any(removed_areas):
            unmasked_pixels = current_mask == 0
            full_result[unmasked_pixels] = request.image[unmasked_pixels]

        bounds = EditorControllerInpaintService._padded_mask_bounds(added_areas)
        if bounds is not None:
            y_min, y_max, x_min, x_max = bounds
            bbox_result = await EditorControllerInpaintService._dispatch_inpaint(
                request,
                full_result[y_min:y_max, x_min:x_max].copy(),
                added_areas[y_min:y_max, x_min:x_max].copy(),
            )
            if bbox_result is None:
                return None
            full_result[y_min:y_max, x_min:x_max] = bbox_result

        if unmasked_pixels is not None:
            full_result[unmasked_pixels] = request.image[unmasked_pixels]

        full_result.setflags(write=False)
        return InpaintArtifact(request.key, current_mask, full_result)

    def clear_paint_overlay(self) -> None:
        self._clear_overlay_layer("paint")

    def clear_stamp_overlay(self) -> None:
        self._clear_overlay_layer("stamp")

    def _clear_overlay_layer(self, layer: str) -> None:
        try:
            from editor.commands import PaintOverlayEditCommand

            is_stamp = layer == "stamp"
            old = (
                self.model.get_stamp_overlay_image()
                if is_stamp
                else self.model.get_paint_overlay_image()
            )
            if old is None:
                return
            import numpy as np

            def _set(image):
                if is_stamp:
                    self.model.set_stamp_overlay_image(image)
                else:
                    self.model.set_paint_overlay_image(image)

            old_arr = np.asarray(old)
            if old_arr.size == 0:
                _set(None)
                return
            if old_arr.ndim == 3 and old_arr.shape[2] == 4:
                has_content = bool(np.any(old_arr[..., 3]))
            else:
                has_content = bool(np.any(old_arr))
            if not has_content:
                _set(None)
                return
            command = PaintOverlayEditCommand(
                model=self.model,
                old_overlay=old_arr.copy(),
                new_overlay=None,
                layer=layer,
            )
            self.controller.execute_command(command)
        except Exception as e:
            self.logger.error(f"Clear {layer} overlay failed: {e}", exc_info=True)

    def _source_image_shape(self) -> Optional[tuple[int, int]]:
        rgb = self.model.get_source_rgb()
        if isinstance(rgb, np.ndarray) and rgb.ndim >= 2 and rgb.size:
            height, width = int(rgb.shape[0]), int(rgb.shape[1])
            if height > 0 and width > 0:
                return height, width
        return None

    def current_edit_mask_shape(self) -> Optional[tuple[int, int]]:
        """蒙版编辑使用的画布尺寸：以源图为准，退化到现有 refined mask。

        修复请求里的图片是源图，蒙版必须和它同一坐标空间；否则全页修复会拿
        不同尺寸的蒙版去跑模型，增量修复裁剪也会落在错误区域。源图不可用时
        才退回现有蒙版尺寸。
        """
        source_shape = self._source_image_shape()
        if source_shape is not None:
            return source_shape
        mask = self.model.get_refined_mask()
        if mask is None and hasattr(self.model, "get_raw_mask"):
            mask = self.model.get_raw_mask()
        if mask is not None:
            array = np.asarray(mask)
            if array.ndim == 3:
                array = array[:, :, 0]
            if array.ndim == 2 and array.size:
                return int(array.shape[0]), int(array.shape[1])
        return None

    def mask_regions(self, region_indices: Any, *, whole_box: bool) -> bool:
        """把选中区域的文字（或整框）并进 refined mask，返回是否产生变更。"""
        regions = self.model.get_regions()
        if not regions:
            return False

        indexes = sorted(
            {
                int(index)
                for index in region_indices or []
                if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(regions)
            }
        )
        if not indexes:
            return False

        shape = self.current_edit_mask_shape()
        if shape is None:
            self.logger.warning("Region mask edit skipped: unknown canvas size.")
            return False

        selected = [regions[index] for index in indexes]
        # 只增不减：抹字与整框涂抹都不会擦掉用户已有的蒙版笔画。
        # 已有蒙版可能是别的分辨率（导入的旧蒙版），这里统一到源图尺寸，
        # 保证后续修复请求里图片和蒙版同一坐标空间。
        existing_mask = self.model.get_refined_mask()
        if existing_mask is None and hasattr(self.model, "get_raw_mask"):
            existing_mask = self.model.get_raw_mask()
        current_mask = normalize_mask_for_shape(existing_mask, shape)
        region_mask = build_regions_mask(
            selected,
            shape,
            whole_box=whole_box,
            source_shape=self._source_image_shape(),
        )
        if not np.any(region_mask):
            return False

        new_mask = np.maximum(current_mask, region_mask)
        if np.array_equal(current_mask, new_mask):
            # 选中区域已被现有蒙版覆盖：不新增无变化的撤销记录，直接像画笔工具一样
            # 触发该区域重修，避免已翻译图上右键「抹字」静默无反应。
            self.model.set_refined_mask(new_mask, repair=region_mask)
            return True

        # 不传 repair_mask：replace_masks 会把它扩展到整个相连蒙版块，
        # 一次小改动就会连带重修大片旧区域。普通 delta 已经覆盖新增像素。
        command = MaskEditCommand(self.model, current_mask, new_mask)
        self.controller.execute_command(command)
        return True

    def clear_all_masks(self) -> None:
        try:
            source_mask = self.model.get_effective_mask()

            old_mask = None
            if source_mask is not None:
                old_mask = np.array(source_mask)
                if old_mask.ndim == 3:
                    old_mask = old_mask[:, :, 0]
                old_mask = np.where(old_mask > 0, 255, 0).astype(np.uint8)

            if old_mask is None:
                image = self.model.get_image()
                if image is None:
                    self.logger.warning("Clear all masks skipped: no active image.")
                    return
                old_mask = np.zeros(
                    (int(image.height), int(image.width)), dtype=np.uint8
                )

            if not np.any(old_mask):
                return

            new_mask = np.zeros_like(old_mask)
            command = MaskEditCommand(
                model=self.model, old_mask=old_mask, new_mask=new_mask
            )
            self.controller.execute_command(command)
        except Exception as e:
            self.logger.error(f"Clear all masks failed: {e}", exc_info=True)
