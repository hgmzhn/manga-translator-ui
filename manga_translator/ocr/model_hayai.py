"""Hayai OCR v2.7 Supernova local OCR backend.

Hayai is a crop-level vision-to-text model (SigLIP2 NaFlex encoder + 12-layer
causal GQA decoder).  Its custom Transformers model, image processor, and
tokenizer are downloaded into ``models/ocr/hayai-ocr-v2.7-supernova``.
"""

from __future__ import annotations

import os
from typing import Any, ClassVar, List

import einops
import numpy as np
import torch
from PIL import Image

from ..config import OcrConfig
from ..utils import Quadrilateral, chunks
from ..utils.generic import AvgMeter
from ..utils.image_modes import normalize_rgb_image
from .model_paddleocr_vl import ModelPaddleOCRVL

_HAYAI_MODEL_DIR_NAME = "hayai-ocr-v2.7-supernova"
_HAYAI_HF_REVISION = "90fc61482c33858ee9ea227cd797f6fdff33345c"
_HAYAI_MODEL_SCOPE_BASE_URL = (
    "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/"
    f"{_HAYAI_MODEL_DIR_NAME}"
)
_HAYAI_HF_MIRROR_BASE_URL = (
    "https://hf-mirror.com/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/"
    f"{_HAYAI_HF_REVISION}"
)
_HAYAI_HUGGINGFACE_BASE_URL = (
    "https://huggingface.co/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/"
    f"{_HAYAI_HF_REVISION}"
)


def _hayai_mapping(filename: str, sha256: str) -> dict[str, Any]:
    return {
        "url": [
            f"{_HAYAI_MODEL_SCOPE_BASE_URL}/{filename}",
            f"{_HAYAI_HF_MIRROR_BASE_URL}/{filename}",
            f"{_HAYAI_HUGGINGFACE_BASE_URL}/{filename}",
        ],
        "hash": sha256,
        "file": os.path.join(_HAYAI_MODEL_DIR_NAME, filename),
    }


def _ensure_offline_vision_config(config: Any) -> Any:
    """Attach SigLIP2 NaFlex vision_config locally so HayaiModel.__init__ stays offline.

    Upstream ``config.json`` omits ``vision_config``, which otherwise causes
    ``modeling_hayai.py`` to call ``Siglip2VisionConfig.from_pretrained(...)``
    without ``local_files_only=True``.
    """
    if getattr(config, "vision_config", None) is None:
        from transformers import Siglip2VisionConfig

        config.vision_config = Siglip2VisionConfig(
            hidden_size=getattr(config, "d_vision", 768),
            intermediate_size=3072,
            num_hidden_layers=getattr(config, "n_vision_layers", 12),
            num_attention_heads=12,
            patch_size=16,
            num_patches=256,
            hidden_act="gelu_pytorch_tanh",
            layer_norm_eps=1e-6,
        )
    return config


