from __future__ import annotations

import concurrent.futures
import os
from typing import TYPE_CHECKING

import numpy as np
from manga_translator.utils.path_manager import (
    find_inpainted_path,
    find_json_path,
    find_paint_overlay_path,
)
from PIL import Image

from .document_state import DocumentLoadFailure, DocumentSnapshot, LoadedInpaintSidecar
from .inpaint_persistence import inpaint_manifest_matches

if TYPE_CHECKING:
    from .controller_document_service import EditorControllerDocumentService


class DocumentLoadWorker:
    """后台加载一张编辑器文档，并把可并行的辅助 IO 收拢到这里。"""

    AUX_WORKERS = 4

    def __init__(
        self,
        service: "EditorControllerDocumentService",
        image_path: str,
        aux_executor: concurrent.futures.ThreadPoolExecutor,
        *,
        prefetch: bool = False,
    ):
        self.service = service
        self.controller = service.controller
        self.image_path = image_path
        self.aux_executor = aux_executor
        self.prefetch = bool(prefetch)

    @property
    def logger(self):
        return self.service.logger

    def load(self) -> DocumentSnapshot | DocumentLoadFailure:
        try:
            return self._load_snapshot()
        except Exception as e:
            self.logger.error(f"Error loading image data: {e}", exc_info=True)
            return DocumentLoadFailure(str(e))

    def _load_snapshot(self) -> DocumentSnapshot:
        source_path, display_image_path = self.service.resolve_editor_image_paths(
            self.image_path
        )

        load_resource = (
            self.service.resource_manager.prefetch_image
            if self.prefetch
            else self.service.resource_manager.load_image
        )
        image_resource = load_resource(display_image_path)
        image = image_resource.image
        image_size = image.size

        aux_paths = {
            "json": find_json_path(source_path),
            "inpainted": find_inpainted_path(source_path),
            "paint_overlay": find_paint_overlay_path(source_path),
        }

        futures = self._submit_aux_loads(
            self.aux_executor,
            source_path,
            display_image_path,
            image,
            image_size,
            aux_paths,
        )
        try:
            # 后台预转 QImage 到 ImageResource(走 LRU);命中缓存时跳过
            self._ensure_qimage(image_resource, image)

            compare_image = futures["compare"].result()

            regions, raw_mask, json_overlays = futures["json"].result()
            inpaint_sidecar = self._load_inpaint_sidecar(
                aux_paths["inpainted"],
                raw_mask,
                image_size,
                json_overlays.get("inpaint_manifest"),
            )

            paint_overlay_path, legacy_paint_overlay = futures["paint_overlay"].result()
        finally:
            for future in futures.values():
                if not future.done():
                    future.cancel()

        # JSON 内的 base64 图层优先；旧版单文件 PNG 仅作画笔层兜底
        paint_overlay_image = self._align_overlay_array(
            json_overlays.get("paint"), image_size
        )
        if paint_overlay_image is None:
            paint_overlay_image = legacy_paint_overlay
        else:
            paint_overlay_path = None
        stamp_overlay_image = self._align_overlay_array(
            json_overlays.get("stamp"), image_size
        )

        return DocumentSnapshot(
            source_path=source_path,
            image=image,
            display_image_path=display_image_path,
            source_qimage=image_resource.qimage,
            compare_image=compare_image,
            regions=regions,
            raw_mask=raw_mask,
            inpaint_sidecar=inpaint_sidecar,
            paint_overlay_path=paint_overlay_path,
            paint_overlay_image=paint_overlay_image,
            stamp_overlay_image=stamp_overlay_image,
            paste_overlays=json_overlays.get("paste_overlays") or [],
            detect_only=bool(json_overlays.get("detect_only", False)),
        )

    def _submit_aux_loads(
        self,
        executor: concurrent.futures.ThreadPoolExecutor,
        source_path: str,
        display_image_path: str,
        image,
        image_size,
        aux_paths: dict[str, str | None],
    ) -> dict[str, concurrent.futures.Future]:
        return {
            "compare": executor.submit(
                self._load_compare_image,
                source_path,
                display_image_path,
                image,
                image_size,
            ),
            "json": executor.submit(
                self._load_regions_and_mask, source_path, aux_paths["json"]
            ),
            "paint_overlay": executor.submit(
                self._load_paint_overlay_image, aux_paths["paint_overlay"], image_size
            ),
        }

    def _ensure_qimage(self, image_resource, image) -> None:
        if image_resource.qimage is not None:
            return
        image_path = getattr(image_resource, "path", None)
        if image_path:
            try:
                from PyQt6.QtGui import QImageReader

                reader = QImageReader(image_path)
                reader.setAutoTransform(True)
                qimage = reader.read()
                if not qimage.isNull():
                    image_resource.qimage = qimage
                    return
            except Exception as reader_err:
                self.logger.debug(
                    "QImageReader fallback for %s: %s", image_path, reader_err
                )
        try:
            from .image_utils import image_like_to_qimage

            image_resource.qimage = image_like_to_qimage(image)
        except Exception as conv_err:
            self.logger.warning(f"Failed to pre-convert QImage: {conv_err}")

    def _load_compare_image(
        self, source_path: str, display_image_path: str, image, image_size
    ):
        if os.path.normpath(source_path) == os.path.normpath(display_image_path):
            return image
        try:
            return self.controller._load_detached_image_array(source_path, image_size)
        except Exception as compare_error:
            self.logger.warning(f"Error loading compare image: {compare_error}")
            return image

    def _load_regions_and_mask(self, source_path: str, json_path: str | None):
        if not json_path:
            return [], None, {}
        regions, raw_mask, _, overlays = (
            self.service.file_service.load_translation_json(source_path)
        )
        return regions, raw_mask, overlays or {}

    def _load_inpaint_sidecar(
        self,
        inpainted_path: str | None,
        mask,
        image_size,
        manifest=None,
    ) -> LoadedInpaintSidecar | None:
        if not inpainted_path or mask is None or not np.any(mask):
            return None
        if not inpaint_manifest_matches(manifest, mask, inpainted_path):
            self.logger.warning(
                "Ignoring inpaint sidecar whose versioned mask/bytes manifest is missing or mismatched: %s",
                inpainted_path,
            )
            return None
        try:
            image = self.controller._load_detached_image_array(
                inpainted_path,
                image_size,
                resize=False,
            )
        except Exception as error:
            self.logger.error("Error loading inpaint image: %s", error)
            return None
        # Re-check after decoding so a sidecar replaced mid-load is never
        # paired with the manifest that was validated before opening it.
        if not inpaint_manifest_matches(manifest, mask, inpainted_path):
            self.logger.warning(
                "Ignoring inpaint sidecar because it changed while being loaded: %s",
                inpainted_path,
            )
            return None
        image_array = np.asarray(image)
        mask_array = np.asarray(mask)
        if mask_array.ndim == 3:
            mask_array = mask_array[..., 0]
        if mask_array.ndim != 2 or image_array.shape[:2] != mask_array.shape:
            self.logger.warning(
                "Ignoring inpaint sidecar with incompatible dimensions: %s",
                inpainted_path,
            )
            return None
        if image_array.flags.owndata:
            image_array.setflags(write=False)
        return LoadedInpaintSidecar(image_array)

    def _load_paint_overlay_image(self, paint_overlay_path: str | None, image_size):
        if not paint_overlay_path:
            return None, None
        overlay_image = self._load_paint_overlay_array(paint_overlay_path, image_size)
        if overlay_image is None:
            return None, None
        return paint_overlay_path, overlay_image

    def _align_overlay_array(self, overlay, target_size):
        """把 JSON 解码出的 RGBA 图层数组对齐到底图尺寸（W, H）。"""
        if overlay is None:
            return None
        try:
            arr = np.asarray(overlay)
            if arr.ndim != 3 or arr.shape[2] != 4:
                return None
            if target_size is not None:
                target_w, target_h = target_size
                if arr.shape[:2] != (target_h, target_w):
                    import cv2

                    arr = cv2.resize(
                        arr, (target_w, target_h), interpolation=cv2.INTER_NEAREST
                    )
            return arr.astype(np.uint8, copy=False)
        except Exception as e:
            self.logger.error(f"Failed to align overlay layer: {e}")
            return None

    def _load_paint_overlay_array(self, overlay_path: str, target_size):
        """加载 paint overlay 图层并对齐到底图尺寸，返回 RGBA uint8 numpy 数组。"""
        try:
            with Image.open(overlay_path) as overlay_image:
                overlay_image.load()
                if overlay_image.mode != "RGBA":
                    converted = overlay_image.convert("RGBA")
                    overlay_image.close()
                    overlay_image = converted
                if target_size is not None and overlay_image.size != target_size:
                    resized = overlay_image.resize(
                        target_size, Image.Resampling.NEAREST
                    )
                    overlay_image.close()
                    overlay_image = resized
                array = np.array(overlay_image, dtype=np.uint8, copy=True)
            if array.ndim != 3 or array.shape[2] != 4:
                return None
            return array
        except Exception as e:
            self.logger.error(f"Failed to load paint overlay: {overlay_path} ({e})")
            return None
