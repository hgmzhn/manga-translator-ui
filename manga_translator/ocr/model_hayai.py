"""Hayai OCR v2.7 Supernova local OCR backend.

Hayai is a crop-level vision-to-text model (SigLIP2 NaFlex encoder + 12-layer
causal GQA decoder).  Its custom Transformers model, image processor, and
tokenizer are downloaded into ``models/ocr/hayai-ocr-v2.7-supernova``.
"""

from __future__ import annotations

import math
import os
from typing import Any, ClassVar, List

import einops
import numpy as np
import torch
from PIL import Image

from ..config import OcrConfig
from ..utils import Quadrilateral, chunks, ensure_serial_mps_loading, is_mps_device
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
    LARGE_BLOCK_MIN_SUBLINES = 6
    CHUNK_TARGET_CHARS = 70.0
    CHUNK_MAX_LINES = 4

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
        ensure_serial_mps_loading(self.device)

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

        use_direct_device_map = self.device != "cpu" and not is_mps_device(self.device)
        self.model = AutoModel.from_pretrained(
            model_path,
            config=config,
            trust_remote_code=True,
            local_files_only=True,
            dtype=model_dtype,
            device_map=self.device if use_direct_device_map else None,
        )
        if not use_direct_device_map:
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

    def _apply_48px_color_prediction(
        self,
        textline: Quadrilateral,
        prediction: tuple[Any, ...],
        region: np.ndarray | None = None,
    ) -> None:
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

        if fr.count == 0 and br.count == 0:
            self._set_default_colors(textline)
            return

        fg_rgb, bg_rgb = self._sanitize_48px_colors(
            region,
            (
                min(max(int(fr()), 0), 255),
                min(max(int(fg()), 0), 255),
                min(max(int(fb()), 0), 255),
            ),
            (
                min(max(int(br()), 0), 255),
                min(max(int(bg()), 0), 255),
                min(max(int(bb()), 0), 255),
            ),
        )
        textline.fg_r, textline.fg_g, textline.fg_b = fg_rgb
        textline.bg_r, textline.bg_g, textline.bg_b = bg_rgb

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
                region_resized = self._get_48px_color_region(image, q, direction, text_height)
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
                for (q, _direction, region_crop, _width), pred in zip(chunk, ret):
                    self._apply_48px_color_prediction(q, pred, region_crop)
                continue

            if chunk_failed and self.device == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()

            for q, direction, _region, _width in chunk:
                self._estimate_colors_48px(image, q, direction)

    @staticmethod
    def _join_chunk_texts(parts: list[str]) -> str:
        """按中/日文紧凑拼接、拉丁/英文词间补空格的规则合并多片 OCR 文本。"""
        def _is_tight_join_char(ch: str) -> bool:
            return (
                "\u2010" <= ch <= "\u204f"
                or "\u3000" <= ch <= "\u9fff"
                or "\uff00" <= ch <= "\uffef"
            )

        joined = ""
        for raw in parts:
            part = (raw or "").strip()
            if not part:
                continue
            if not joined:
                joined = part
                continue
            if _is_tight_join_char(joined[-1]) or _is_tight_join_char(part[0]) or part[0] in "!?.,:;)]}":
                joined += part
            else:
                joined += " " + part
        return joined

    @classmethod
    def _plan_large_block_chunks(
        cls,
        q: Quadrilateral,
        direction: str,
        parent_box: tuple[int, int, int, int],
        image_width: int,
        image_height: int,
    ) -> list[tuple[int, int, int, int]] | None:
        """对包含 >= LARGE_BLOCK_MIN_SUBLINES 条清晰投影子行的超大整块，
        按估算字数自适应划成若干相邻行组（目标每片 <= CHUNK_TARGET_CHARS 字，1~4 行/片），
        并在相邻分片接缝处取中点切分，避免撞上 Hayai 的 512 patches / 128 tokens 上限。
        若子行不单调或重度重叠（如严重倾斜/弯曲文本），返回 None 回退整块识别。
        """
        subs = getattr(q, "sub_textlines", None)
        if not isinstance(subs, (list, tuple)) or len(subs) < cls.LARGE_BLOCK_MIN_SUBLINES:
            return None

        is_vertical = direction == "v"
        px1, py1, px2, py2 = parent_box
        sub_boxes: list[tuple[int, int, int, int]] = []
        for sq in subs:
            sq_dir = getattr(sq, "direction", None) or getattr(sq, "assigned_direction", None)
            if sq_dir in ("h", "v") and sq_dir != direction:
                return None
            pts = getattr(sq, "pts", None)
            if pts is None or getattr(pts, "size", 0) == 0:
                return None
            sx1 = max(int(np.floor(pts[:, 0].min())), 0)
            sy1 = max(int(np.floor(pts[:, 1].min())), 0)
            sx2 = min(int(np.ceil(pts[:, 0].max())) + 1, image_width)
            sy2 = min(int(np.ceil(pts[:, 1].max())) + 1, image_height)
            if sx2 - sx1 < 2 or sy2 - sy1 < 2:
                return None
            # 丢弃中心落在当前父框外的游离子行，并把保留子行裁回父框范围内
            scx = 0.5 * (sx1 + sx2)
            scy = 0.5 * (sy1 + sy2)
            if scx < px1 or scx > px2 or scy < py1 or scy > py2:
                continue
            sx1 = max(px1, sx1)
            sy1 = max(py1, sy1)
            sx2 = min(px2, sx2)
            sy2 = min(py2, sy2)
            if sx2 - sx1 < 2 or sy2 - sy1 < 2:
                continue
            sub_boxes.append((sx1, sy1, sx2, sy2))

        if len(sub_boxes) < cls.LARGE_BLOCK_MIN_SUBLINES:
            return None

        # 严格校验子行沿阅读方向单调排列且相邻子行无重度重叠
        for i in range(len(sub_boxes) - 1):
            a = sub_boxes[i]
            b = sub_boxes[i + 1]
            if is_vertical:
                # 竖排从右到左
                cx_a = 0.5 * (a[0] + a[2])
                cx_b = 0.5 * (b[0] + b[2])
                if cx_a <= cx_b:
                    return None
                overlap = float(max(0, b[2] - a[0]))
                min_span = float(min(a[2] - a[0], b[2] - b[0]))
            else:
                # 横排从上到下
                cy_a = 0.5 * (a[1] + a[3])
                cy_b = 0.5 * (b[1] + b[3])
                if cy_a >= cy_b:
                    return None
                overlap = float(max(0, a[3] - b[1]))
                min_span = float(min(a[3] - a[1], b[3] - b[1]))
            if min_span <= 0.0 or overlap >= 0.35 * min_span:
                return None

        cross_spans = sorted((b[2] - b[0]) if is_vertical else (b[3] - b[1]) for b in sub_boxes)
        along_spans = sorted((b[3] - b[1]) if is_vertical else (b[2] - b[0]) for b in sub_boxes)
        mid_idx = len(sub_boxes) // 2
        p75_idx = int(round(0.75 * (len(along_spans) - 1)))
        char_size = max(8.0, float(cross_spans[mid_idx]))
        along_ref = max(char_size, float(along_spans[p75_idx]))
        est_chars_per_line = max(1.0, along_ref / char_size)

        max_lines = max(1, min(cls.CHUNK_MAX_LINES, int(cls.CHUNK_TARGET_CHARS // est_chars_per_line)))

        # 优先在明显的大空白/段落分隔处（间距 > 1.5 * char_size）自然断开，再对每段均衡切分，
        # 避免单个分片横跨大片留白或插图浪费 patch 预算。
        para_gap_thr = 1.5 * char_size
        segments: list[list[tuple[int, int, int, int]]] = [[sub_boxes[0]]]
        for sb in sub_boxes[1:]:
            prev = segments[-1][-1]
            inter_gap = float((prev[0] - sb[2]) if is_vertical else (sb[1] - prev[3]))
            if inter_gap > para_gap_thr:
                segments.append([sb])
            else:
                segments[-1].append(sb)

        groups: list[list[tuple[int, int, int, int]]] = []
        for seg in segments:
            seg_n = len(seg)
            # 若整块只有 1 段，强制至少拆成 2 片以发挥分片意义；多段本身已自然拆开
            min_seg_chunks = 2 if len(segments) == 1 else 1
            seg_chunks = max(min_seg_chunks, int(math.ceil(seg_n / float(max_lines))))
            base, rem = divmod(seg_n, seg_chunks)
            cursor = 0
            for g_idx in range(seg_chunks):
                size = base + (1 if g_idx < rem else 0)
                groups.append(seg[cursor : cursor + size])
                cursor += size

        pad_along = max(2, int(round(0.12 * char_size)))
        pad_cross = max(2, int(round(0.25 * char_size)))
        raw_chunks: list[list[int]] = []
        for g_idx, grp in enumerate(groups):
            gx1 = min(b[0] for b in grp)
            gy1 = min(b[1] for b in grp)
            gx2 = max(b[2] for b in grp)
            gy2 = max(b[3] for b in grp)
            if is_vertical:
                gy1 = max(max(0, py1), gy1 - pad_along)
                gy2 = min(min(image_height, py2), gy2 + pad_along)
                if g_idx == 0:
                    gx2 = min(min(image_width, px2), gx2 + pad_cross)
                if g_idx == len(groups) - 1:
                    gx1 = max(max(0, px1), gx1 - pad_cross)
            else:
                gx1 = max(max(0, px1), gx1 - pad_along)
                gx2 = min(min(image_width, px2), gx2 + pad_along)
                if g_idx == 0:
                    gy1 = max(max(0, py1), gy1 - pad_cross)
                if g_idx == len(groups) - 1:
                    gy2 = min(min(image_height, py2), gy2 + pad_cross)
            raw_chunks.append([gx1, gy1, gx2, gy2])

        # 相邻分片接缝处理：常规窄缝/微重叠处取中点保证零像素重叠；大空白间隙最多各留 pad_cross 避免浪费 patch 预算
        for g_idx in range(len(raw_chunks) - 1):
            cur = raw_chunks[g_idx]
            nxt = raw_chunks[g_idx + 1]
            if is_vertical:
                gap = cur[0] - nxt[2]
                if gap > 2 * pad_cross:
                    cur[0] = max(0, cur[0] - pad_cross)
                    nxt[2] = min(image_width, nxt[2] + pad_cross)
                else:
                    mid_x = int(round(0.5 * (cur[0] + nxt[2])))
                    cur[0] = max(0, min(cur[2] - 2, mid_x))
                    nxt[2] = min(image_width, max(nxt[0] + 2, mid_x))
            else:
                gap = nxt[1] - cur[3]
                if gap > 2 * pad_cross:
                    cur[3] = min(image_height, cur[3] + pad_cross)
                    nxt[1] = max(0, nxt[1] - pad_cross)
                else:
                    mid_y = int(round(0.5 * (cur[3] + nxt[1])))
                    cur[3] = min(image_height, max(cur[1] + 2, mid_y))
                    nxt[1] = max(0, min(nxt[3] - 2, mid_y))

        final_boxes: list[tuple[int, int, int, int]] = []
        for cx1, cy1, cx2, cy2 in raw_chunks:
            if cx2 - cx1 < 2 or cy2 - cy1 < 2:
                return None
            final_boxes.append((cx1, cy1, cx2, cy2))
        return final_boxes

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

        valid_entries: list[tuple[int, Quadrilateral, str, int, int]] = []
        pil_crops: list[Image.Image] = []

        for idx, (q, direction) in enumerate(quadrilaterals):
            q.assigned_direction = direction
            x1 = max(int(np.floor(q.pts[:, 0].min())), 0)
            y1 = max(int(np.floor(q.pts[:, 1].min())), 0)
            x2 = min(int(np.ceil(q.pts[:, 0].max())) + 1, image_width)
            y2 = min(int(np.ceil(q.pts[:, 1].max())) + 1, image_height)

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
                    continue

            crop_start = len(pil_crops)
            chunk_boxes = self._plan_large_block_chunks(
                q,
                direction,
                (x1, y1, x2, y2),
                image_width,
                image_height,
            )
            if chunk_boxes is not None:
                for cx1, cy1, cx2, cy2 in chunk_boxes:
                    sub_img = image[cy1:cy2, cx1:cx2].copy()
                    if sub_img.size == 0:
                        sub_img = np.full((2, 2, 3), 255, dtype=np.uint8)
                    pil_crops.append(normalize_rgb_image(Image.fromarray(sub_img)))
                    self._cleanup_ocr_memory(sub_img)
                valid_entries.append((idx, q, direction, crop_start, len(chunk_boxes)))
                self.logger.info(
                    f"[Hayai OCR] Region {idx}: chunked {len(q.sub_textlines)} projected lines "
                    f"into {len(chunk_boxes)} crops"
                )
            else:
                region_img = image[y1:y2, x1:x2].copy()
                if region_img.size == 0:
                    region_img = np.full((2, 2, 3), 255, dtype=np.uint8)
                pil_crops.append(normalize_rgb_image(Image.fromarray(region_img)))
                valid_entries.append((idx, q, direction, crop_start, 1))
                self._cleanup_ocr_memory(region_img)

        if not valid_entries:
            return []

        texts, errors = self._recognize_batch(pil_crops)
        self._cleanup_batch_data(pil_crops)

        output_regions: List[Quadrilateral] = []
        color_targets: list[tuple[Quadrilateral, str]] = []

        for idx, q, direction, crop_start, crop_count in valid_entries:
            if crop_count == 1:
                text = texts[crop_start]
                err = errors[crop_start]
            else:
                chunk_texts = texts[crop_start : crop_start + crop_count]
                chunk_errs = errors[crop_start : crop_start + crop_count]
                if all(e is not None for e in chunk_errs):
                    text = ""
                    err = chunk_errs[0]
                else:
                    failed_cnt = sum(1 for e in chunk_errs if e is not None)
                    if failed_cnt > 0:
                        first_err = next(e for e in chunk_errs if e is not None)
                        self.logger.warning(
                            f"[Hayai OCR] Region {idx}: {failed_cnt}/{crop_count} chunks failed "
                            f"(first error: {first_err}); joining remaining chunks"
                        )
                    text = self._join_chunk_texts(chunk_texts)
                    err = None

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