class ModelHayaiOCR(ModelPaddleOCRVL):
    """Hayai OCR v2.7 Supernova with batched page OCR and batched 48px color estimation."""

    MODEL_DIR_NAME = _HAYAI_MODEL_DIR_NAME
    OCR_BATCH_SIZE = 16
    COLOR_BATCH_SIZE = 16
    MAX_NEW_TOKENS = 128

    _MODEL_MAPPING: ClassVar[dict[str, dict[str, Any]]] = {
        "readme": _hayai_mapping(
            "README.md",
            "5cc09beacb09ddd0c9ae27b6ea9fc738b8a1dd36ef3ff4082ab233e4a375d445",
        ),
        "config": _hayai_mapping(
            "config.json",
            "e5cf0e59b888ef29155edb40b28f42184b1e22523fca3b38ba62261e743cb91b",
        ),
        "configuration": _hayai_mapping(
            "configuration_hayai.py",
            "bbff66c6a1bb7ee2f8097359992546e1c440b65285c608c22c41b204d13927fe",
        ),
        "model": _hayai_mapping(
            "model.safetensors",
            "3d8c1971cfb7d2e6d8070041389673ceefed5dc597c9cefbc13be54f837f53cf",
        ),
        "modeling": _hayai_mapping(
            "modeling_hayai.py",
            "106da8660e78aec0b6174d71e9045a2ad0022691e8a5bd0b2e9cb157b50d987a",
        ),
        "preprocessor_config": _hayai_mapping(
            "preprocessor_config.json",
            "bd64b7f81adb30a4d6ab4a24cda78ddad3eced0c1dfa6c58d87ed10dd069de95",
        ),
        "processing": _hayai_mapping(
            "processing_hayai.py",
            "b7ab25241456e6d3e20d74dedb33c22ef7aeb9c841d378c3f8da096029fc0142",
        ),
        "processor_config": _hayai_mapping(
            "processor_config.json",
            "0da16f576f41bc6ab34f456d2cc2a9ef89b9076d68b9e86b612bfb94da5478cb",
        ),
        "tokenizer": _hayai_mapping(
            "tokenizer.json",
            "f8a0a909c628a684fe463094614e236a8b1d3609e7770f77e7beafaf1056bf13",
        ),
        "tokenizer_config": _hayai_mapping(
            "tokenizer_config.json",
            "6fb6c69afaedf1275872d3e62e276fd4467bd00da7a84cbbb5566a2cd28f58f6",
        ),
        # Reuse the established 48px color model used by PaddleOCR-VL.
        "color_model": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_model"]),
        "color_dict": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_dict"]),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tokenizer = None
        self.model_dtype = None

    async def _download(self):
        os.makedirs(self._get_file_path(self.MODEL_DIR_NAME), exist_ok=True)
        await super()._download()

    async def _load(self, device: str):
        """Load the local Hayai v2.7 Supernova model and its bundled processor."""
        if device == "cuda" and torch.cuda.is_available():
            self.device = "cuda"
            self.use_gpu = True
            # Hayai v2.7 _FastEngine runs in fp16 on CUDA; matching load dtype avoids
            # fp32->bf16->fp16 double conversion and preserves Turing+ compatibility.
            model_dtype = torch.float16
        elif device == "mps" and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            self.device = "mps"
            self.use_gpu = True
            model_dtype = torch.float16
        else:
            self.device = "cpu"
            self.use_gpu = False
            model_dtype = torch.float32
        self.model_dtype = model_dtype

        # Disable torch.compile wrapper in remote modeling_hayai.py before import so
        # fallback paths never fail on Inductor/Triton on Windows.
        os.environ.setdefault("HAYAI_DISABLE_COMPILE", "1")

        from transformers import AutoConfig, AutoModel, AutoProcessor

        model_path = self._get_file_path(self.MODEL_DIR_NAME)
        config = AutoConfig.from_pretrained(
            model_path,
            trust_remote_code=True,
            local_files_only=True,
        )
        config = _ensure_offline_vision_config(config)

        self.processor = AutoProcessor.from_pretrained(
            model_path,
            trust_remote_code=True,
            local_files_only=True,
        )
        self.tokenizer = getattr(self.processor, "tokenizer", None)

        self.model = AutoModel.from_pretrained(
            model_path,
            config=config,
            trust_remote_code=True,
            local_files_only=True,
            dtype=model_dtype,
            device_map=self.device if self.device != "cpu" else None,
        )
        if self.device == "cpu":
            self.model = self.model.to(self.device)
        if hasattr(self.model, "drop_ids_head"):
            self.model.drop_ids_head()
        self.model.eval()
        await self._load_color_model(device)

    async def _unload(self):
        if self.model is not None and hasattr(self.model, "reset_inference_cache"):
            try:
                self.model.reset_inference_cache()
            except Exception:
                pass
        await super()._unload()
        self.tokenizer = None
        self.model_dtype = None

    def _build_ocr_prompt(self, config: OcrConfig) -> str:
        """Hayai does not use a text prompt; keep the shared call signature."""
        return ""

    @staticmethod
    def _coerce_ocr_texts(raw: Any, expected_len: int) -> list[str]:
        if isinstance(raw, str):
            return [raw.strip()]
        if isinstance(raw, (list, tuple)):
            return [str(item).strip() if item is not None else "" for item in raw]
        return [""] * expected_len

    def _recognize_single(self, img: np.ndarray | Image.Image, prompt_text: str = "") -> str:
        """Run Hayai v2.7 crop-level OCR on a single text box."""
        pil_img = Image.fromarray(img) if isinstance(img, np.ndarray) else img
        pil_img = normalize_rgb_image(pil_img)

        with torch.no_grad():
            generated = self.model.ocr(
                pil_img,
                self.processor,
                max_patches="auto",
                max_new_tokens=self.MAX_NEW_TOKENS,
                use_cuda_graph=(self.device == "cuda"),
                dtype=getattr(self, "model_dtype", None),
            )
        texts = self._coerce_ocr_texts(generated, 1)
        return texts[0] if texts else ""

    def _recognize_batch(self, pil_images: list[Image.Image]) -> tuple[list[str], list[Exception | None]]:
        """Run bucketed batch OCR for a page of crops with per-crop error fallback."""
        count = len(pil_images)
        if count == 0:
            return [], []
        if count == 1:
            try:
                return [self._recognize_single(pil_images[0], "")], [None]
            except Exception as e:
                return [""], [e.with_traceback(None)]

        results = [""] * count
        errors: list[Exception | None] = [None] * count
        dtype = getattr(self, "model_dtype", None)

        if hasattr(self.processor, "plan_batches"):
            planned = self.processor.plan_batches(pil_images, batch_size=self.OCR_BATCH_SIZE)
        else:
            planned = [
                ("auto", list(range(start, min(start + self.OCR_BATCH_SIZE, count))), pil_images[start : start + self.OCR_BATCH_SIZE])
                for start in range(0, count, self.OCR_BATCH_SIZE)
            ]

        for mp, idxs, batch_imgs in planned:
            batch_failed = False
            try:
                # Reuse cached b=1 CUDA graphs for single-item buckets; disable CUDA graphs
                # for variable multi-item buckets to avoid recapture thrashing across pages.
                use_graph = self.device == "cuda" and len(batch_imgs) == 1
                with torch.no_grad():
                    raw = self.model.ocr(
                        batch_imgs,
                        self.processor,
                        max_patches=mp,
                        max_new_tokens=self.MAX_NEW_TOKENS,
                        use_cuda_graph=use_graph,
                        dtype=dtype,
                    )
                preds = self._coerce_ocr_texts(raw, len(batch_imgs))
                for orig_idx, text in zip(idxs, preds):
                    results[orig_idx] = text
            except Exception as batch_err:
                self.logger.warning(
                    f"Hayai batch OCR failed (batch={len(batch_imgs)}, max_patches={mp}): {batch_err}; "
                    "falling back to per-region inference"
                )
                batch_failed = True

            if not batch_failed:
                continue

            if self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()

            for orig_idx, pil_img in zip(idxs, batch_imgs):
                try:
                    results[orig_idx] = self._recognize_single(pil_img, "")
                except Exception as item_err:
                    results[orig_idx] = ""
                    errors[orig_idx] = item_err.with_traceback(None)

        return results, errors

    @staticmethod
    def _set_default_colors(textline: Quadrilateral) -> None:
        textline.fg_r = textline.fg_g = textline.fg_b = 0
        textline.bg_r = textline.bg_g = textline.bg_b = 255

    def _apply_48px_color_prediction(self, textline: Quadrilateral, prediction: tuple[Any, ...]) -> None:
        pred_chars_index, _prob, fg_pred, bg_pred, fg_ind_pred, bg_ind_pred = prediction
        has_fg = fg_ind_pred[:, 1] > fg_ind_pred[:, 0]
        has_bg = bg_ind_pred[:, 1] > bg_ind_pred[:, 0]

        fr, fg, fb = AvgMeter(), AvgMeter(), AvgMeter()
        br, bg, bb = AvgMeter(), AvgMeter(), AvgMeter()

        for chid, c_fg, c_bg, h_fg, h_bg in zip(
            pred_chars_index, fg_pred, bg_pred, has_fg, has_bg
        ):
            ch = self.color_model.dictionary[int(chid)]
            if ch == "<S>":
                continue
            if ch == "</S>":
                break
            if h_fg.item():
                fr(int(c_fg[0] * 255))
                fg(int(c_fg[1] * 255))
                fb(int(c_fg[2] * 255))
            if h_bg.item():
                br(int(c_bg[0] * 255))
                bg(int(c_bg[1] * 255))
                bb(int(c_bg[2] * 255))
            else:
                br(int(c_fg[0] * 255))
                bg(int(c_fg[1] * 255))
                bb(int(c_fg[2] * 255))

        textline.fg_r = min(max(int(fr()), 0), 255)
        textline.fg_g = min(max(int(fg()), 0), 255)
        textline.fg_b = min(max(int(fb()), 0), 255)
        textline.bg_r = min(max(int(br()), 0), 255)
        textline.bg_g = min(max(int(bg()), 0), 255)
        textline.bg_b = min(max(int(bb()), 0), 255)

    def _run_48px_color_batch(
        self,
        chunk: list[tuple[Quadrilateral, str, np.ndarray, int]],
        text_height: int = 48,
    ) -> list[Any] | None:
        """Run one batched 48px color pass in its own frame so temporary tensors drop on error."""
        widths = [entry[3] for entry in chunk]
        canvas_w = self._get_ocr_canvas_width(widths, base_align=4)
        batch_region = np.zeros((len(chunk), text_height, canvas_w, 3), dtype=np.uint8)
        for i, (_q, _direction, region_resized, width) in enumerate(chunk):
            batch_region[i, :, :width, :] = region_resized

        image_tensor = (torch.from_numpy(batch_region).float() - 127.5) / 127.5
        image_tensor = einops.rearrange(image_tensor, "N H W C -> N C H W")
        if self.use_gpu:
            image_tensor = image_tensor.to(self.device)

        with torch.no_grad():
            return self.color_model.infer_beam_batch_tensor(
                image_tensor, widths, beams_k=5, max_seq_length=255
            )

    def _estimate_colors_48px_batch(
        self,
        image: np.ndarray,
        items: list[tuple[Quadrilateral, str]],
    ) -> None:
        """Batch 48px text color estimation to avoid per-region b=1 GPU stalls."""
        if not items:
            return
        if self.color_model is None:
            for q, _direction in items:
                self._set_default_colors(q)
            return

        text_height = 48
        prepared: list[tuple[Quadrilateral, str, np.ndarray, int]] = []
        for q, direction in items:
            try:
                region_resized = q.get_transformed_region(image, direction, text_height)
                if region_resized is None or region_resized.size == 0 or region_resized.shape[1] <= 0:
                    self._set_default_colors(q)
                    continue
                prepared.append((q, direction, region_resized, int(region_resized.shape[1])))
            except Exception as e:
                self._set_default_colors(q)
                self.logger.debug(f"48px color crop preparation failed: {e}")

        if not prepared:
            return

        # Sort by width to minimize canvas padding inside each 48px chunk.
        prepared.sort(key=lambda entry: entry[3])

        for chunk in chunks(prepared, self.COLOR_BATCH_SIZE):
            ret = None
            chunk_failed = False
            try:
                ret = self._run_48px_color_batch(chunk, text_height=text_height)
            except Exception as e:
                self.logger.debug(f"48px batch color prediction failed: {e}; falling back per region")
                chunk_failed = True

            if not chunk_failed and ret and len(ret) == len(chunk):
                for (q, _direction, _region, _width), pred in zip(chunk, ret):
                    self._apply_48px_color_prediction(q, pred)
                continue

            if chunk_failed and self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()

            for q, direction, _region, _width in chunk:
                self._estimate_colors_48px(image, q, direction)

    async def _infer(
        self,
        image: np.ndarray,
        textlines: List[Quadrilateral],
        config: OcrConfig,
        verbose: bool = False,
        bubble_mask: np.ndarray = None,
    ) -> List[Quadrilateral]:
        """Run batched Hayai v2.7 OCR and batched 48px color estimation over all page regions."""
        text_height = 48  # 仅供气泡过滤和颜色预测使用
        ignore_bubble = config.ignore_bubble
        use_model_bubble_filter = bool(getattr(config, "use_model_bubble_filter", False))
        image_height, image_width = image.shape[:2]

        quadrilaterals = list(self._generate_text_direction(textlines))
        if not quadrilaterals:
            return []

        valid_entries: list[tuple[int, Quadrilateral, str]] = []
        pil_crops: list[Image.Image] = []

        for idx, (q, direction) in enumerate(quadrilaterals):
            q.assigned_direction = direction
            x1 = max(int(np.floor(q.pts[:, 0].min())), 0)
            y1 = max(int(np.floor(q.pts[:, 1].min())), 0)
            x2 = min(int(np.ceil(q.pts[:, 0].max())) + 1, image_width)
            y2 = min(int(np.ceil(q.pts[:, 1].max())) + 1, image_height)
            region_img = image[y1:y2, x1:x2].copy()
            if region_img.size == 0:
                region_img = np.full((2, 2, 3), 255, dtype=np.uint8)

            if ignore_bubble > 0 or use_model_bubble_filter:
                filter_region = q.get_transformed_region(image, direction, text_height)
                should_ignore = self._should_ignore_region(
                    filter_region,
                    ignore_bubble,
                    image,
                    q,
                    config,
                    bubble_mask=bubble_mask,
                )
                self._cleanup_ocr_memory(filter_region)
                if should_ignore:
                    self.logger.info(
                        f"[FILTERED] Region {idx} ignored - Non-bubble area detected "
                        f"(ignore_bubble={ignore_bubble}, model_filter={use_model_bubble_filter})"
                    )
                    self._cleanup_ocr_memory(region_img)
                    continue

            pil_crops.append(normalize_rgb_image(Image.fromarray(region_img)))
            valid_entries.append((idx, q, direction))
            self._cleanup_ocr_memory(region_img)

        if not valid_entries:
            return []

        texts, errors = self._recognize_batch(pil_crops)
        self._cleanup_batch_data(pil_crops)

        output_regions: List[Quadrilateral] = []
        color_targets: list[tuple[Quadrilateral, str]] = []

        for (idx, q, direction), text, err in zip(valid_entries, texts, errors):
            if err is not None:
                self.logger.error(f"[ERROR] Region {idx} OCR failed: {err}")
                q.text = ""
                q.prob = 0.0
                self._set_default_colors(q)
                output_regions.append(q)
                continue

            if not text:
                self.logger.info(f"[EMPTY] Region {idx} - No text detected")
                q.text = ""
                q.prob = 0.0
            else:
                self.logger.info(f"[OCR] Region {idx}: {text}")
                q.text = text
                q.prob = 0.9  # Hayai OCR 没有置信度输出，使用固定值

            color_targets.append((q, direction))
            output_regions.append(q)

        self._estimate_colors_48px_batch(image, color_targets)
        return output_regions
