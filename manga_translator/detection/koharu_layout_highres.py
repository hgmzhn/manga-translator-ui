"""
Koharu Layout HighRes (RF-DETR Seg 2XL, 1920px) 漫画版面与文本实例分割检测器。
模型来源: https://huggingface.co/mayocream/koharu-layout-highres
包含白底左上角 Letterbox 预处理、单 query 消歧、去重/拟声词合并、
原图像素级字形掩码拟合、连体气泡切分及单字字号与方向估算。
"""

import json
import math
import os
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from safetensors.torch import load_file

from ..utils import (
    Quadrilateral,
    calc_conjoined_bubble_seam_px,
    get_page_resolution_scale,
    imwrite_unicode,
)
from .block_typography import analyze_block_typography, analyze_mask_2d
from .common import OfflineDetector


@dataclass
class _DetItem:
    label: str
    score: float
    bbox: np.ndarray  # shape (4,) float32 [x1, y1, x2, y2] in page coordinates
    mask_x: int
    mask_y: int
    mask: np.ndarray  # 2D uint8 (0 or 255) cropped to non-zero extent
    ink_x: int = 0
    ink_y: int = 0
    ink_mask: Optional[np.ndarray] = None  # 未膨胀的原图字形墨迹掩码，供单字字号与列/行数精准投影
    edge_clipped: bool = False  # 标记是否触及长图强制切分边界，防止残框在 NMS 中反杀完整框


class KoharuLayoutHighresDetector(OfflineDetector):
    """Koharu Layout HighRes (RF-DETR Seg 2XL) 实例分割检测器。

    原生输出 4 类目标：
      - 0: text (对白、旁白、标题等非拟声词文本)
      - 1: onomatopoeia (拟声词 SFX)
      - 2: bubble (对话/文本气泡)
      - 3: panel (分镜)

    特化能力：
      - 使用训练同款白底左上角 Letterbox（1920×1920）预处理，保持漫画宽高比；
      - CUDA 自动启用 BF16/FP16 optimize_for_inference，大幅降低显存并提速；
      - 内置完整版面后处理：单 query 消歧、同类 IoU + text 嵌套抑制、
        拟声词共享字形合并、原图像素级字形掩码拟合、连体气泡切分与单字字号/方向估算；
      - 原生支持 MTU 的 use_sfx_filter / sfx_filter_include_bubble_text 开关，
        无需开启 YOLO 辅助检测即可直接过滤拟声词并用自带 bubble 掩码保护气泡内文字。
    """

    supports_detection_rearrange = True
    supports_native_sfx_filter = True
    supports_native_bubble_mask = True
    supports_native_panels = True
    skip_yolo_obb_auxiliary = True

    _SUBDIR = "koharu_layout_highres"
    _MODEL_FILENAME = "koharu_layout_highres/model.safetensors"
    _CONFIG_FILENAME = "koharu_layout_highres/config.json"

    _MODEL_MAPPING = {
        "model": {
            "url": [
                "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/koharu-layout-highres/model.safetensors",
                "https://hf-mirror.com/mayocream/koharu-layout-highres/resolve/main/model.safetensors",
                "https://huggingface.co/mayocream/koharu-layout-highres/resolve/main/model.safetensors",
            ],
            "hash": "03de2f77281974f5084cdd8652ace2b55dc15ac0378aed66654e62537cdda255",
            "file": _MODEL_FILENAME,
        },
        "config": {
            "url": [
                "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/koharu-layout-highres/config.json",
                "https://hf-mirror.com/mayocream/koharu-layout-highres/resolve/main/config.json",
                "https://huggingface.co/mayocream/koharu-layout-highres/resolve/main/config.json",
            ],
            "hash": "ef4697d18fcdab4e9237e1e6890ea6e7efe4efa063f0088e3600e43fb72a7c29",
            "file": _CONFIG_FILENAME,
        },
    }

    _DEFAULT_CLASSES: Dict[int, str] = {
        0: "text",
        1: "onomatopoeia",
        2: "bubble",
        3: "panel",
    }

    # 默认后处理阈值参数
    _DEFAULT_ONOMATOPOEIA_MIN_CONF = 0.40
    _DEFAULT_BUBBLE_CONF = 0.40
    _DEFAULT_PANEL_CONF = 0.40
    _DEFAULT_NMS_IOU = 0.50
    _NESTED_SUPPRESS_RATIO = 0.80
    _SFX_SHARED_GLYPHS_RATIO = 0.50
    _STRIP_FLAT_STEP = 25
    _STRIP_FLAT_MARGIN = 5
    _STRIP_MIN_GUTTER = 30
    _STRIP_ASPECT_THRESHOLD = 3.0
    _STRIP_TAIL_MERGE_RATIO = 1.15
    _IN_BUBBLE_RATIO = 0.50  # 连体气泡归属判定阈值
    _SFX_EXEMPT_RAW_IN_BUBBLE_RATIO = 0.85  # 拟声词免过滤：原气泡掩码内字形掩码占比下限
    _SFX_EXEMPT_TOL_IN_BUBBLE_RATIO = 0.92  # 拟声词免过滤：边缘容差气泡掩码内字形掩码占比下限
    _SFX_BUBBLE_EDGE_TOL_PX_1024 = 4.0  # 气泡边缘容差半径（按 1024px 基准缩放，吸收 480->1920 掩码量化误差）
    _PAPER_TOLERANCE = 32
    _PLAIN_PAPER_RATIO = 0.99
    _WAIST_NOTCH_RATIO = 0.04
    _WAIST_SIDE_RATIO = 0.90

    _IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
    _IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)

    def __init__(self, *args, **kwargs):
        os.makedirs(self.model_dir, exist_ok=True)
        os.makedirs(self._get_file_path(self._SUBDIR), exist_ok=True)
        super().__init__(*args, **kwargs)

        self.input_size: int = 1920
        self.num_select: int = 160
        self.class_id_to_label: Dict[int, str] = dict(self._DEFAULT_CLASSES)
        self.device: str = "cpu"
        self.torch_device: torch.device = torch.device("cpu")
        self.infer_dtype: torch.dtype = torch.float32
        self.model: Optional[Any] = None
        self._forward_model: Optional[Any] = None
        self._mean_tensor: Optional[torch.Tensor] = None
        self._std_tensor: Optional[torch.Tensor] = None
        self._last_bubble_mask: Optional[np.ndarray] = None
        self._last_bubble_seams: Optional[List[Tuple[int, int, np.ndarray]]] = None
        self._last_panels: Optional[List[Tuple[float, float, float, float]]] = None

    def take_last_bubble_mask(self) -> Optional[np.ndarray]:
        """取出最近一次检测产出的气泡掩码（与原图同尺寸 uint8 0/255）并清空缓存。"""
        mask = self._last_bubble_mask
        self._last_bubble_mask = None
        return mask

    def take_last_bubble_seams(self) -> Optional[List[Tuple[int, int, np.ndarray]]]:
        """取出最近一次连体气泡切分显式刻出的人工切缝裁剪列表 [(x0, y0, uint8_mask), ...] 并清空缓存。"""
        seams = self._last_bubble_seams
        self._last_bubble_seams = None
        return seams

    def take_last_panels(self) -> Optional[List[Tuple[float, float, float, float]]]:
        """取出最近一次检测产出的分镜框列表 [(x1, y1, x2, y2), ...] 并清空缓存。"""
        panels = self._last_panels
        self._last_panels = None
        return panels

    def _resolve_device(self, device: str) -> torch.device:
        requested = (device or "cpu").lower()
        if requested.startswith("cuda"):
            if torch.cuda.is_available():
                return torch.device(device)
            self.logger.warning("Koharu Layout HighRes: CUDA requested but unavailable; falling back to CPU")
        elif requested.startswith("mps"):
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                return torch.device("mps")
            self.logger.warning("Koharu Layout HighRes: MPS requested but unavailable; falling back to CPU")
        return torch.device("cpu")

    def _is_rocm(self) -> bool:
        return self.torch_device.type == "cuda" and bool(getattr(torch.version, "hip", None))

    @staticmethod
    def _is_oom_error(exc: BaseException) -> bool:
        for attr in (
            getattr(torch, "OutOfMemoryError", None),
            getattr(getattr(torch, "cuda", None), "OutOfMemoryError", None),
        ):
            if isinstance(attr, type) and isinstance(exc, attr):
                return True
        return "out of memory" in str(exc).lower()

    def _select_infer_dtype(self) -> torch.dtype:
        if self.torch_device.type != "cuda":
            return torch.float32
        env_dtype = os.environ.get("MANGA_KOHARU_DTYPE", "").strip().lower()
        if env_dtype in ("fp32", "float32"):
            return torch.float32
        if env_dtype in ("fp16", "float16"):
            return torch.float16
        if env_dtype in ("bf16", "bfloat16"):
            return torch.bfloat16
        if env_dtype:
            self.logger.warning(f"Koharu Layout HighRes: ignoring invalid MANGA_KOHARU_DTYPE={env_dtype!r}")
        return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16

    def _load_model_config(self) -> None:
        config_path = self._get_file_path(self._CONFIG_FILENAME)
        if not os.path.exists(config_path):
            return
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg.get("resolution"), (int, float)) and int(cfg["resolution"]) > 0:
                self.input_size = int(cfg["resolution"])
            if isinstance(cfg.get("num_select"), (int, float)) and int(cfg["num_select"]) > 0:
                self.num_select = int(cfg["num_select"])
            classes = cfg.get("classes")
            if isinstance(classes, dict) and classes:
                self.class_id_to_label = {int(k): str(v) for k, v in classes.items()}
        except Exception as exc:
            self.logger.warning(f"Koharu Layout HighRes: failed to parse config.json, using defaults: {exc}")

    async def _load(self, device: str):
        weights_path = self._get_file_path(self._MODEL_FILENAME)
        if not os.path.exists(weights_path):
            raise FileNotFoundError(f"Koharu Layout HighRes weights not found: {weights_path}")

        self._load_model_config()
        self.torch_device = self._resolve_device(device)
        self.device = str(self.torch_device)

        self.infer_dtype = self._select_infer_dtype()

        if self.model is None:
            from rfdetr import RFDETRSeg2XLarge
            from rfdetr.config import PretrainWeightsCompatibilityWarning

            class_names = [
                self.class_id_to_label[i]
                for i in sorted(self.class_id_to_label.keys())
            ]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", PretrainWeightsCompatibilityWarning)
                model = RFDETRSeg2XLarge(
                    pretrain_weights=None,
                    resolution=self.input_size,
                    num_select=self.num_select,
                    num_classes=len(class_names),
                    device=self.device,
                )
            state_dict = load_file(weights_path, device="cpu")
            incompatible = model.model.model.load_state_dict(state_dict, strict=True)
            if incompatible.missing_keys or incompatible.unexpected_keys:
                raise RuntimeError(
                    f"Koharu Layout HighRes incompatible weights: "
                    f"missing={len(incompatible.missing_keys)}, unexpected={len(incompatible.unexpected_keys)}"
                )
            model.model.class_names = class_names
            model.model.model.to(self.torch_device).eval()

            if self.infer_dtype != torch.float32:
                try:
                    model.optimize_for_inference(compile=False, dtype=self.infer_dtype)
                    self._forward_model = model.model.inference_model
                    # 将原始 FP32 权重挪回 CPU，释放重复显存，同时保留半精度异常/溢出回退能力
                    if self.torch_device.type == "cuda":
                        model.model.model.to("cpu")
                        try:
                            torch.cuda.empty_cache()
                        except Exception:
                            pass
                except RuntimeError as exc:
                    if self._is_oom_error(exc):
                        raise
                    self.logger.warning(
                        f"Koharu Layout HighRes: optimize_for_inference failed in {self.infer_dtype} ({exc}), "
                        f"falling back to FP32"
                    )
                    try:
                        model.remove_optimized_model()
                    except Exception:
                        pass
                    self.infer_dtype = torch.float32
                    if self.torch_device.type == "cuda":
                        try:
                            torch.cuda.empty_cache()
                        except Exception:
                            pass
                    self._forward_model = model.model.model.to(self.torch_device).eval()
            else:
                self._forward_model = model.model.model

            self.model = model
        else:
            self._forward_model.to(self.torch_device).eval()

        self._mean_tensor = torch.tensor(
            [0.485, 0.456, 0.406], device=self.torch_device, dtype=torch.float32
        ).view(1, 3, 1, 1)
        self._std_tensor = torch.tensor(
            [0.229, 0.224, 0.225], device=self.torch_device, dtype=torch.float32
        ).view(1, 3, 1, 1)

        backend = "ROCm" if self._is_rocm() else self.torch_device.type.upper()
        self.logger.info(
            f"Koharu Layout HighRes: loaded in {backend} mode "
            f"(resolution={self.input_size}, dtype={self.infer_dtype})"
        )

    async def _unload(self):
        self.model = None
        self._forward_model = None
        self._mean_tensor = None
        self._std_tensor = None
        self._last_bubble_mask = None
        self._last_bubble_seams = None
        self._last_panels = None
        if torch.cuda.is_available():
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass

    def _fallback_to_fp32(self, reason: str = "non-finite outputs detected") -> None:
        """半精度（旧 N 卡 FP16 或 ROCm 半精度异常）出现 NaN/Inf 或运行时报错时自动切回 FP32 兜底。"""
        if self.infer_dtype == torch.float32 or self.model is None:
            return
        prev_dtype = self.infer_dtype
        self.logger.warning(
            f"Koharu Layout HighRes: {reason} in {prev_dtype}, falling back to FP32"
        )
        self._forward_model = None
        try:
            self.model.remove_optimized_model()
        except Exception:
            pass
        if self.torch_device.type == "cuda":
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
        self._forward_model = self.model.model.model.to(self.torch_device).eval()
        self.infer_dtype = torch.float32

    def _get_rearrange_target_size(self, detect_size: int) -> int:
        return int(getattr(self, "input_size", detect_size))

    def _should_rearrange_before_border(
        self,
        image: np.ndarray,
        detect_size: int,
        det_rearrange_min_effective_short_side: float = 341.0,
    ) -> bool:
        if image is None or getattr(image, "ndim", 0) < 2:
            return False
        return self._needs_long_strip_slicing(
            int(image.shape[0]),
            int(image.shape[1]),
            det_rearrange_min_effective_short_side=det_rearrange_min_effective_short_side,
        )

    # ------------------------------------------------------------------
    # 预处理与网络前向（白底左上角 Letterbox）
    # ------------------------------------------------------------------

    def _preprocess_letterbox(self, image_rgb: np.ndarray) -> torch.Tensor:
        h, w = image_rgb.shape[:2]
        res = self.input_size
        scale = float(res) / float(max(h, w))
        new_h = max(1, int(round(h * scale)))
        new_w = max(1, int(round(w * scale)))
        new_h = min(new_h, res)
        new_w = min(new_w, res)

        if (new_h, new_w) == (h, w):
            resized = image_rgb
        else:
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
            resized = cv2.resize(image_rgb, (new_w, new_h), interpolation=interp)

        canvas = np.full((res, res, 3), 255, dtype=np.uint8)
        canvas[:new_h, :new_w] = resized

        # 只传 uint8 (11MB) 上设备并在设备端归一化，避免 CPU 端 44MB float32 拷贝
        tensor = torch.from_numpy(canvas).to(device=self.torch_device, non_blocking=True)
        tensor = tensor.permute(2, 0, 1).unsqueeze(0).to(dtype=torch.float32).div_(255.0)
        if self._mean_tensor is not None and self._std_tensor is not None:
            tensor.sub_(self._mean_tensor).div_(self._std_tensor)
        else:
            mean = torch.from_numpy(self._IMAGENET_MEAN).to(device=self.torch_device).unsqueeze(0)
            std = torch.from_numpy(self._IMAGENET_STD).to(device=self.torch_device).unsqueeze(0)
            tensor.sub_(mean).div_(std)
        return tensor.to(dtype=self.infer_dtype)

    @staticmethod
    def _unpack_forward_output(output: Any) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        if isinstance(output, dict):
            return output["pred_boxes"], output["pred_logits"], output["pred_masks"]
        if isinstance(output, (tuple, list)) and len(output) >= 3:
            return output[0], output[1], output[2]
        raise RuntimeError(f"Unexpected RF-DETR forward output type: {type(output)}")

    @staticmethod
    def _one_label_per_query(
        queries: np.ndarray,
        labels: np.ndarray,
        scores: np.ndarray,
        text_class_id: int = 0,
        sfx_class_id: int = 1,
    ) -> List[int]:
        """每个 query 只保留 1 个类别（输入已按 score 降序排列）。

        同一 query 同时命中 text 与 onomatopoeia 时默认优先保留 text；
        但如果 onomatopoeia 置信度压倒性高于 text（sfx >= 1.5 * text 且 text < 0.50，
        如独立拟声词 text=0.28 / sfx=0.62），则保留拟声词身份，确保原生拟声词过滤准确生效。
        """
        chosen: Dict[int, int] = {}
        for idx, (q, lbl, sc) in enumerate(zip(queries.tolist(), labels.tolist(), scores.tolist())):
            if q not in chosen:
                chosen[q] = idx
            elif lbl == text_class_id:
                prev_idx = chosen[q]
                prev_lbl = int(labels[prev_idx])
                if prev_lbl != sfx_class_id:
                    continue
                prev_sc = float(scores[prev_idx])
                if prev_sc >= 1.5 * sc and sc < 0.50:
                    continue
                chosen[q] = idx
        return sorted(chosen.values())

    def _predict_patch_items(
        self,
        image_rgb: np.ndarray,
        text_thr: float,
        sfx_thr: float,
        bubble_thr: float,
        need_bubbles: bool,
        panel_thr: float = 0.40,
        need_panels: bool = False,
    ) -> List[_DetItem]:
        if self._forward_model is None:
            raise RuntimeError("Koharu Layout HighRes model is not loaded")

        img_h, img_w = image_rgb.shape[:2]
        square = max(img_h, img_w)
        pixel_values = self._preprocess_letterbox(image_rgb)

        with torch.inference_mode():
            try:
                raw_out = self._forward_model(pixel_values)
                pred_boxes, pred_logits, pred_masks = self._unpack_forward_output(raw_out)
            except RuntimeError as exc:
                if self.infer_dtype == torch.float32 or self._is_oom_error(exc):
                    raise
                self._fallback_to_fp32(reason=f"runtime error ({exc})")
                raw_out = self._forward_model(pixel_values.to(dtype=torch.float32))
                pred_boxes, pred_logits, pred_masks = self._unpack_forward_output(raw_out)

            # 半精度（旧 N 卡 FP16 / ROCm 驱动异常）若出现 NaN/Inf，自动切回 FP32 重跑一次
            if self.infer_dtype != torch.float32 and not bool(
                (
                    torch.isfinite(pred_logits).all()
                    & torch.isfinite(pred_boxes).all()
                    & torch.isfinite(pred_masks).all()
                ).item()
            ):
                del raw_out, pred_boxes, pred_logits, pred_masks
                self._fallback_to_fp32()
                raw_out = self._forward_model(pixel_values.to(dtype=torch.float32))
                pred_boxes, pred_logits, pred_masks = self._unpack_forward_output(raw_out)

            logits = pred_logits.float()
            boxes_all = pred_boxes.float()
            num_classes_with_bg = int(logits.shape[-1])

            probs = logits.sigmoid().reshape(1, -1)
            k = min(int(self.num_select), int(probs.shape[1]))
            top_scores, top_indexes = torch.topk(probs, k, dim=1, largest=True, sorted=True)
            scores = top_scores[0]
            indexes = top_indexes[0]
            query_indexes = torch.div(indexes, num_classes_with_bg, rounding_mode="floor")
            labels = torch.remainder(indexes, num_classes_with_bg)

            # 0=text, 1=onomatopoeia, 2=bubble, 3=panel, 4=__background__
            thr_list = [
                float(text_thr),
                float(sfx_thr),
                float(bubble_thr) if need_bubbles else 2.0,
                float(panel_thr) if need_panels else 2.0,
            ]
            while len(thr_list) < num_classes_with_bg:
                thr_list.append(2.0)
            thr_tensor = torch.tensor(thr_list, device=scores.device, dtype=scores.dtype)
            keep_mask = scores > thr_tensor[labels]
            selected = torch.nonzero(keep_mask, as_tuple=False).reshape(-1)
            if selected.numel() == 0:
                return []

            scores_sel = scores[selected]
            labels_sel = labels[selected]
            queries_sel = query_indexes[selected]

            boxes_cxcywh = boxes_all[0, queries_sel]
            cx_cy = boxes_cxcywh[:, :2]
            half_wh = boxes_cxcywh[:, 2:] * 0.5
            boxes_xyxy = torch.cat([cx_cy - half_wh, cx_cy + half_wh], dim=1) * float(square)

            scores_np = scores_sel.detach().cpu().numpy().astype(np.float32)
            labels_np = labels_sel.detach().cpu().numpy().astype(np.int64)
            queries_np = queries_sel.detach().cpu().numpy().astype(np.int64)
            boxes_np = boxes_xyxy.detach().cpu().numpy().astype(np.float32)

            kept_indices = self._one_label_per_query(queries_np, labels_np, scores_np, text_class_id=0, sfx_class_id=1)
            if not kept_indices:
                return []

            items: List[_DetItem] = []
            # 在 GPU 上完成 480x480 -> (square, square) 插值、二值化与非零包围盒裁切
            # （单次同步读取 has_any 与四边界），仅将紧凑小块拷回 CPU；
            # panel 只需 bbox 供分镜排序，直接跳过掩码插值，零额外显存/耗时开销。
            # ROCm 下掩码双线性插值统一使用 FP32，避开半精度插值核潜在兼容性问题；CUDA 保持原精度
            mask_interp_dtype = (
                self.infer_dtype if (self.torch_device.type == "cuda" and not self._is_rocm()) else torch.float32
            )
            for idx in kept_indices:
                lbl_id = int(labels_np[idx])
                label_name = self.class_id_to_label.get(lbl_id)
                if label_name not in ("text", "onomatopoeia", "bubble", "panel"):
                    continue

                bbox = boxes_np[idx].copy()
                bbox[0] = np.clip(bbox[0], 0.0, float(img_w))
                bbox[1] = np.clip(bbox[1], 0.0, float(img_h))
                bbox[2] = np.clip(bbox[2], 0.0, float(img_w))
                bbox[3] = np.clip(bbox[3], 0.0, float(img_h))
                if bbox[2] - bbox[0] < 1.0 or bbox[3] - bbox[1] < 1.0:
                    continue

                if label_name == "panel":
                    items.append(
                        _DetItem(
                            label=label_name,
                            score=float(scores_np[idx]),
                            bbox=bbox,
                            mask_x=0,
                            mask_y=0,
                            mask=np.zeros((0, 0), dtype=np.uint8),
                        )
                    )
                    continue

                q_idx = int(queries_np[idx])
                raw_m = pred_masks[0, q_idx : q_idx + 1].unsqueeze(0).to(dtype=mask_interp_dtype)
                up_m = F.interpolate(raw_m, size=(square, square), mode="bilinear", align_corners=False)[
                    0, 0, :img_h, :img_w
                ]
                mask_bin = up_m > 0.0
                row_any = mask_bin.any(dim=1)
                col_any = mask_bin.any(dim=0)
                row_i = row_any.to(torch.int8)
                col_i = col_any.to(torch.int8)
                meta = torch.stack(
                    [
                        row_any.any().to(torch.int64),
                        col_i.argmax(),
                        row_i.argmax(),
                        img_w - col_i.flip(0).argmax(),
                        img_h - row_i.flip(0).argmax(),
                    ]
                ).tolist()
                if meta[0] == 0:
                    x0, y0 = int(np.floor(bbox[0])), int(np.floor(bbox[1]))
                    x1 = min(img_w, max(x0 + 1, int(np.ceil(bbox[2]))))
                    y1 = min(img_h, max(y0 + 1, int(np.ceil(bbox[3]))))
                    cropped = np.full((y1 - y0, x1 - x0), 255, dtype=np.uint8)
                else:
                    x0, y0, x1, y1 = int(meta[1]), int(meta[2]), int(meta[3]), int(meta[4])
                    cropped = (mask_bin[y0:y1, x0:x1].to(torch.uint8) * 255).detach().cpu().numpy()

                items.append(
                    _DetItem(
                        label=label_name,
                        score=float(scores_np[idx]),
                        bbox=bbox,
                        mask_x=x0,
                        mask_y=y0,
                        mask=cropped,
                    )
                )

        return items

    # ------------------------------------------------------------------
    # 后处理：去重、字形掩码去噪补洞、拟声词合并、气泡归属、单字字号估算
    # ------------------------------------------------------------------

    @staticmethod
    def _box_area(bbox: np.ndarray) -> float:
        return max(0.0, float(bbox[2] - bbox[0])) * max(0.0, float(bbox[3] - bbox[1]))

    @classmethod
    def _box_overlap(cls, a: np.ndarray, b: np.ndarray) -> Tuple[float, float]:
        """返回 (IoU, 较小框被另一个框包含的比例)。"""
        inter_w = max(0.0, float(min(a[2], b[2]) - max(a[0], b[0])))
        inter_h = max(0.0, float(min(a[3], b[3]) - max(a[1], b[1])))
        inter = inter_w * inter_h
        if inter <= 0.0:
            return 0.0, 0.0
        area_a = cls._box_area(a)
        area_b = cls._box_area(b)
        union = area_a + area_b - inter
        smaller = min(area_a, area_b)
        return (inter / union if union > 0.0 else 0.0), (inter / smaller if smaller > 0.0 else 0.0)

    @classmethod
    def _suppress_duplicates(cls, items: List[_DetItem], iou_thr: float) -> List[_DetItem]:
        """同类 IoU >= iou_thr 抑制低分重复框；text 额外应用 nested >= 0.8 抑制；
        非切边完整框始终优先于长图强制切边残框，避免半截残框反杀完整框；
        onomatopoeia 留给 _merge_onomatopoeia 按共享字形合并。
        """
        if len(items) <= 1:
            return items
        ranked = sorted(
            range(len(items)),
            key=lambda i: (0 if items[i].edge_clipped else 1, items[i].score),
            reverse=True,
        )
        kept: List[int] = []
        for idx in ranked:
            cand = items[idx]
            is_dup = False
            if cand.label != "onomatopoeia":
                for k_idx in kept:
                    other = items[k_idx]
                    if other.label != cand.label:
                        continue
                    iou, nested = cls._box_overlap(other.bbox, cand.bbox)
                    if iou >= iou_thr or (cand.label == "text" and nested >= cls._NESTED_SUPPRESS_RATIO):
                        is_dup = True
                        break
            if not is_dup:
                kept.append(idx)
        kept_set = set(kept)
        return [item for i, item in enumerate(items) if i in kept_set]

    @staticmethod
    def _fill_mask_holes(mask_u8: np.ndarray) -> np.ndarray:
        """4-连通填充二值掩码中不触及边界的内部封闭洞。"""
        if mask_u8.size == 0:
            return mask_u8
        padded = cv2.copyMakeBorder(mask_u8, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        flood = padded.copy()
        ff_mask = np.zeros((padded.shape[0] + 2, padded.shape[1] + 2), dtype=np.uint8)
        cv2.floodFill(flood, ff_mask, (0, 0), 255)
        holes = cv2.bitwise_not(flood)
        return cv2.bitwise_or(padded, holes)[1:-1, 1:-1]

    @staticmethod
    def _rect_dilate_bin(mask_u8: np.ndarray, radius: int) -> np.ndarray:
        """O(1)/像素的矩形核（L∞ 范数）二值膨胀，数学等价于 MORPH_RECT dilate。"""
        if radius <= 0 or mask_u8.size == 0:
            return mask_u8 > 0
        ksize = 2 * radius + 1
        src = (mask_u8 > 0).astype(np.uint8)
        return cv2.boxFilter(src, cv2.CV_32S, (ksize, ksize), normalize=False, borderType=cv2.BORDER_CONSTANT) > 0

    @staticmethod
    def _rect_close_bin(mask_u8: np.ndarray, radius: int) -> np.ndarray:
        """O(1)/像素的矩形核（L∞ 范数）二值闭运算（先膨胀再腐蚀）。"""
        if radius <= 0 or mask_u8.size == 0:
            return mask_u8
        ksize = 2 * radius + 1
        src = (mask_u8 > 0).astype(np.uint8)
        dilated = (
            cv2.boxFilter(src, cv2.CV_32S, (ksize, ksize), normalize=False, borderType=cv2.BORDER_CONSTANT) > 0
        )
        inv = (~dilated).astype(np.uint8)
        eroded = (
            cv2.boxFilter(inv, cv2.CV_32S, (ksize, ksize), normalize=False, borderType=cv2.BORDER_CONSTANT) == 0
        )
        return np.where(eroded, np.uint8(255), np.uint8(0))

    @classmethod
    def _build_closed_block(
        cls,
        mask_u8: np.ndarray,
        mask_x: int,
        mask_y: int,
        img_h: int,
        img_w: int,
        radius: int,
    ) -> Tuple[np.ndarray, int, int]:
        """对字形掩码做 L∞ 闭运算并填洞，得到连续文本块包络。"""
        if mask_u8.size == 0 or radius <= 0:
            return mask_u8, mask_x, mask_y
        pad = 2 * radius
        padded = cv2.copyMakeBorder(mask_u8, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
        closed = cls._rect_close_bin(padded, radius)
        closed = cls._fill_mask_holes(closed)

        pad_x = mask_x - pad
        pad_y = mask_y - pad
        src_x0 = max(0, -pad_x)
        src_y0 = max(0, -pad_y)
        src_x1 = min(closed.shape[1], img_w - pad_x)
        src_y1 = min(closed.shape[0], img_h - pad_y)
        if src_x1 <= src_x0 or src_y1 <= src_y0:
            return mask_u8, mask_x, mask_y
        valid = closed[src_y0:src_y1, src_x0:src_x1]
        ys, xs = np.nonzero(valid)
        if ys.size == 0:
            return mask_u8, mask_x, mask_y
        lx0, lx1 = int(xs.min()), int(xs.max()) + 1
        ly0, ly1 = int(ys.min()), int(ys.max()) + 1
        return valid[ly0:ly1, lx0:lx1].copy(), pad_x + src_x0 + lx0, pad_y + src_y0 + ly0

    @classmethod
    def _determine_light_ink(
        cls,
        dark: np.ndarray,
        inside: np.ndarray,
        bx0_c: int,
        by0_c: int,
        bx1_c: int,
        by1_c: int,
        reach: int,
        scale_ref: float,
        bubble_crop: Optional[np.ndarray] = None,
    ) -> bool:
        """基于紧贴文本的局部背景（优先限定在所属气泡内部）判定深底白字 vs 白底黑字，
        避免白气泡位于暗色调分镜时因采样到气泡外暗背景而发生极性反相。
        """
        crop_h, crop_w = dark.shape[:2]
        in_bbox = np.zeros((crop_h, crop_w), dtype=bool)
        if bx1_c > bx0_c and by1_c > by0_c:
            in_bbox[by0_c:by1_c, bx0_c:bx1_c] = True

        ring_r = max(3, min(int(reach), max(3, int(round(4.0 * scale_ref)))))
        union_u8 = np.where(inside | in_bbox, np.uint8(255), np.uint8(0))
        tight_ring = cls._rect_dilate_bin(union_u8, ring_r) & (~(inside | in_bbox))
        inner_bg = in_bbox & (~inside)
        local_bg = tight_ring | inner_bg

        # 1. 文本主体位于气泡掩码内（覆盖 >= 70%）时，仅在气泡内局部背景统计极性
        if bubble_crop is not None and bubble_crop.shape == dark.shape:
            inside_cnt = int(np.count_nonzero(inside))
            if inside_cnt > 0:
                in_bubble_cnt = int(np.count_nonzero(inside & bubble_crop))
                if float(in_bubble_cnt) >= 0.70 * float(inside_cnt):
                    bubble_bg = bubble_crop & local_bg
                    bg_cnt = int(np.count_nonzero(bubble_bg))
                    if bg_cnt >= 16:
                        dark_bg = int(np.count_nonzero(dark & bubble_bg))
                        return (2 * dark_bg) > bg_cnt
                    bubble_box = bubble_crop & (in_bbox if np.any(in_bbox) else inside)
                    bb_cnt = int(np.count_nonzero(bubble_box))
                    if bb_cnt > 0:
                        dark_bb = int(np.count_nonzero(dark & bubble_box))
                        return (2 * dark_bb) > bb_cnt

        # 2. 无气泡掩码或气泡外文本：用紧贴文本 2~4px 窄环 + 框内纸底占比联合判定
        box_mask = in_bbox if np.any(in_bbox) else inside
        box_cnt = int(np.count_nonzero(box_mask))
        dark_box_ratio = (
            float(np.count_nonzero(dark & box_mask)) / float(box_cnt)
            if box_cnt > 0
            else 0.0
        )

        bg_cnt = int(np.count_nonzero(local_bg))
        if bg_cnt >= 16:
            dark_ring_ratio = float(np.count_nonzero(dark & local_bg)) / float(bg_cnt)
            # 窄环若蹭到极窄气泡黑边（环偏暗但框内超过 65% 为亮纸底），以框内纸底为准；
            # 但当外环超过 80% 明确为亮/暗纯底（如超粗黑字落在白底上）时，保留外环判定。
            if dark_box_ratio < 0.35 and dark_ring_ratio < 0.85:
                return False
            if dark_box_ratio > 0.65 and dark_ring_ratio > 0.20:
                return True
            return dark_ring_ratio > 0.5

        return dark_box_ratio > 0.5

    @classmethod
    def _extract_page_ink(
        cls,
        block_mask: np.ndarray,
        blk_x: int,
        blk_y: int,
        bbox: np.ndarray,
        image_rgb: np.ndarray,
        reach: int,
        bubble_mask: Optional[np.ndarray] = None,
    ) -> Optional[Tuple[np.ndarray, int, int, Optional[Tuple[int, int, int, int]]]]:
        """在原图局部裁剪区做单次 Otsu 阈值分割（自动适配白底黑字 / 深底白字）：
        1. 拉回被 RF-DETR 掩码在边缘截断的笔画末端（连通块须在 reach 内终止，防止蔓延到边框/画线）；
        2. 在纯色纸底（气泡/白底）上补回被 RF-DETR 漏掉的细笔画（如“一”/标点）与被框半截的字形，
           并返回反向扩展 bbox 所需的 held_extent。
        """
        img_h, img_w = image_rgb.shape[:2]
        blk_h, blk_w = block_mask.shape[:2]
        if blk_h == 0 or blk_w == 0:
            return None

        bx0 = max(0, int(np.floor(float(bbox[0]))))
        by0 = max(0, int(np.floor(float(bbox[1]))))
        bx1 = min(img_w, max(bx0 + 1, int(np.ceil(float(bbox[2])))))
        by1 = min(img_h, max(by0 + 1, int(np.ceil(float(bbox[3])))))
        line = min(bx1 - bx0, by1 - by0)
        if line <= 0:
            return None

        # 仅沿文字行进方向外扩 lined，跨行方向保持适度留白，避免宽多列气泡无谓吃进远处暗背景
        scale_ref = get_page_resolution_scale(img_h, img_w)
        pad_reach = reach + 1
        side_pad = max(pad_reach, min(line, int(round(36.0 * scale_ref))))
        is_vertical = (by1 - by0) >= (bx1 - bx0)
        if is_vertical:
            lined = (bx0, max(0, by0 - line), bx1, min(img_h, by1 + line))
            lined_head = (bx0, lined[1], bx1, by1)
            lined_tail = (bx0, by0, bx1, lined[3])
            left = max(0, min(blk_x - pad_reach, bx0 - side_pad))
            right = min(img_w, max(blk_x + blk_w + pad_reach, bx1 + side_pad))
            top = max(0, min(blk_y - pad_reach, lined[1] - pad_reach))
            bottom = min(img_h, max(blk_y + blk_h + pad_reach, lined[3] + pad_reach))
        else:
            lined = (max(0, bx0 - line), by0, min(img_w, bx1 + line), by1)
            lined_head = (lined[0], by0, bx1, by1)
            lined_tail = (bx0, by0, lined[2], by1)
            left = max(0, min(blk_x - pad_reach, lined[0] - pad_reach))
            right = min(img_w, max(blk_x + blk_w + pad_reach, lined[2] + pad_reach))
            top = max(0, min(blk_y - pad_reach, by0 - side_pad))
            bottom = min(img_h, max(blk_y + blk_h + pad_reach, by1 + side_pad))
        crop_w, crop_h = right - left, bottom - top
        if crop_w <= 0 or crop_h <= 0:
            return None

        raw_crop = image_rgb[top:bottom, left:right]
        if raw_crop.ndim == 2:
            gray = raw_crop
            crop_rgb = np.stack([raw_crop, raw_crop, raw_crop], axis=-1)
        else:
            crop_rgb = raw_crop[:, :, :3]
            gray = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2GRAY)

        # Otsu 仅在 block ∪ bbox 内求阈值，避免远处大块画面暗部干扰弱对比度文字
        reg_x0 = max(left, min(bx0, blk_x)) - left
        reg_y0 = max(top, min(by0, blk_y)) - top
        reg_x1 = min(right, max(bx1, blk_x + blk_w)) - left
        reg_y1 = min(bottom, max(by1, blk_y + blk_h)) - top
        region_gray = gray[reg_y0:reg_y1, reg_x0:reg_x1]
        if region_gray.size == 0 or int(region_gray.min()) == int(region_gray.max()):
            return None

        otsu_thr, _ = cv2.threshold(region_gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
        dark = gray <= otsu_thr

        inside = np.zeros((crop_h, crop_w), dtype=bool)
        ox, oy = blk_x - left, blk_y - top
        inside[oy : oy + blk_h, ox : ox + blk_w] = block_mask > 0
        inside_u8 = np.where(inside, np.uint8(255), np.uint8(0))

        bubble_crop = None
        if (
            bubble_mask is not None
            and getattr(bubble_mask, "ndim", 0) >= 2
            and bubble_mask.shape[0] >= bottom
            and bubble_mask.shape[1] >= right
        ):
            bubble_crop = bubble_mask[top:bottom, left:right] > 0

        light_ink = cls._determine_light_ink(
            dark=dark,
            inside=inside,
            bx0_c=bx0 - left,
            by0_c=by0 - top,
            bx1_c=bx1 - left,
            by1_c=by1 - top,
            reach=reach,
            scale_ref=scale_ref,
            bubble_crop=bubble_crop,
        )

        all_ink_bool = (~dark) if light_ink else dark
        all_ink_u8 = np.where(all_ink_bool, np.uint8(255), np.uint8(0))

        # 1. 拉回 block 边缘被截断且在 reach 内终止的字形末端
        near = cls._rect_dilate_bin(inside_u8, reach)
        ring_u8 = np.where(near & (~inside) & all_ink_bool, np.uint8(255), np.uint8(0))

        cut_off = np.zeros((crop_h, crop_w), dtype=bool)
        ring_n, ring_labels = cv2.connectedComponents(ring_u8, connectivity=8)
        if ring_n > 1:
            k3 = np.ones((3, 3), dtype=np.uint8)
            joins_zone = cv2.dilate(np.where(inside & all_ink_bool, np.uint8(255), np.uint8(0)), k3) > 0
            outside_near_zone = cv2.dilate(np.where(~near, np.uint8(255), np.uint8(0)), k3) > 0
            outside_near_zone[0, :] = True
            outside_near_zone[-1, :] = True
            outside_near_zone[:, 0] = True
            outside_near_zone[:, -1] = True

            join_vals = ring_labels[joins_zone]
            if join_vals.size > 0:
                lut = np.bincount(join_vals, minlength=ring_n) > 0
                lut[0] = False
                if np.any(lut):
                    run_vals = ring_labels[outside_near_zone]
                    if run_vals.size > 0:
                        lut[np.bincount(run_vals, minlength=ring_n) > 0] = False
                    if np.any(lut):
                        cut_off = lut[ring_labels]

        # 2. 纯色纸底（气泡/白底）上补回漏掉的细笔画与被框半截的完整字形，并记录 held_extent
        edges_u8 = cv2.dilate(all_ink_u8, np.ones((5, 5), dtype=np.uint8))
        not_edges_u8 = cv2.bitwise_not(edges_u8)

        def _is_plain_paper(
            rect_page: Tuple[int, int, int, int],
            restrict_mask: Optional[np.ndarray] = None,
        ) -> bool:
            rx0 = max(0, rect_page[0] - left)
            ry0 = max(0, rect_page[1] - top)
            rx1 = min(crop_w, rect_page[2] - left)
            ry1 = min(crop_h, rect_page[3] - top)
            if rx1 <= rx0 or ry1 <= ry0:
                return False
            sub_mask = not_edges_u8[ry0:ry1, rx0:rx1]
            if restrict_mask is not None:
                sub_mask = cv2.bitwise_and(sub_mask, restrict_mask[ry0:ry1, rx0:rx1])
            cnt = cv2.countNonZero(sub_mask)
            if cnt < 16:
                return False
            sub_rgb = crop_rgb[ry0:ry1, rx0:rx1]
            mid = cnt // 2
            # OpenCV C++ 带掩码直方图 + inRange，避免 4K 大图上的大数组拷贝与排序
            medians = []
            for ch in range(3):
                hist = cv2.calcHist([sub_rgb], [ch], sub_mask, [256], [0, 256]).reshape(-1)
                medians.append(int(np.searchsorted(hist.cumsum(), mid, side="right")))
            tol = cls._PAPER_TOLERANCE
            lo = (max(0, medians[0] - tol), max(0, medians[1] - tol), max(0, medians[2] - tol))
            hi = (min(255, medians[0] + tol), min(255, medians[1] + tol), min(255, medians[2] + tol))
            in_range = cv2.inRange(sub_rgb, lo, hi)
            close_cnt = cv2.countNonZero(cv2.bitwise_and(in_range, sub_mask))
            return float(close_cnt) >= cls._PLAIN_PAPER_RATIO * float(cnt)

        boxed = (bx0, by0, bx1, by1)
        plain_box = _is_plain_paper(boxed)
        plain_line = _is_plain_paper(lined)

        kept_pieces_mask = np.zeros((crop_h, crop_w), dtype=bool)
        held_extent: Optional[Tuple[int, int, int, int]] = None

        if plain_box or plain_line:
            bx0_c, by0_c, bx1_c, by1_c = bx0 - left, by0 - top, bx1 - left, by1 - top
            lx0_c, ly0_c, lx1_c, ly1_c = lined[0] - left, lined[1] - top, lined[2] - left, lined[3] - top

            # 找到框内面积最大的纸底连通域（4-连通）
            paper_u8 = cv2.bitwise_not(all_ink_u8)
            paper_n, paper_labels = cv2.connectedComponents(paper_u8, connectivity=4)
            own_paper_id = 0
            if paper_n > 1:
                box_paper_ids = paper_labels[by0_c:by1_c, bx0_c:bx1_c]
                counts = np.bincount(box_paper_ids.ravel(), minlength=paper_n)
                counts[0] = 0
                best_id = int(counts.argmax())
                if counts[best_id] > 0:
                    own_paper_id = best_id

            own_paper_u8 = (
                np.where(paper_labels == own_paper_id, np.uint8(255), np.uint8(0))
                if own_paper_id > 0
                else None
            )

            in_bubble = False
            if bubble_crop is not None:
                inside_cnt = int(np.count_nonzero(inside))
                in_bubble = (
                    inside_cnt > 0
                    and float(np.count_nonzero(inside & bubble_crop)) >= 0.70 * float(inside_cnt)
                )

            # 贴边小气泡一端探出气泡外时，在自身纸底连通域内分别校验行首/行尾是否为纯底（仅进 mask，不在此处扩 bbox）
            plain_head = plain_line
            plain_tail = plain_line
            if not plain_line and plain_box and own_paper_u8 is not None:
                paper_restrict = own_paper_u8
                if in_bubble and bubble_crop is not None:
                    paper_restrict = cv2.bitwise_and(
                        own_paper_u8,
                        np.where(bubble_crop, np.uint8(255), np.uint8(0)),
                    )
                plain_head = _is_plain_paper(lined_head, restrict_mask=paper_restrict)
                plain_tail = _is_plain_paper(lined_tail, restrict_mask=paper_restrict)

            hx0_l, hy0_l, hx1_l, hy1_l = lined_head[0] - left, lined_head[1] - top, lined_head[2] - left, lined_head[3] - top
            tx0_l, ty0_l, tx1_l, ty1_l = lined_tail[0] - left, lined_tail[1] - top, lined_tail[2] - left, lined_tail[3] - top

            pieces_n, pieces_labels, pieces_stats, _ = cv2.connectedComponentsWithStats(all_ink_u8, connectivity=8)
            if pieces_n > 1:
                box_inside = inside[by0_c:by1_c, bx0_c:bx1_c]
                held_vals = pieces_labels[by0_c:by1_c, bx0_c:bx1_c][box_inside]
                held_lut = np.bincount(held_vals, minlength=pieces_n) > 0 if held_vals.size > 0 else np.zeros(pieces_n, dtype=bool)
                held_lut[0] = False

                on_own_lut = np.zeros(pieces_n, dtype=bool)
                if own_paper_u8 is not None:
                    cross3 = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
                    own_dilated = cv2.dilate(own_paper_u8, cross3) > 0
                    own_vals = pieces_labels[own_dilated]
                    if own_vals.size > 0:
                        on_own_lut = np.bincount(own_vals, minlength=pieces_n) > 0
                        on_own_lut[0] = False

                # 气泡内文字（尤其黑底白字气泡）禁止将气泡外的浅灰/白色页面背景连通域当作字形纳入 kept_pieces 或 held_extent
                in_bubble_counts = (
                    np.bincount(pieces_labels[bubble_crop], minlength=pieces_n)
                    if (in_bubble and bubble_crop is not None)
                    else None
                )

                keep_lut = np.zeros(pieces_n, dtype=bool)
                hx0, hy0, hx1, hy1 = crop_w, crop_h, 0, 0
                for pid in range(1, pieces_n):
                    px = int(pieces_stats[pid, cv2.CC_STAT_LEFT])
                    py = int(pieces_stats[pid, cv2.CC_STAT_TOP])
                    pw = int(pieces_stats[pid, cv2.CC_STAT_WIDTH])
                    ph = int(pieces_stats[pid, cv2.CC_STAT_HEIGHT])
                    if max(pw, ph) > line:
                        continue
                    if in_bubble_counts is not None:
                        area = int(pieces_stats[pid, cv2.CC_STAT_AREA])
                        if area > 0 and float(in_bubble_counts[pid]) < 0.70 * float(area):
                            continue
                    leaves_box = (px < bx0_c) or (py < by0_c) or (px + pw > bx1_c) or (py + ph > by1_c)
                    in_plain_line = (
                        (plain_line and not (px < lx0_c or py < ly0_c or px + pw > lx1_c or py + ph > ly1_c))
                        or (plain_head and not (px < hx0_l or py < hy0_l or px + pw > hx1_l or py + ph > hy1_l))
                        or (plain_tail and not (px < tx0_l or py < ty0_l or px + pw > tx1_l or py + ph > ty1_l))
                    )
                    whole = plain_box and bool(held_lut[pid])

                    if whole or (plain_box and not leaves_box) or (in_plain_line and bool(on_own_lut[pid])):
                        keep_lut[pid] = True
                    if whole:
                        hx0 = min(hx0, px)
                        hy0 = min(hy0, py)
                        hx1 = max(hx1, px + pw)
                        hy1 = max(hy1, py + ph)

                if np.any(keep_lut):
                    kept_pieces_mask = keep_lut[pieces_labels]
                if hx1 > hx0 and hy1 > hy0:
                    held_extent = (left + hx0, top + hy0, left + hx1, top + hy1)

        ink_bool = (inside & all_ink_bool) | cut_off | kept_pieces_mask
        if not np.any(ink_bool):
            return None
        return np.where(ink_bool, np.uint8(255), np.uint8(0)), left, top, held_extent

    @classmethod
    def _expand_bbox_from_own_bubble_mask(
        cls,
        items: List[_DetItem],
        img_h: int,
        img_w: int,
        bubble_mask: Optional[np.ndarray],
        all_lettering_boxes: List[Tuple[int, str, np.ndarray]],
        mask_scale: Optional[float] = None,
    ) -> None:
        """在 _clean_lettering_mask 裁切侧边掩码前，挽救「RF-DETR 掩码头已完整分割出气泡内侧列、
        但回归 bbox 偏短一列」的情况（如 5K 图右上黑气泡被漏框的短首列「ほら…」）。

        仅信任当前 query 自身预测出的 raw mask 像素，且严格限定在同一连通气泡内、
        紧邻框侧（<= 1.65 * est_fs）、与所有其他字块/拟声词框无重叠且距当前框最近，
        绝不从原图额外捞取未检测图标或已过滤拟声词。
        """
        if (
            bubble_mask is None
            or getattr(bubble_mask, "ndim", 0) < 2
            or bubble_mask.shape[0] < img_h
            or bubble_mask.shape[1] < img_w
            or img_h <= 0
            or img_w <= 0
        ):
            return
        page_scale = get_page_resolution_scale(img_h, img_w)
        reach_scale = float(mask_scale) if (mask_scale is not None and mask_scale > 0.0) else page_scale
        reach = max(1, min(127, int(round(6.0 * reach_scale))))
        exp_pad = max(1, min(8, int(round(2.0 * page_scale))))

        def _sq_dist(b: np.ndarray, cx: float, cy: float) -> float:
            dx = max(float(b[0]) - cx, cx - float(b[2]), 0.0)
            dy = max(float(b[1]) - cy, cy - float(b[3]), 0.0)
            return dx * dx + dy * dy

        for it in items:
            if it.label != "text" or it.mask.size == 0:
                continue
            bx0 = max(0, int(np.floor(float(it.bbox[0]))))
            by0 = max(0, int(np.floor(float(it.bbox[1]))))
            bx1 = min(img_w, max(bx0 + 1, int(np.ceil(float(it.bbox[2])))))
            by1 = min(img_h, max(by0 + 1, int(np.ceil(float(it.bbox[3])))))
            mx0, my0 = it.mask_x, it.mask_y
            mx1, my1 = mx0 + it.mask.shape[1], my0 + it.mask.shape[0]
            if mx0 >= bx0 - reach and mx1 <= bx1 + reach and my0 >= by0 - reach and my1 <= by1 + reach:
                continue

            # 校验框内自身 raw mask 是否位于气泡内部
            ix0, iy0 = max(mx0, bx0), max(my0, by0)
            ix1, iy1 = min(mx1, bx1), min(my1, by1)
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            in_box_mask = it.mask[iy0 - my0 : iy1 - my0, ix0 - mx0 : ix1 - mx0] > 0
            in_box_cnt = int(np.count_nonzero(in_box_mask))
            if in_box_cnt < 16:
                continue
            if float(np.count_nonzero(in_box_mask & (bubble_mask[iy0:iy1, ix0:ix1] > 0))) < 0.70 * float(in_box_cnt):
                continue

            bw, bh = float(bx1 - bx0), float(by1 - by0)
            est_fs, est_dir, _, _ = analyze_mask_2d(in_box_mask, bw, bh)
            est_fs = max(8.0, float(est_fs))
            is_v = est_dir == "v"
            if is_v:
                if mx0 >= bx0 - reach and mx1 <= bx1 + reach:
                    continue
            else:
                if my0 >= by0 - reach and my1 <= by1 + reach:
                    continue

            side_reach = max(reach + 4, int(round(1.65 * est_fs)))
            along_pad = max(reach, int(round(0.35 * est_fs)))
            if is_v:
                wx0, wy0 = max(0, bx0 - side_reach), max(0, by0 - along_pad)
                wx1, wy1 = min(img_w, bx1 + side_reach), min(img_h, by1 + along_pad)
            else:
                wx0, wy0 = max(0, bx0 - along_pad), max(0, by0 - side_reach)
                wx1, wy1 = min(img_w, bx1 + along_pad), min(img_h, by1 + side_reach)
            rx0, ry0 = max(wx0, mx0), max(wy0, my0)
            rx1, ry1 = min(wx1, mx1), min(wy1, my1)
            if rx1 <= rx0 or ry1 <= ry0:
                continue

            # 仅允许落入与框内主体同一 4-连通气泡区域的掩码连通域（禁止跨气泡墙）
            bm_win = (bubble_mask[wy0:wy1, wx0:wx1] > 0).astype(np.uint8) * 255
            bn, blab = cv2.connectedComponents(bm_win, connectivity=4)
            if bn <= 1:
                continue
            b_counts = np.bincount(blab[by0 - wy0 : by1 - wy0, bx0 - wx0 : bx1 - wx0].ravel(), minlength=bn)
            b_counts[0] = 0
            own_bid = int(b_counts.argmax())
            if b_counts[own_bid] <= 0:
                continue
            own_bm = blab[ry0 - wy0 : ry1 - wy0, rx0 - wx0 : rx1 - wx0] == own_bid

            sub_m = (it.mask[ry0 - my0 : ry1 - my0, rx0 - mx0 : rx1 - mx0] > 0).astype(np.uint8) * 255
            n_cc, cc_lab, stats, _ = cv2.connectedComponentsWithStats(sub_m, connectivity=8)
            if n_cc <= 1:
                continue

            # 排除其他所有 text 与非自嵌套的 onomatopoeia（含待过滤拟声词，防止抢占邻框或吸入旁侧拟声词）
            others: List[np.ndarray] = []
            self_id = id(it)
            for oid, olbl, ob in all_lettering_boxes:
                if oid == self_id:
                    continue
                if olbl == "onomatopoeia":
                    _, nested = cls._box_overlap(it.bbox, ob)
                    if nested >= cls._NESTED_SUPPRESS_RATIO and cls._box_area(ob) <= cls._box_area(it.bbox):
                        continue
                others.append(ob)

            in_bm_counts = np.bincount(cc_lab[own_bm], minlength=n_cc)
            min_cc_area = max(4, int(round(0.004 * est_fs * est_fs)))
            min_side_area = max(32, int(round(0.25 * est_fs * est_fs)))
            max_gap = 0.75 * est_fs
            straddle_tol = max(reach, int(round(0.45 * est_fs)))
            new_box = [float(v) for v in it.bbox]

            for side in (-1, +1):
                cands: List[Tuple[int, int, int, int, int, float]] = []
                for cid in range(1, n_cc):
                    px = int(stats[cid, cv2.CC_STAT_LEFT])
                    py = int(stats[cid, cv2.CC_STAT_TOP])
                    pw = int(stats[cid, cv2.CC_STAT_WIDTH])
                    ph = int(stats[cid, cv2.CC_STAT_HEIGHT])
                    area = int(stats[cid, cv2.CC_STAT_AREA])
                    if area < min_cc_area or float(in_bm_counts[cid]) < 0.90 * float(area):
                        continue
                    gx0, gy0, gx1, gy1 = rx0 + px, ry0 + py, rx0 + px + pw, ry0 + py + ph
                    c0, c1 = (gx0, gx1) if is_v else (gy0, gy1)
                    b_lo, b_hi = (bx0, bx1) if is_v else (by0, by1)
                    if side == -1:
                        if not (c0 < b_lo and c1 <= b_lo + straddle_tol):
                            continue
                        gap = float(max(0, b_lo - c1))
                    else:
                        if not (c1 > b_hi and c0 >= b_hi - straddle_tol):
                            continue
                        gap = float(max(0, c0 - b_hi))
                    gcx, gcy = 0.5 * float(gx0 + gx1), 0.5 * float(gy0 + gy1)
                    self_d2 = _sq_dist(it.bbox, gcx, gcy)
                    if any(
                        (gx0 < float(ob[2]) and gx1 > float(ob[0]) and gy0 < float(ob[3]) and gy1 > float(ob[1]))
                        or _sq_dist(ob, gcx, gcy) <= self_d2
                        for ob in others
                    ):
                        continue
                    cands.append((gx0, gy0, gx1, gy1, area, gap))

                if not cands:
                    continue
                if sum(c[4] for c in cands) < min_side_area:
                    continue
                if min(c[5] for c in cands) > max_gap:
                    continue

                ex0 = min(c[0] for c in cands)
                ey0 = min(c[1] for c in cands)
                ex1 = max(c[2] for c in cands)
                ey1 = max(c[3] for c in cands)
                if is_v:
                    if side == -1:
                        new_box[0] = min(new_box[0], float(max(0, ex0 - exp_pad)))
                    else:
                        new_box[2] = max(new_box[2], float(min(img_w, ex1 + exp_pad)))
                    new_box[1] = min(new_box[1], float(max(0, ey0 - exp_pad)))
                    new_box[3] = max(new_box[3], float(min(img_h, ey1 + exp_pad)))
                else:
                    if side == -1:
                        new_box[1] = min(new_box[1], float(max(0, ey0 - exp_pad)))
                    else:
                        new_box[3] = max(new_box[3], float(min(img_h, ey1 + exp_pad)))
                    new_box[0] = min(new_box[0], float(max(0, ex0 - exp_pad)))
                    new_box[2] = max(new_box[2], float(min(img_w, ex1 + exp_pad)))

            it.bbox = np.array(new_box, dtype=np.float32)

    @classmethod
    def _clean_lettering_mask(
        cls,
        item: _DetItem,
        image_rgb: np.ndarray,
        bubble_mask: Optional[np.ndarray] = None,
        mask_scale: Optional[float] = None,
    ) -> None:
        """原图像素级字形掩码精修：
        1. 丢弃 RF-DETR 预测到远处其他区域的杂散 mask 噪点（仅保留贴近 bbox 的连通域）；
        2. 回到原图像素做 Otsu 自适应字形拟合，拉回截断的笔画末端与纯底漏检细笔画，
           并按完整字形反向微扩 bbox 防止切字；
        3. 仅在 bbox 内部填充封闭字心/描边内部洞，最后按单页分辨率做 2px/1024px 轻量抗锯齿膨胀。
        """
        if item.mask.size == 0:
            return
        img_h, img_w = image_rgb.shape[:2]
        page_scale = get_page_resolution_scale(img_h, img_w)
        # reach 用于闭合 RF-DETR 480x480 掩码头量化空洞并拉回被截断的笔画末端，应匹配实际推理画布粒度；
        # margin 仅用于原图墨迹提取后的轻量抗锯齿收边，严格按单页像素密度缩放，避免长条漫过度膨胀。
        reach_scale = float(mask_scale) if (mask_scale is not None and mask_scale > 0.0) else page_scale
        reach = max(1, min(127, int(round(6.0 * reach_scale))))
        margin = max(1, min(127, int(round(2.0 * page_scale))))

        x1, y1, x2, y2 = [float(v) for v in item.bbox]
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        across, down = (float(reach), bw) if bh >= bw else (bh, float(reach))

        mh, mw = item.mask.shape[:2]
        clip_x0 = max(0, int(np.floor(x1 - across)) - item.mask_x)
        clip_y0 = max(0, int(np.floor(y1 - down)) - item.mask_y)
        clip_x1 = min(mw, int(np.ceil(x2 + across)) - item.mask_x)
        clip_y1 = min(mh, int(np.ceil(y2 + down)) - item.mask_y)

        if clip_x1 <= clip_x0 or clip_y1 <= clip_y0:
            bx0, by0 = max(0, int(np.floor(x1))), max(0, int(np.floor(y1)))
            bx1, by1 = min(img_w, max(bx0 + 1, int(np.ceil(x2)))), min(img_h, max(by0 + 1, int(np.ceil(y2))))
            item.mask_x, item.mask_y = bx0, by0
            item.mask = np.full((by1 - by0, bx1 - bx0), 255, dtype=np.uint8)
            return

        sub = item.mask[clip_y0:clip_y1, clip_x0:clip_x1].copy()
        sub_x = item.mask_x + clip_x0
        sub_y = item.mask_y + clip_y0

        # 仅保留触及 bbox 外扩 reach 范围内的连通域
        num_labels, labels_map = cv2.connectedComponents(sub, connectivity=8)
        if num_labels > 1:
            rx0 = max(0, int(np.floor(x1 - reach)) - sub_x)
            ry0 = max(0, int(np.floor(y1 - reach)) - sub_y)
            rx1 = min(sub.shape[1], int(np.ceil(x2 + reach)) - sub_x)
            ry1 = min(sub.shape[0], int(np.ceil(y2 + reach)) - sub_y)
            if rx1 > rx0 and ry1 > ry0:
                valid_cc = np.unique(labels_map[ry0:ry1, rx0:rx1])
                valid_cc = valid_cc[valid_cc != 0]
                if valid_cc.size > 0:
                    cc_lut = np.zeros(num_labels, dtype=np.uint8)
                    cc_lut[valid_cc] = 255
                    sub = cc_lut[labels_map]

        # 紧凑裁切清洗后的 RF-DETR 掩码
        ys, xs = np.nonzero(sub)
        if ys.size == 0:
            return
        sx0, sx1 = int(xs.min()), int(xs.max()) + 1
        sy0, sy1 = int(ys.min()), int(ys.max()) + 1
        sub = sub[sy0:sy1, sx0:sx1].copy()
        sub_x += sx0
        sub_y += sy0

        # 原图像素级字形拟合（失败或无墨迹对比时回退纯几何清洗）
        block_mask, blk_x, blk_y = cls._build_closed_block(sub, sub_x, sub_y, img_h, img_w, reach)
        ink_res = cls._extract_page_ink(
            block_mask,
            blk_x,
            blk_y,
            item.bbox,
            image_rgb,
            reach,
            bubble_mask=bubble_mask,
        )

        if ink_res is not None:
            ink_mask, ink_x, ink_y, held_extent = ink_res
            # 缓存未膨胀的原图字形墨迹掩码（紧凑裁切），避免后续投影统计受 2px 抗锯齿膨胀与振假名粘连影响
            iys, ixs = np.nonzero(ink_mask)
            if iys.size > 0:
                ix0, ix1 = int(ixs.min()), int(ixs.max()) + 1
                iy0, iy1 = int(iys.min()), int(iys.max()) + 1
                item.ink_x = ink_x + ix0
                item.ink_y = ink_y + iy0
                item.ink_mask = ink_mask[iy0:iy1, ix0:ix1].copy()
            else:
                item.ink_mask = None

            if held_extent is not None:
                hx0, hy0, hx1, hy1 = held_extent
                item.bbox = np.array(
                    [
                        max(0.0, min(float(item.bbox[0]), float(hx0))),
                        max(0.0, min(float(item.bbox[1]), float(hy0))),
                        min(float(img_w), max(float(item.bbox[2]), float(hx1))),
                        min(float(img_h), max(float(item.bbox[3]), float(hy1))),
                    ],
                    dtype=np.float32,
                )

            # 合并 ink_mask 与清洗后的 RF-DETR sub 掩码到带 margin 留白的画布
            ux0 = min(ink_x, sub_x) - margin
            uy0 = min(ink_y, sub_y) - margin
            ux1 = max(ink_x + ink_mask.shape[1], sub_x + sub.shape[1]) + margin
            uy1 = max(ink_y + ink_mask.shape[0], sub_y + sub.shape[0]) + margin
            canvas = np.zeros((uy1 - uy0, ux1 - ux0), dtype=np.uint8)
            canvas[ink_y - uy0 : ink_y - uy0 + ink_mask.shape[0], ink_x - ux0 : ink_x - ux0 + ink_mask.shape[1]] = (
                ink_mask
            )
            sub_dst = canvas[sub_y - uy0 : sub_y - uy0 + sub.shape[0], sub_x - ux0 : sub_x - ux0 + sub.shape[1]]
            np.maximum(sub_dst, sub, out=sub_dst)
            pad_x, pad_y = ux0, uy0
        else:
            canvas = cv2.copyMakeBorder(sub, margin, margin, margin, margin, cv2.BORDER_CONSTANT, value=0)
            pad_x, pad_y = sub_x - margin, sub_y - margin

        # 仅填充 bbox 内部封闭洞（避免把框外闭合背景误填成实心）
        enclosed = cls._fill_mask_holes(canvas)
        bx0_c = max(0, int(np.floor(float(item.bbox[0]))) - pad_x)
        by0_c = max(0, int(np.floor(float(item.bbox[1]))) - pad_y)
        bx1_c = min(canvas.shape[1], int(np.ceil(float(item.bbox[2]))) - pad_x)
        by1_c = min(canvas.shape[0], int(np.ceil(float(item.bbox[3]))) - pad_y)
        if bx1_c > bx0_c and by1_c > by0_c:
            roi = canvas[by0_c:by1_c, bx0_c:bx1_c]
            np.maximum(roi, enclosed[by0_c:by1_c, bx0_c:bx1_c], out=roi)

        # 轻量膨胀收抗锯齿边缘
        ksize = 2 * margin + 1
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize))
        dilated = cv2.dilate(canvas, kernel, iterations=1)

        # 裁回页面有效范围
        src_x0 = max(0, -pad_x)
        src_y0 = max(0, -pad_y)
        src_x1 = min(dilated.shape[1], img_w - pad_x)
        src_y1 = min(dilated.shape[0], img_h - pad_y)
        if src_x1 <= src_x0 or src_y1 <= src_y0:
            return
        valid = dilated[src_y0:src_y1, src_x0:src_x1]
        base_x = pad_x + src_x0
        base_y = pad_y + src_y0

        ys, xs = np.nonzero(valid)
        if ys.size == 0:
            return
        lx0, lx1 = int(xs.min()), int(xs.max()) + 1
        ly0, ly1 = int(ys.min()), int(ys.max()) + 1
        item.mask_x = base_x + lx0
        item.mask_y = base_y + ly0
        item.mask = valid[ly0:ly1, lx0:lx1].copy()

    @staticmethod
    def _shared_mask_ratio(a: _DetItem, b: _DetItem) -> float:
        area_a = int(np.count_nonzero(a.mask))
        area_b = int(np.count_nonzero(b.mask))
        smaller = min(area_a, area_b)
        if smaller <= 0:
            return 0.0
        ax0, ay0 = a.mask_x, a.mask_y
        ax1, ay1 = ax0 + a.mask.shape[1], ay0 + a.mask.shape[0]
        bx0, by0 = b.mask_x, b.mask_y
        bx1, by1 = bx0 + b.mask.shape[1], by0 + b.mask.shape[0]
        ix0, iy0 = max(ax0, bx0), max(ay0, by0)
        ix1, iy1 = min(ax1, bx1), min(ay1, by1)
        if ix1 <= ix0 or iy1 <= iy0:
            return 0.0
        sub_a = a.mask[iy0 - ay0 : iy1 - ay0, ix0 - ax0 : ix1 - ax0]
        sub_b = b.mask[iy0 - by0 : iy1 - by0, ix0 - bx0 : ix1 - bx0]
        both = int(np.count_nonzero((sub_a > 0) & (sub_b > 0)))
        return float(both) / float(smaller)

    @staticmethod
    def _union_mask(a: _DetItem, b: _DetItem) -> Tuple[int, int, np.ndarray]:
        ax0, ay0 = a.mask_x, a.mask_y
        ax1, ay1 = ax0 + a.mask.shape[1], ay0 + a.mask.shape[0]
        bx0, by0 = b.mask_x, b.mask_y
        bx1, by1 = bx0 + b.mask.shape[1], by0 + b.mask.shape[0]
        ux0, uy0 = min(ax0, bx0), min(ay0, by0)
        ux1, uy1 = max(ax1, bx1), max(ay1, by1)
        canvas = np.zeros((uy1 - uy0, ux1 - ux0), dtype=np.uint8)
        canvas[ay0 - uy0 : ay1 - uy0, ax0 - ux0 : ax1 - ux0] = np.maximum(
            canvas[ay0 - uy0 : ay1 - uy0, ax0 - ux0 : ax1 - ux0], a.mask
        )
        canvas[by0 - uy0 : by1 - uy0, bx0 - ux0 : bx1 - ux0] = np.maximum(
            canvas[by0 - uy0 : by1 - uy0, bx0 - ux0 : bx1 - ux0], b.mask
        )
        return ux0, uy0, canvas

    @classmethod
    def _merge_onomatopoeia(cls, items: List[_DetItem], iou_thr: float) -> List[_DetItem]:
        """合并重叠且共享 >=50% 字形像素的重复拟声词框。"""
        others = [it for it in items if it.label != "onomatopoeia"]
        sfx = [it for it in items if it.label == "onomatopoeia"]
        if len(sfx) <= 1:
            return items

        while True:
            before = len(sfx)
            sfx.sort(key=lambda it: it.score, reverse=True)
            merged: List[_DetItem] = []
            for cand in sfx:
                target = None
                for existing in merged:
                    iou, nested = cls._box_overlap(existing.bbox, cand.bbox)
                    if (iou >= iou_thr or nested >= cls._NESTED_SUPPRESS_RATIO) and (
                        cls._shared_mask_ratio(existing, cand) >= cls._SFX_SHARED_GLYPHS_RATIO
                    ):
                        target = existing
                        break
                if target is None:
                    merged.append(cand)
                else:
                    area_t = cls._box_area(target.bbox)
                    area_c = cls._box_area(cand.bbox)
                    if area_t + area_c > 0.0:
                        target.score = (target.score * area_t + cand.score * area_c) / (area_t + area_c)
                    target.bbox = np.array(
                        [
                            min(target.bbox[0], cand.bbox[0]),
                            min(target.bbox[1], cand.bbox[1]),
                            max(target.bbox[2], cand.bbox[2]),
                            max(target.bbox[3], cand.bbox[3]),
                        ],
                        dtype=np.float32,
                    )
                    ux, uy, umask = cls._union_mask(target, cand)
                    target.mask_x = ux
                    target.mask_y = uy
                    target.mask = umask
            sfx = merged
            if len(sfx) == before:
                break

        return others + sfx

    @classmethod
    def _filter_cross_class_text_sfx(cls, items: List[_DetItem], iou_thr: float) -> List[_DetItem]:
        """不同 query 预测出同一处文字（一个为 text、一个为 onomatopoeia）时，优先保留 text。"""
        texts = [it for it in items if it.label == "text"]
        if not texts:
            return items
        result: List[_DetItem] = []
        for it in items:
            if it.label != "onomatopoeia":
                result.append(it)
                continue
            duplicated_by_text = False
            for t_item in texts:
                iou, nested = cls._box_overlap(t_item.bbox, it.bbox)
                if (iou >= iou_thr or nested >= cls._NESTED_SUPPRESS_RATIO) and (
                    cls._shared_mask_ratio(t_item, it) >= cls._SFX_SHARED_GLYPHS_RATIO
                ):
                    duplicated_by_text = True
                    break
            if not duplicated_by_text:
                result.append(it)
        return result

    @classmethod
    def _tighten_trimmed_bbox(
        cls,
        item: _DetItem,
        competing_bboxes: List[np.ndarray],
        img_h: int = 0,
        img_w: int = 0,
    ) -> None:
        """对在 _disjoint_lettering_masks 中被剥离掉大块重叠像素的框，
        按剩余有效字形范围只缩不扩地收紧 bbox，避免后续 OCR 串读相邻气泡及渲染压字。
        """
        ob = item.bbox
        ox1, oy1, ox2, oy2 = float(ob[0]), float(ob[1]), float(ob[2]), float(ob[3])

        # 优先复用投影切出的干净主行子框并集（天然滤除了互斥切分边缘的 1px 抗锯齿碎屑）
        _, _, _, sub_quads = cls._estimate_typography_metrics(item, img_h, img_w)
        ux1: Optional[float] = None
        uy1: Optional[float] = None
        ux2: Optional[float] = None
        uy2: Optional[float] = None
        if sub_quads:
            ux1 = min(float(sq.pts[:, 0].min()) for sq in sub_quads)
            uy1 = min(float(sq.pts[:, 1].min()) for sq in sub_quads)
            ux2 = max(float(sq.pts[:, 0].max()) for sq in sub_quads)
            uy2 = max(float(sq.pts[:, 1].max()) for sq in sub_quads)
        else:
            # 单行框兜底：取剩余有效掩码（优先与 ink_mask 求交）中显著连通域的包络
            src_mask = item.mask
            src_x0, src_y0 = item.mask_x, item.mask_y
            if item.ink_mask is not None and item.ink_mask.size > 0:
                ix0, iy0 = item.ink_x, item.ink_y
                ix1, iy1 = ix0 + item.ink_mask.shape[1], iy0 + item.ink_mask.shape[0]
                mx0, my0 = item.mask_x, item.mask_y
                mx1, my1 = mx0 + item.mask.shape[1], my0 + item.mask.shape[0]
                ax0, ay0 = max(ix0, mx0), max(iy0, my0)
                ax1, ay1 = min(ix1, mx1), min(iy1, my1)
                if ax1 > ax0 and ay1 > ay0:
                    inter = (
                        (item.ink_mask[ay0 - iy0 : ay1 - iy0, ax0 - ix0 : ax1 - ix0] > 0)
                        & (item.mask[ay0 - my0 : ay1 - my0, ax0 - mx0 : ax1 - mx0] > 0)
                    )
                    if np.any(inter):
                        src_mask = np.where(inter, np.uint8(255), np.uint8(0))
                        src_x0, src_y0 = ax0, ay0

            total_px = int(np.count_nonzero(src_mask))
            if total_px > 0:
                n_cc, _, stats, _ = cv2.connectedComponentsWithStats((src_mask > 0).astype(np.uint8) * 255, connectivity=8)
                min_cc_area = max(16, int(0.01 * total_px))
                xs0: List[float] = []
                ys0: List[float] = []
                xs1: List[float] = []
                ys1: List[float] = []
                for cid in range(1, n_cc):
                    area = int(stats[cid, cv2.CC_STAT_AREA])
                    if area < min_cc_area:
                        continue
                    gx0 = float(src_x0 + int(stats[cid, cv2.CC_STAT_LEFT]))
                    gy0 = float(src_y0 + int(stats[cid, cv2.CC_STAT_TOP]))
                    gx1 = gx0 + float(int(stats[cid, cv2.CC_STAT_WIDTH]))
                    gy1 = gy0 + float(int(stats[cid, cv2.CC_STAT_HEIGHT]))
                    gcx, gcy = 0.5 * (gx0 + gx1), 0.5 * (gy0 + gy1)
                    if area < int(0.15 * total_px) and any(
                        float(cb[0]) <= gcx <= float(cb[2]) and float(cb[1]) <= gcy <= float(cb[3])
                        for cb in competing_bboxes
                    ):
                        continue
                    xs0.append(gx0)
                    ys0.append(gy0)
                    xs1.append(gx1)
                    ys1.append(gy1)
                if xs0:
                    scale_ref = get_page_resolution_scale(img_h, img_w) if (img_h > 0 and img_w > 0) else 1.0
                    pad = float(max(2, min(8, int(round(2.0 * scale_ref)))))
                    ux1 = min(xs0) - pad
                    uy1 = min(ys0) - pad
                    ux2 = max(xs1) + pad
                    uy2 = max(ys1) + pad

        if ux1 is None or uy1 is None or ux2 is None or uy2 is None:
            return
        nx1 = max(ox1, ux1)
        ny1 = max(oy1, uy1)
        nx2 = min(ox2, ux2)
        ny2 = min(oy2, uy2)
        if nx2 - nx1 >= 4.0 and ny2 - ny1 >= 4.0:
            item.bbox = np.array([nx1, ny1, nx2, ny2], dtype=np.float32)

    @classmethod
    def _disjoint_lettering_masks(
        cls,
        items: List[_DetItem],
        img_h: int = 0,
        img_w: int = 0,
    ) -> None:
        """相邻字块掩码若有像素重叠，按像素中心到各自 bbox 的距离归属更近的框；
        若同时位于两框内部（距离均为 0），归属面积更小的框，避免大框抢占旁边小注脚笔画。
        若某框与邻框 bbox 存在明显重叠且因此被剥离掉大块重叠像素，同步将其 bbox 收紧到剩余有效字形范围。
        """
        lettering = [
            it for it in items
            if it.label in ("text", "onomatopoeia") and it.mask.size > 0
        ]
        if len(lettering) <= 1:
            return
        lettering.sort(key=lambda it: cls._box_area(it.bbox))
        before_counts = [int(np.count_nonzero(it.mask)) for it in lettering]
        orig_bboxes = [it.bbox.copy() for it in lettering]

        for rank, small in enumerate(lettering):
            sx0, sy0 = small.mask_x, small.mask_y
            sx1, sy1 = sx0 + small.mask.shape[1], sy0 + small.mask.shape[0]
            sb = small.bbox
            for large in lettering[rank + 1 :]:
                lx0, ly0 = large.mask_x, large.mask_y
                lx1, ly1 = lx0 + large.mask.shape[1], ly0 + large.mask.shape[0]
                ox0, oy0 = max(sx0, lx0), max(sy0, ly0)
                ox1, oy1 = min(sx1, lx1), min(sy1, ly1)
                if ox1 <= ox0 or oy1 <= oy0:
                    continue

                sub_s = small.mask[oy0 - sy0 : oy1 - sy0, ox0 - sx0 : ox1 - sx0]
                sub_l = large.mask[oy0 - ly0 : oy1 - ly0, ox0 - lx0 : ox1 - lx0]
                overlap = (sub_s > 0) & (sub_l > 0)
                if not np.any(overlap):
                    continue

                lb = large.bbox
                xs = np.arange(ox0, ox1, dtype=np.float32) + 0.5
                ys = np.arange(oy0, oy1, dtype=np.float32) + 0.5
                dx_s = np.maximum(np.maximum(sb[0] - xs, xs - sb[2]), 0.0)
                dy_s = np.maximum(np.maximum(sb[1] - ys, ys - sb[3]), 0.0)
                dx_l = np.maximum(np.maximum(lb[0] - xs, xs - lb[2]), 0.0)
                dy_l = np.maximum(np.maximum(lb[1] - ys, ys - lb[3]), 0.0)

                dist_s = (dx_s * dx_s)[None, :] + (dy_s * dy_s)[:, None]
                dist_l = (dx_l * dx_l)[None, :] + (dy_l * dy_l)[:, None]

                large_closer = overlap & (dist_l < dist_s)
                small_wins = overlap & ~large_closer
                if np.any(large_closer):
                    sub_s[large_closer] = 0
                if np.any(small_wins):
                    sub_l[small_wins] = 0

        for idx, it in enumerate(lettering):
            bcnt = before_counts[idx]
            if bcnt <= 0:
                continue
            acnt = int(np.count_nonzero(it.mask))
            removed = bcnt - acnt
            if acnt <= 0 or removed < max(64, int(0.05 * bcnt)):
                continue
            ob = orig_bboxes[idx]
            area = max(1.0, cls._box_area(ob))
            competing: List[np.ndarray] = []
            max_ov = 0.0
            for o_idx, other_b in enumerate(orig_bboxes):
                if o_idx == idx:
                    continue
                iw = max(0.0, float(min(ob[2], other_b[2]) - max(ob[0], other_b[0])))
                ih = max(0.0, float(min(ob[3], other_b[3]) - max(ob[1], other_b[1])))
                ov = (iw * ih) / area
                if ov >= 0.05:
                    max_ov = max(max_ov, ov)
                    competing.append(other_b)
            if max_ov >= 0.05:
                cls._tighten_trimmed_bbox(it, competing, img_h=img_h, img_w=img_w)

    @classmethod
    def _expand_clipped_line_ends(
        cls,
        items: List[_DetItem],
        img_h: int,
        img_w: int,
        bubble_mask: Optional[np.ndarray] = None,
    ) -> None:
        """对齐 D:\\koharu layers.rs：在拟声词去重与互斥切分之后，基于真实单字字号与排布方向，
        将 _extract_page_ink 在行首/行尾纯底补回且无邻框冲突的漏字同步纳入 text 的 bbox，
        避免下游 OCR 截字以及 MTU mask_refinement 丢弃框外独立连通域。
        """
        lettering = [it for it in items if it.label in ("text", "onomatopoeia")]
        if not lettering or img_h <= 0 or img_w <= 0:
            return
        has_bmask = (
            bubble_mask is not None
            and getattr(bubble_mask, "ndim", 0) >= 2
            and bubble_mask.shape[0] >= img_h
            and bubble_mask.shape[1] >= img_w
        )
        orig_bboxes = [it.bbox.copy() for it in lettering]
        exp_pad = max(1, min(4, int(round(2.0 * get_page_resolution_scale(img_h, img_w)))))

        def _sq_dist(b: np.ndarray, cx: float, cy: float) -> float:
            dx = max(float(b[0]) - cx, cx - float(b[2]), 0.0)
            dy = max(float(b[1]) - cy, cy - float(b[3]), 0.0)
            return dx * dx + dy * dy

        for idx, it in enumerate(lettering):
            if it.label != "text" or it.ink_mask is None or it.ink_mask.size == 0 or it.mask.size == 0:
                continue
            bx0 = max(0, int(np.floor(float(it.bbox[0]))))
            by0 = max(0, int(np.floor(float(it.bbox[1]))))
            bx1 = min(img_w, max(bx0 + 1, int(np.ceil(float(it.bbox[2])))))
            by1 = min(img_h, max(by0 + 1, int(np.ceil(float(it.bbox[3])))))

            ox0, oy0 = max(it.ink_x, it.mask_x), max(it.ink_y, it.mask_y)
            ox1 = min(it.ink_x + it.ink_mask.shape[1], it.mask_x + it.mask.shape[1])
            oy1 = min(it.ink_y + it.ink_mask.shape[0], it.mask_y + it.mask.shape[0])
            if ox1 <= ox0 or oy1 <= oy0 or (ox0 >= bx0 and oy0 >= by0 and ox1 <= bx1 and oy1 <= by1):
                continue

            surv_ink = (
                (it.ink_mask[oy0 - it.ink_y : oy1 - it.ink_y, ox0 - it.ink_x : ox1 - it.ink_x] > 0)
                & (it.mask[oy0 - it.mask_y : oy1 - it.mask_y, ox0 - it.mask_x : ox1 - it.mask_x] > 0)
            )
            in_x0, in_y0, in_x1, in_y1 = max(ox0, bx0), max(oy0, by0), min(ox1, bx1), min(oy1, by1)
            if in_x1 <= in_x0 or in_y1 <= in_y0:
                continue
            box_ink = surv_ink[in_y0 - oy0 : in_y1 - oy0, in_x0 - ox0 : in_x1 - ox0]
            box_ink_cnt = int(np.count_nonzero(box_ink))
            if box_ink_cnt == 0 or int(np.count_nonzero(surv_ink)) <= box_ink_cnt:
                continue
            if has_bmask and float(np.count_nonzero(box_ink & (bubble_mask[in_y0:in_y1, in_x0:in_x1] > 0))) < 0.70 * float(box_ink_cnt):
                continue

            est_fs, est_dir, _, _ = cls._estimate_typography_metrics(it, img_h, img_w)
            est_fs = max(6.0, float(est_fs))
            is_v = est_dir == "v"
            reach = max(8, int(round(1.50 * est_fs)))
            wx0, wy0 = (bx0, max(0, by0 - reach)) if is_v else (max(0, bx0 - reach), by0)
            wx1, wy1 = (bx1, min(img_h, by1 + reach)) if is_v else (min(img_w, bx1 + reach), by1)

            n_cc, cc_labels, stats, _ = cv2.connectedComponentsWithStats(
                np.where(surv_ink, np.uint8(255), np.uint8(0)), connectivity=8
            )
            if n_cc <= 1:
                continue

            max_glyph = max(10, int(round(1.35 * est_fs)))
            min_area = max(4, int(round(0.01 * est_fs * est_fs)))
            max_gap = max(6, int(round(0.60 * est_fs)))
            cross_pad = max(2, int(round(0.25 * est_fs)))
            others = [orig_bboxes[j] for j in range(len(lettering)) if j != idx]

            head_cands: List[Tuple[int, int, int, int, int]] = []
            tail_cands: List[Tuple[int, int, int, int, int]] = []
            for cid in range(1, n_cc):
                px, py = int(stats[cid, cv2.CC_STAT_LEFT]), int(stats[cid, cv2.CC_STAT_TOP])
                pw, ph = int(stats[cid, cv2.CC_STAT_WIDTH]), int(stats[cid, cv2.CC_STAT_HEIGHT])
                area = int(stats[cid, cv2.CC_STAT_AREA])
                gx0, gy0, gx1, gy1 = ox0 + px, oy0 + py, ox0 + px + pw, oy0 + py + ph
                if area < min_area or max(pw, ph) > max_glyph or gx0 < wx0 or gy0 < wy0 or gx1 > wx1 or gy1 > wy1:
                    continue
                is_head = (gy0 < by0) if is_v else (gx0 < bx0)
                is_tail = (gy1 > by1) if is_v else (gx1 > bx1)
                if not (is_head or is_tail):
                    continue
                if has_bmask:
                    sub_cc = cc_labels[py : py + ph, px : px + pw] == cid
                    if float(np.count_nonzero(sub_cc & (bubble_mask[gy0:gy1, gx0:gx1] > 0))) < 0.90 * float(area):
                        continue
                gcx, gcy = 0.5 * float(gx0 + gx1), 0.5 * float(gy0 + gy1)
                self_d2 = _sq_dist(it.bbox, gcx, gcy)
                if any(
                    (gx0 < float(ob[2]) and gx1 > float(ob[0]) and gy0 < float(ob[3]) and gy1 > float(ob[1]))
                    or _sq_dist(ob, gcx, gcy) <= self_d2
                    for ob in others
                ):
                    continue
                if is_head:
                    head_cands.append((cid, gx0, gy0, gx1, gy1))
                if is_tail:
                    tail_cands.append((cid, gx0, gy0, gx1, gy1))

            if not head_cands and not tail_cands:
                continue

            # 2D 掩码逐段推进：要求跨行轴与框内已有列/行对齐且沿行进方向间距 <= 0.60 * est_fs
            acc = np.zeros_like(surv_ink, dtype=bool)
            acc[in_y0 - oy0 : in_y1 - oy0, in_x0 - ox0 : in_x1 - ox0] = box_ink
            acc_v = acc if is_v else acc.T  # 零拷贝视图：统一为 axis=0 沿行进方向、axis=1 跨行方向
            new_box = [float(v) for v in it.bbox]
            along_lo, along_hi = (wy0, wy1) if is_v else (wx0, wx1)

            for is_head_side, cands in ((True, head_cands), (False, tail_cands)):
                if not cands:
                    continue
                cands.sort(
                    key=lambda t: (t[4] if is_v else t[3]) if is_head_side else (t[2] if is_v else t[1]),
                    reverse=is_head_side,
                )
                for cid, gx0, gy0, gx1, gy1 in cands:
                    a0, a1 = (gy0 - oy0, gy1 - oy0) if is_v else (gx0 - ox0, gx1 - ox0)
                    c0, c1 = (gx0 - ox0, gx1 - ox0) if is_v else (gy0 - oy0, gy1 - oy0)
                    sc0, sc1 = max(0, c0 - cross_pad), min(acc_v.shape[1], c1 + cross_pad)
                    band = acc_v[max(0, a0) :, sc0:sc1] if is_head_side else acc_v[: max(0, a1), sc0:sc1]
                    nz = np.flatnonzero(band.any(axis=1))
                    if nz.size == 0:
                        continue
                    gap = max(0, (max(0, a0) + int(nz[0])) - a1) if is_head_side else max(0, a0 - (int(nz[-1]) + 1))
                    if gap > max_gap:
                        continue
                    acc[gy0 - oy0 : gy1 - oy0, gx0 - ox0 : gx1 - ox0] |= (
                        cc_labels[gy0 - oy0 : gy1 - oy0, gx0 - ox0 : gx1 - ox0] == cid
                    )
                    ax_idx = (1 if is_head_side else 3) if is_v else (0 if is_head_side else 2)
                    if is_head_side:
                        new_box[ax_idx] = min(new_box[ax_idx], float(max(along_lo, (gy0 if is_v else gx0) - exp_pad)))
                    else:
                        new_box[ax_idx] = max(new_box[ax_idx], float(min(along_hi, (gy1 if is_v else gx1) + exp_pad)))

            it.bbox = np.array(new_box, dtype=np.float32)

    @staticmethod
    def _compose_union_mask(items: List[_DetItem], img_h: int, img_w: int) -> np.ndarray:
        canvas = np.zeros((img_h, img_w), dtype=np.uint8)
        for it in items:
            if it.mask.size == 0:
                continue
            x0, y0 = it.mask_x, it.mask_y
            x1 = min(img_w, x0 + it.mask.shape[1])
            y1 = min(img_h, y0 + it.mask.shape[0])
            if x1 <= x0 or y1 <= y0:
                continue
            canvas[y0:y1, x0:x1] = np.maximum(
                canvas[y0:y1, x0:x1],
                it.mask[: y1 - y0, : x1 - x0],
            )
        return canvas

    @classmethod
    def _compose_bubble_mask(cls, items: List[_DetItem], img_h: int, img_w: int) -> np.ndarray:
        """合成气泡掩码，合成前对每个气泡实例填补内部封闭空洞，避免气泡内粗笔画造成掩码空洞。"""
        canvas = np.zeros((img_h, img_w), dtype=np.uint8)
        for it in items:
            if it.mask.size == 0:
                continue
            filled = cls._fill_mask_holes(it.mask)
            x0, y0 = it.mask_x, it.mask_y
            x1 = min(img_w, x0 + filled.shape[1])
            y1 = min(img_h, y0 + filled.shape[0])
            if x1 <= x0 or y1 <= y0:
                continue
            canvas[y0:y1, x0:x1] = np.maximum(
                canvas[y0:y1, x0:x1],
                filled[: y1 - y0, : x1 - x0],
            )
        return canvas

    @staticmethod
    def _bbox_chord_side_share(bbox: np.ndarray, p0: np.ndarray, p1: np.ndarray) -> float:
        """采样文本框内 5x5 网格，计算落在线段 p0->p1 正侧的比例（0.0~1.0）。"""
        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        xs = np.linspace(x0 + 0.1 * (x1 - x0), x1 - 0.1 * (x1 - x0), 5, dtype=np.float64)
        ys = np.linspace(y0 + 0.1 * (y1 - y0), y1 - 0.1 * (y1 - y0), 5, dtype=np.float64)
        gx, gy = np.meshgrid(xs, ys)
        dx = float(p1[0] - p0[0])
        dy = float(p1[1] - p0[1])
        cross = dx * (gy - float(p0[1])) - dy * (gx - float(p0[0]))
        return float(np.count_nonzero(cross >= 0.0)) / float(cross.size)

    @classmethod
    def _cut_waist_chords(
        cls,
        comp_mask: np.ndarray,
        member_bboxes: List[np.ndarray],
        glyph_protect: np.ndarray,
        seam_px: int,
        depth: int = 0,
    ) -> None:
        """对连体气泡优先查找轮廓凹口（convexity defects）并以最短有效切弦一分为二。"""
        if depth >= 6 or len(member_bboxes) < 2:
            return
        area = cv2.countNonZero(comp_mask)
        if area < 64:
            return

        padded = cv2.copyMakeBorder(comp_mask, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        contours, _ = cv2.findContours(padded, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not contours:
            return
        cnt = max(contours, key=cv2.contourArea)
        arc = cv2.arcLength(cnt, True)
        if arc <= 0.0:
            return
        poly = cv2.approxPolyDP(cnt, max(1.0, 0.002 * arc), True)
        if len(poly) < 4:
            return
        try:
            hull = cv2.convexHull(poly, returnPoints=False)
            if hull is None or len(hull) < 3:
                return
            defects = cv2.convexityDefects(poly, hull)
        except cv2.error:
            return
        if defects is None or len(defects) < 2:
            return

        min_depth = cls._WAIST_NOTCH_RATIO * float(np.sqrt(float(area)))
        notches: List[np.ndarray] = []
        for d in defects.reshape(-1, 4):
            depth_px = float(d[3]) / 256.0
            if depth_px >= min_depth:
                pt = poly[int(d[2]), 0].astype(np.float64) - 1.0  # 扣回 1px border
                notches.append(pt)
        if len(notches) < 2:
            return

        # 按弦长升序测试所有凹口对，选第一条穿过气泡内部且完整隔离成员文本的切弦
        pairs: List[Tuple[float, np.ndarray, np.ndarray]] = []
        for i in range(len(notches)):
            for j in range(i + 1, len(notches)):
                dist = float(np.hypot(notches[j][0] - notches[i][0], notches[j][1] - notches[i][1]))
                if dist >= 3.0:
                    pairs.append((dist, notches[i], notches[j]))
        pairs.sort(key=lambda t: t[0])

        h, w = comp_mask.shape[:2]
        for _, p0, p1 in pairs:
            pos_members: List[np.ndarray] = []
            neg_members: List[np.ndarray] = []
            valid_split = True
            for mb in member_bboxes:
                share = cls._bbox_chord_side_share(mb, p0, p1)
                if share >= cls._WAIST_SIDE_RATIO:
                    pos_members.append(mb)
                elif (1.0 - share) >= cls._WAIST_SIDE_RATIO:
                    neg_members.append(mb)
                else:
                    valid_split = False
                    break
            if not valid_split or not pos_members or not neg_members:
                continue

            # 检验弦中段确实穿过气泡内部（而非绕经气泡外部凹槽）
            ts = np.linspace(0.15, 0.85, 15)
            sx = np.clip(np.round(p0[0] + ts * (p1[0] - p0[0])).astype(np.int32), 0, w - 1)
            sy = np.clip(np.round(p0[1] + ts * (p1[1] - p0[1])).astype(np.int32), 0, h - 1)
            if float(np.count_nonzero(comp_mask[sy, sx])) < 0.70 * float(ts.size):
                continue

            # 沿切弦刻出细缝（保护字形像素不被误擦）
            seam = np.zeros_like(comp_mask)
            cv2.line(
                seam,
                (int(round(p0[0])), int(round(p0[1]))),
                (int(round(p1[0])), int(round(p1[1]))),
                255,
                thickness=seam_px,
                lineType=cv2.LINE_8,
            )
            carve = (seam > 0) & (~glyph_protect)
            if not np.any(carve):
                continue
            comp_mask[carve] = 0

            # 若切后子连通域仍含多个文本块，继续递归切分
            sub_n, sub_labels = cv2.connectedComponents(comp_mask, connectivity=4)
            if sub_n > 2:
                groups: Dict[int, List[np.ndarray]] = {}
                for mb in member_bboxes:
                    cx = int(np.clip(round(0.5 * (float(mb[0]) + float(mb[2]))), 0, w - 1))
                    cy = int(np.clip(round(0.5 * (float(mb[1]) + float(mb[3]))), 0, h - 1))
                    cid = int(sub_labels[cy, cx])
                    if cid == 0:
                        bx0, by0 = max(0, int(np.floor(mb[0]))), max(0, int(np.floor(mb[1])))
                        bx1, by1 = min(w, int(np.ceil(mb[2]))), min(h, int(np.ceil(mb[3])))
                        patch = sub_labels[by0:by1, bx0:bx1]
                        nz = patch[patch > 0]
                        if nz.size > 0:
                            cid = int(np.bincount(nz).argmax())
                    if cid > 0:
                        groups.setdefault(cid, []).append(mb)
                for cid, grp in groups.items():
                    if len(grp) >= 2:
                        sub_m = np.where(sub_labels == cid, np.uint8(255), np.uint8(0))
                        cls._cut_waist_chords(sub_m, grp, glyph_protect, seam_px, depth=depth + 1)
                        comp_mask[(sub_labels == cid) & (sub_m == 0)] = 0
            return

    @staticmethod
    def _watershed_split_component(
        comp_mask: np.ndarray,
        member_bboxes: List[np.ndarray],
        glyph_protect: np.ndarray,
        seam_px: int,
    ) -> None:
        """对切弦后仍同属一个连通域的多文本气泡，在距离变换上做多级种子分水岭，于最窄腰部刻出分隔缝。"""
        if len(member_bboxes) < 2:
            return
        h, w = comp_mask.shape[:2]
        if h < 4 or w < 4:
            return

        # 降采样到最大边 <= 256px 做快速多级洪水填充，再映射回原分辨率刻缝
        max_side = max(h, w)
        scale = 256.0 / float(max_side) if max_side > 256 else 1.0
        ds_w = max(4, int(round(w * scale)))
        ds_h = max(4, int(round(h * scale)))
        if scale < 1.0:
            ds_comp = (cv2.resize(comp_mask, (ds_w, ds_h), interpolation=cv2.INTER_AREA) > 0).astype(np.uint8) * 255
        else:
            ds_comp = comp_mask
        ds_bool = ds_comp > 0
        if not np.any(ds_bool):
            return

        dist = cv2.distanceTransform(np.where(ds_bool, np.uint8(255), np.uint8(0)), cv2.DIST_L2, 5)
        max_dist = float(dist.max())
        if max_dist <= 0.0:
            return
        dist_u8 = np.clip(np.round(dist * (255.0 / max_dist)), 0, 255).astype(np.uint8)

        # 按框面积从小到大播种（重叠区域由较小框优先占有）
        order = sorted(
            range(len(member_bboxes)),
            key=lambda i: max(0.0, float(member_bboxes[i][2] - member_bboxes[i][0]))
            * max(0.0, float(member_bboxes[i][3] - member_bboxes[i][1])),
        )
        labels = np.zeros((ds_h, ds_w), dtype=np.int32)
        seeded_count = 0
        ys_comp, xs_comp = np.nonzero(ds_bool)
        for seed_id, idx in enumerate(order, start=1):
            mb = member_bboxes[idx]
            x0 = max(0, min(ds_w - 1, int(np.floor(float(mb[0]) * scale))))
            y0 = max(0, min(ds_h - 1, int(np.floor(float(mb[1]) * scale))))
            x1 = max(x0 + 1, min(ds_w, int(np.ceil(float(mb[2]) * scale))))
            y1 = max(y0 + 1, min(ds_h, int(np.ceil(float(mb[3]) * scale))))
            roi = labels[y0:y1, x0:x1]
            can_seed = ds_bool[y0:y1, x0:x1] & (roi == 0)
            if np.any(can_seed):
                roi[can_seed] = seed_id
                seeded_count += 1
            else:
                # 兜底：若框中心略偏出气泡，取距离框中心最近的气泡像素播种
                cx = 0.5 * (float(mb[0]) + float(mb[2])) * scale
                cy = 0.5 * (float(mb[1]) + float(mb[3])) * scale
                d2 = (xs_comp - cx) ** 2 + (ys_comp - cy) ** 2
                nearest = int(np.argmin(d2))
                ny, nx = int(ys_comp[nearest]), int(xs_comp[nearest])
                if labels[ny, nx] == 0:
                    labels[ny, nx] = seed_id
                    seeded_count += 1

        if seeded_count < 2:
            return

        # 从高距离（气泡腹地中心）向低距离（窄腰部）分 32 级递降做 4-邻域洪水填充
        for level in range(248, -1, -8):
            allowed = ds_bool & (dist_u8 >= level)
            while True:
                unlabeled = allowed & (labels == 0)
                if not np.any(unlabeled):
                    break
                cand = np.zeros_like(labels)
                cand[1:, :] = np.where(cand[1:, :] == 0, labels[:-1, :], cand[1:, :])
                cand[:-1, :] = np.where(cand[:-1, :] == 0, labels[1:, :], cand[:-1, :])
                cand[:, 1:] = np.where(cand[:, 1:] == 0, labels[:, :-1], cand[:, 1:])
                cand[:, :-1] = np.where(cand[:, :-1] == 0, labels[:, 1:], cand[:, :-1])
                grow = unlabeled & (cand > 0)
                if not np.any(grow):
                    break
                labels[grow] = cand[grow]

        if scale < 1.0:
            full_labels = cv2.resize(labels.astype(np.uint16), (w, h), interpolation=cv2.INTER_NEAREST)
        else:
            full_labels = labels

        # 提取不同标签交界线并刻出细分隔缝
        boundary = np.zeros((h, w), dtype=np.uint8)
        diff_h = (full_labels[:, :-1] > 0) & (full_labels[:, 1:] > 0) & (full_labels[:, :-1] != full_labels[:, 1:])
        diff_v = (full_labels[:-1, :] > 0) & (full_labels[1:, :] > 0) & (full_labels[:-1, :] != full_labels[1:, :])
        boundary[:, :-1] |= np.where(diff_h, np.uint8(255), np.uint8(0))
        boundary[:, 1:] |= np.where(diff_h, np.uint8(255), np.uint8(0))
        boundary[:-1, :] |= np.where(diff_v, np.uint8(255), np.uint8(0))
        boundary[1:, :] |= np.where(diff_v, np.uint8(255), np.uint8(0))

        if not np.any(boundary):
            return
        if seam_px > 2:
            k = max(3, (seam_px | 1))
            boundary = cv2.dilate(boundary, np.ones((k, k), dtype=np.uint8), iterations=1)
        carve = (boundary > 0) & (comp_mask > 0) & (~glyph_protect)
        comp_mask[carve] = 0

    @classmethod
    def _split_conjoined_bubbles_in_mask(
        cls,
        bubble_mask: np.ndarray,
        text_items: List[_DetItem],
    ) -> List[Tuple[int, int, np.ndarray]]:
        """检测并切分包含多个独立对白块的连体气泡：
        在 own_bubble_mask 内部于窄腰处刻出 2px 级细分隔缝（保护字形像素），
        让下游 balloon_fill 与蒙版膨胀限制自动将连体双气泡按独立空间处理，
        同时返回显式刻出的人工切缝紧凑裁剪列表 [(x0, y0, uint8_mask), ...] 供页级排版精准还原真实气泡轮廓。
        """
        seams: List[Tuple[int, int, np.ndarray]] = []
        if bubble_mask is None or bubble_mask.size == 0 or len(text_items) < 2:
            return seams
        img_h, img_w = bubble_mask.shape[:2]
        cc_n, cc_labels, cc_stats, _ = cv2.connectedComponentsWithStats(bubble_mask, connectivity=4)
        if cc_n <= 1:
            return seams

        # 将每个 text 归属到覆盖其最多字形像素（>= 50%）的气泡连通域
        groups: Dict[int, List[_DetItem]] = {}
        for it in text_items:
            if it.mask.size == 0:
                continue
            x0, y0 = it.mask_x, it.mask_y
            x1 = min(img_w, x0 + it.mask.shape[1])
            y1 = min(img_h, y0 + it.mask.shape[0])
            if x1 <= x0 or y1 <= y0:
                continue
            glyph_bool = it.mask[: y1 - y0, : x1 - x0] > 0
            total = int(np.count_nonzero(glyph_bool))
            if total == 0:
                continue
            cc_vals = cc_labels[y0:y1, x0:x1][glyph_bool]
            nz_vals = cc_vals[cc_vals > 0]
            if nz_vals.size == 0:
                continue
            counts = np.bincount(nz_vals)
            best_cid = int(counts.argmax())
            if float(counts[best_cid]) / float(total) >= cls._IN_BUBBLE_RATIO:
                groups.setdefault(best_cid, []).append(it)

        seam_px = calc_conjoined_bubble_seam_px(img_h, img_w)

        for cid, members in groups.items():
            if len(members) < 2:
                continue
            rx = int(cc_stats[cid, cv2.CC_STAT_LEFT])
            ry = int(cc_stats[cid, cv2.CC_STAT_TOP])
            rw = int(cc_stats[cid, cv2.CC_STAT_WIDTH])
            rh = int(cc_stats[cid, cv2.CC_STAT_HEIGHT])
            if rw < 4 or rh < 4:
                continue

            comp_bool = cc_labels[ry : ry + rh, rx : rx + rw] == cid
            work_mask = np.where(comp_bool, np.uint8(255), np.uint8(0))

            # 汇总局部成员字形保护掩码与局部坐标 bbox
            glyph_protect = np.zeros((rh, rw), dtype=bool)
            local_bboxes: List[np.ndarray] = []
            for m in members:
                local_bboxes.append(
                    np.array(
                        [
                            float(m.bbox[0]) - rx,
                            float(m.bbox[1]) - ry,
                            float(m.bbox[2]) - rx,
                            float(m.bbox[3]) - ry,
                        ],
                        dtype=np.float32,
                    )
                )
                gx0 = max(rx, m.mask_x)
                gy0 = max(ry, m.mask_y)
                gx1 = min(rx + rw, m.mask_x + m.mask.shape[1])
                gy1 = min(ry + rh, m.mask_y + m.mask.shape[0])
                if gx1 > gx0 and gy1 > gy0:
                    glyph_protect[gy0 - ry : gy1 - ry, gx0 - rx : gx1 - rx] |= (
                        m.mask[gy0 - m.mask_y : gy1 - m.mask_y, gx0 - m.mask_x : gx1 - m.mask_x] > 0
                    )

            # 阶段 A：优先按轮廓凹口切弦分割连体双气泡
            cls._cut_waist_chords(work_mask, local_bboxes, glyph_protect, seam_px)

            # 阶段 B：切弦后若仍有子连通域包含 >=2 个文本块，用距离变换多级分水岭兜底切分
            sub_n, sub_labels = cv2.connectedComponents(work_mask, connectivity=4)
            if sub_n > 1:
                sub_groups: Dict[int, List[np.ndarray]] = {}
                for mb in local_bboxes:
                    cx = int(np.clip(round(0.5 * (float(mb[0]) + float(mb[2]))), 0, rw - 1))
                    cy = int(np.clip(round(0.5 * (float(mb[1]) + float(mb[3]))), 0, rh - 1))
                    scid = int(sub_labels[cy, cx])
                    if scid == 0:
                        bx0, by0 = max(0, int(np.floor(mb[0]))), max(0, int(np.floor(mb[1])))
                        bx1, by1 = min(rw, int(np.ceil(mb[2]))), min(rh, int(np.ceil(mb[3])))
                        patch = sub_labels[by0:by1, bx0:bx1]
                        nz = patch[patch > 0]
                        if nz.size > 0:
                            scid = int(np.bincount(nz).argmax())
                    if scid > 0:
                        sub_groups.setdefault(scid, []).append(mb)
                for scid, grp in sub_groups.items():
                    if len(grp) >= 2:
                        sub_m = np.where(sub_labels == scid, np.uint8(255), np.uint8(0))
                        cls._watershed_split_component(sub_m, grp, glyph_protect, seam_px)
                        work_mask[(sub_labels == scid) & (sub_m == 0)] = 0

            # 回写刻缝结果到全局 bubble_mask（仅修改当前连通域像素），并记录紧凑切缝裁剪
            carved = comp_bool & (work_mask == 0)
            if np.any(carved):
                roi_dst = bubble_mask[ry : ry + rh, rx : rx + rw]
                roi_dst[carved] = 0
                nz = cv2.findNonZero(carved.astype(np.uint8))
                if nz is not None:
                    cx0, cy0, cw, ch = cv2.boundingRect(nz)
                    seam_crop = np.ascontiguousarray(
                        np.where(carved[cy0 : cy0 + ch, cx0 : cx0 + cw], np.uint8(255), np.uint8(0))
                    )
                    seams.append((int(rx + cx0), int(ry + cy0), seam_crop))
        return seams

    @classmethod
    def _glyph_share_in_mask(cls, item: _DetItem, target_mask: np.ndarray) -> float:
        """用完整清洗后的字形掩码（item.mask）像素落入气泡掩码的比例判断文字是否归属气泡内部。

        注意：不可单独改用 item.ink_mask；当低对比度彩色拟声词紧邻白色气泡时，
        局部 Otsu 阈值可能反相，导致 ink_mask 仅残存邻近气泡内的几个白边像素而误判为 100% 在气泡内。
        """
        if target_mask is None:
            return 0.0
        glyph_mask = item.mask
        x0, y0 = item.mask_x, item.mask_y
        if glyph_mask.size == 0:
            return 0.0
        total = int(np.count_nonzero(glyph_mask))
        if total <= 0:
            return 0.0
        img_h, img_w = target_mask.shape[:2]
        sx0 = max(0, -x0)
        sy0 = max(0, -y0)
        dx0 = max(0, x0)
        dy0 = max(0, y0)
        dx1 = min(img_w, x0 + glyph_mask.shape[1])
        dy1 = min(img_h, y0 + glyph_mask.shape[0])
        if dx1 <= dx0 or dy1 <= dy0:
            return 0.0
        sx1 = sx0 + (dx1 - dx0)
        sy1 = sy0 + (dy1 - dy0)
        sub_glyph = glyph_mask[sy0:sy1, sx0:sx1] > 0
        sub_bubble = target_mask[dy0:dy1, dx0:dx1] > 0
        inside = int(np.count_nonzero(sub_glyph & sub_bubble))
        return float(inside) / float(total)

    @classmethod
    def _calc_bubble_edge_tol_px(cls, img_h: int, img_w: int, mask_scale: Optional[float] = None) -> int:
        scale = float(mask_scale) if (mask_scale is not None and mask_scale > 0.0) else get_page_resolution_scale(img_h, img_w)
        return max(1, min(16, int(round(cls._SFX_BUBBLE_EDGE_TOL_PX_1024 * scale))))

    @classmethod
    def _is_onomatopoeia_in_bubble(
        cls,
        item: _DetItem,
        bubble_mask: np.ndarray,
        tolerant_bubble_mask: Optional[np.ndarray] = None,
    ) -> bool:
        """判断拟声词是否完整位于气泡内：有明显笔画突出气泡区域时不视为气泡文本。"""
        raw_share = cls._glyph_share_in_mask(item, bubble_mask)
        if raw_share < cls._SFX_EXEMPT_RAW_IN_BUBBLE_RATIO:
            return False
        if tolerant_bubble_mask is None:
            return True
        tol_share = cls._glyph_share_in_mask(item, tolerant_bubble_mask)
        return tol_share >= cls._SFX_EXEMPT_TOL_IN_BUBBLE_RATIO

    @classmethod
    def _analyze_typography(
        cls,
        item: _DetItem,
        img_h: int = 0,
        img_w: int = 0,
    ) -> Tuple[float, str, int, Optional[List[Quadrilateral]], float, Optional[np.ndarray]]:
        """委托通用排版模块 block_typography 估算字号、方向、行列数、单行子框、倾角与旋转框。"""
        res = analyze_block_typography(
            item.bbox,
            item.mask,
            item.mask_x,
            item.mask_y,
            ink_mask=item.ink_mask,
            ink_x=item.ink_x,
            ink_y=item.ink_y,
            score=float(item.score),
            img_h=img_h,
            img_w=img_w,
        )
        return (
            res.font_size,
            res.direction,
            res.line_count,
            res.sub_textlines,
            res.tilt_deg,
            res.rotated_pts,
        )

    @classmethod
    def _estimate_typography_metrics(
        cls,
        item: _DetItem,
        img_h: int = 0,
        img_w: int = 0,
    ) -> Tuple[float, str, int, Optional[List[Quadrilateral]]]:
        est_f, direction, line_count, sub_quads, _, _ = cls._analyze_typography(item, img_h, img_w)
        return est_f, direction, line_count, sub_quads

    @classmethod
    def _estimate_single_char_font_size(cls, item: _DetItem) -> float:
        est_fs, _, _, _ = cls._estimate_typography_metrics(item)
        return est_fs

    # ------------------------------------------------------------------
    # 长图空白缝隙切片与单页独立推理
    # ------------------------------------------------------------------

    def _needs_long_strip_slicing(
        self,
        orig_h: int,
        orig_w: int,
        det_rearrange_min_effective_short_side: float = 341.0,
    ) -> bool:
        if orig_h <= 0 or orig_w <= 0:
            return False
        long_len = max(orig_h, orig_w)
        short_len = min(orig_h, orig_w)
        asp_ratio = float(long_len) / float(max(short_len, 1))
        if asp_ratio <= self._STRIP_ASPECT_THRESHOLD:
            return False
        target_len = max(256, int(getattr(self, "input_size", 1920)))
        reach_len = 2 * target_len
        if long_len > reach_len:
            return True
        if long_len <= target_len:
            return False
        eff_short = float(short_len) * float(target_len) / float(long_len)
        min_eff_short = max(1.0, min(float(det_rearrange_min_effective_short_side), float(short_len)))
        return eff_short < min_eff_short

    @classmethod
    def _find_flat_scanlines(
        cls,
        image: np.ndarray,
        is_vertical: bool,
        step: int,
        margin: int,
    ) -> np.ndarray:
        """沿长轴逐行/逐列检测平滑纯色带（用于寻找长条漫空白切缝，避免拦腰切断气泡）。"""
        arr = image if is_vertical else np.swapaxes(image, 0, 1)
        long_len, short_len = arr.shape[0], arr.shape[1]
        if short_len <= 1:
            return np.ones((long_len,), dtype=bool)
        if short_len > 2 * margin + 1:
            inner = arr[:, margin : short_len - margin]
        else:
            inner = arr
        if inner.shape[1] <= 1:
            return np.ones((long_len,), dtype=bool)
        if inner.ndim == 3 and inner.shape[2] > 3:
            inner = inner[:, :, :3]
        if inner.dtype != np.uint8:
            inner = np.clip(inner, 0, 255).astype(np.uint8)
        a = inner[:, :-1]
        b = inner[:, 1:]
        diff = np.maximum(a, b) - np.minimum(a, b)
        reduce_axes = tuple(range(1, diff.ndim))
        return np.all(diff <= int(step), axis=reduce_axes)

    @staticmethod
    def _find_best_gutter(
        flat: np.ndarray,
        after: int,
        to: int,
        min_gutter: int,
    ) -> Optional[int]:
        """在 (after, to] 区间内寻找最宽连续平滑缝隙的中点（等宽时优先更靠下的切点）。"""
        n = int(flat.shape[0])
        if n <= 0 or to <= after:
            return None
        padded = np.empty(n + 2, dtype=np.bool_)
        padded[0] = False
        padded[1:-1] = flat
        padded[-1] = False
        starts = np.flatnonzero(~padded[:-1] & padded[1:])
        ends = np.flatnonzero(padded[:-1] & ~padded[1:])
        best_span = 0
        best_mid: Optional[int] = None
        for s_raw, e_raw in zip(starts.tolist(), ends.tolist()):
            if (e_raw - s_raw) < min_gutter:
                continue
            top = max(s_raw, after + 1)
            bottom = min(e_raw, to + 1)
            if top < bottom:
                span = bottom - top
                if span >= best_span:
                    best_span = span
                    best_mid = (top + bottom) // 2
        return best_mid

    def _plan_long_strip_slices(
        self,
        image: np.ndarray,
        det_rearrange_min_effective_short_side: float = 341.0,
    ) -> Optional[Tuple[bool, List[Tuple[int, int, bool, bool]]]]:
        """规划长图单页切片：优先在空白缝隙切出 <= input_size 的完整单片；
        仅当连续无空白跨度超过 2 * input_size 时才强制带重叠切分并标记切边。
        返回 (is_vertical, [(start, end, forced_start, forced_end), ...]) 或 None。
        """
        orig_h, orig_w = image.shape[:2]
        if not self._needs_long_strip_slicing(
            orig_h,
            orig_w,
            det_rearrange_min_effective_short_side=det_rearrange_min_effective_short_side,
        ):
            return None

        is_vertical = orig_h >= orig_w
        long_len = orig_h if is_vertical else orig_w
        short_len = orig_w if is_vertical else orig_h
        target_len = max(256, int(getattr(self, "input_size", 1920)))
        reach_len = 2 * target_len
        half_target = target_len // 2
        min_tail = min(256, target_len // 4)
        tail_merge_limit = int(round(float(target_len) * self._STRIP_TAIL_MERGE_RATIO))
        min_gutter = min(
            max(self._STRIP_MIN_GUTTER, target_len // 8),
            max(self._STRIP_MIN_GUTTER, int(round(float(short_len) * 0.04))),
        )
        margin = max(self._STRIP_FLAT_MARGIN, min(32, int(round(float(short_len) * 0.007))))
        max_overlap = max(1, target_len // 4)
        desired_overlap = max(256, min(512, int(round(float(short_len) * 0.5))))
        forced_overlap = min(max_overlap, desired_overlap)

        flat = self._find_flat_scanlines(image, is_vertical=is_vertical, step=self._STRIP_FLAT_STEP, margin=margin)

        slices: List[Tuple[int, int, bool, bool]] = []
        pos = 0
        prev_forced = False
        while pos < long_len:
            rem = long_len - pos
            if rem <= target_len:
                slices.append((pos, long_len, prev_forced, False))
                break

            rem_flat = flat[pos:]
            if rem <= tail_merge_limit:
                # 剩余长度仅略超单页上限时，仅在能留下完整尾片的位置切分，否则整体并作一片避免碎条
                upper = min(target_len, rem - min_tail)
                cut = (
                    self._find_best_gutter(rem_flat, half_target, upper, min_gutter)
                    if upper > half_target
                    else None
                )
                if cut is None:
                    slices.append((pos, long_len, prev_forced, False))
                    break
                slices.append((pos, pos + cut, prev_forced, False))
                pos += cut
                prev_forced = False
                continue

            cut = self._find_best_gutter(rem_flat, half_target, target_len, min_gutter)
            if cut is None:
                cut = self._find_best_gutter(rem_flat, target_len, min(reach_len, rem), min_gutter)

            if cut is not None:
                if (rem - cut) < min_tail and rem <= reach_len + min_tail:
                    slices.append((pos, long_len, prev_forced, False))
                    break
                slices.append((pos, pos + cut, prev_forced, False))
                pos += cut
                prev_forced = False
                continue

            # 连续超长画面内无任何可用空白缝隙：执行带重叠的强制切分，由重叠片完整检出边界气泡
            end = min(long_len, pos + target_len)
            if (long_len - end) < min_tail:
                slices.append((pos, long_len, prev_forced, False))
                break
            slices.append((pos, end, prev_forced, True))
            pos = max(pos + 1, end - forced_overlap)
            prev_forced = True

        if len(slices) <= 1:
            return None
        return is_vertical, slices

    def _detect_long_strip(
        self,
        image: np.ndarray,
        is_vertical: bool,
        slices: List[Tuple[int, int, bool, bool]],
        text_thr: float,
        sfx_thr: float,
        bubble_thr: float,
        need_bubbles: bool,
        panel_thr: float = 0.40,
        need_panels: bool = False,
        verbose: bool = False,
        result_path_fn=None,
    ) -> List[_DetItem]:
        orig_h, orig_w = image.shape[:2]
        axis_name = "vertical" if is_vertical else "horizontal"
        forced_cnt = sum(1 for _, _, fs, fe in slices if fs or fe)
        spans_preview = [(s, e) for s, e, _, _ in slices]
        self.logger.info(
            f"Koharu Layout HighRes long-strip slicing: original={orig_h}x{orig_w}, "
            f"axis={axis_name}, slices={len(slices)}, forced_overlap_slices={forced_cnt}, spans={spans_preview}"
        )

        mapped_items: List[_DetItem] = []

        for slice_idx, (start, end, forced_start, forced_end) in enumerate(slices):
            slice_img = image[start:end, :] if is_vertical else image[:, start:end]
            if slice_img.size == 0 or slice_img.shape[0] == 0 or slice_img.shape[1] == 0:
                continue

            if verbose:
                try:
                    debug_path = (
                        result_path_fn(f"rearrange_{slice_idx}.png")
                        if result_path_fn
                        else f"result/rearrange_{slice_idx}.png"
                    )
                    parent_dir = os.path.dirname(debug_path)
                    if parent_dir:
                        os.makedirs(parent_dir, exist_ok=True)
                    slice_bgr = (
                        slice_img
                        if slice_img.ndim == 2
                        else cv2.cvtColor(slice_img[:, :, :3], cv2.COLOR_RGB2BGR)
                    )
                    imwrite_unicode(debug_path, slice_bgr, self.logger)
                except Exception as exc:
                    self.logger.warning(f"Failed to save long-strip debug slice {slice_idx}: {exc}")

            slice_items = self._predict_patch_items(
                slice_img,
                text_thr=text_thr,
                sfx_thr=sfx_thr,
                bubble_thr=bubble_thr,
                need_bubbles=need_bubbles,
                panel_thr=panel_thr,
                need_panels=need_panels,
            )
            if not slice_items:
                continue

            slice_len = float(end - start)
            edge_tol = max(6.0, min(16.0, 0.01 * slice_len))

            for item in slice_items:
                x1, y1, x2, y2 = [float(v) for v in item.bbox]
                mh, mw = item.mask.shape[:2] if item.mask.size > 0 else (0, 0)
                if is_vertical:
                    edge_clipped = (
                        (forced_start and (y1 <= edge_tol or (mh > 0 and float(item.mask_y) <= edge_tol)))
                        or (
                            forced_end
                            and (y2 >= slice_len - edge_tol or (mh > 0 and float(item.mask_y + mh) >= slice_len - edge_tol))
                        )
                    )
                    mapped_bbox = np.array(
                        [
                            np.clip(x1, 0.0, float(orig_w)),
                            np.clip(y1 + float(start), 0.0, float(orig_h)),
                            np.clip(x2, 0.0, float(orig_w)),
                            np.clip(y2 + float(start), 0.0, float(orig_h)),
                        ],
                        dtype=np.float32,
                    )
                    mapped_mx = int(item.mask_x)
                    mapped_my = int(item.mask_y) + int(start)
                else:
                    edge_clipped = (
                        (forced_start and (x1 <= edge_tol or (mw > 0 and float(item.mask_x) <= edge_tol)))
                        or (
                            forced_end
                            and (x2 >= slice_len - edge_tol or (mw > 0 and float(item.mask_x + mw) >= slice_len - edge_tol))
                        )
                    )
                    mapped_bbox = np.array(
                        [
                            np.clip(x1 + float(start), 0.0, float(orig_w)),
                            np.clip(y1, 0.0, float(orig_h)),
                            np.clip(x2 + float(start), 0.0, float(orig_w)),
                            np.clip(y2, 0.0, float(orig_h)),
                        ],
                        dtype=np.float32,
                    )
                    mapped_mx = int(item.mask_x) + int(start)
                    mapped_my = int(item.mask_y)

                if mapped_bbox[2] - mapped_bbox[0] < 1.0 or mapped_bbox[3] - mapped_bbox[1] < 1.0:
                    continue

                if item.mask.size > 0:
                    copy_h = min(item.mask.shape[0], max(0, orig_h - mapped_my))
                    copy_w = min(item.mask.shape[1], max(0, orig_w - mapped_mx))
                    mapped_mask = (
                        item.mask[:copy_h, :copy_w].copy()
                        if (copy_h > 0 and copy_w > 0)
                        else np.zeros((0, 0), dtype=np.uint8)
                    )
                else:
                    mapped_mask = item.mask

                mapped_items.append(
                    _DetItem(
                        label=item.label,
                        score=item.score,
                        bbox=mapped_bbox,
                        mask_x=mapped_mx,
                        mask_y=mapped_my,
                        mask=mapped_mask,
                        edge_clipped=edge_clipped,
                    )
                )

        return mapped_items

    def _build_verbose_debug(
        self,
        image_rgb: np.ndarray,
        textlines: List[Quadrilateral],
        raw_mask: np.ndarray,
    ):
        debug_img = image_rgb.copy()
        color_map = {
            "text": (0, 220, 0),
            "onomatopoeia": (255, 140, 0),
        }
        for quad in textlines:
            label = getattr(quad, "det_label", "text")
            color = color_map.get(label, (0, 200, 255))
            pts = quad.pts.astype(np.int32)
            cv2.polylines(debug_img, [pts], True, color, 2)
            ang_deg = math.degrees(float(quad.angle)) - 90.0
            ang_tag = f" a={ang_deg:+.1f}" if abs(ang_deg) >= 3.0 else ""
            tag = f"{label}:{quad.prob:.2f} (fs={int(round(quad.font_size))}{ang_tag})"
            origin = (int(pts[0][0]), max(15, int(pts[0][1]) - 4))
            cv2.putText(debug_img, tag, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA)

        bbox_debug_bgr = cv2.cvtColor(debug_img, cv2.COLOR_RGB2BGR)
        mask_debug_bgr = cv2.cvtColor(raw_mask, cv2.COLOR_GRAY2BGR)
        return (bbox_debug_bgr, mask_debug_bgr)

    async def detect(
        self,
        image: np.ndarray,
        detect_size: int,
        text_threshold: float,
        box_threshold: float,
        unclip_ratio: float,
        verbose: bool = False,
        min_box_area_ratio: float = 0.0009,
        result_path_fn=None,
        det_rearrange_min_effective_short_side: float = 341.0,
        use_sfx_filter: bool = False,
        sfx_filter_include_bubble_text: bool = False,
        bubble_mask: Optional[np.ndarray] = None,
        want_bubble_mask: bool = False,
        want_panels: bool = False,
    ):
        orig_h, orig_w = image.shape[:2] if (image is not None and getattr(image, "ndim", 0) >= 2) else (0, 0)
        self._last_bubble_mask = None
        self._last_bubble_seams = None
        self._last_panels = None
        self._pending_sfx_filter = bool(use_sfx_filter)
        self._pending_sfx_include_bubble = bool(sfx_filter_include_bubble_text)
        self._pending_bubble_mask = bubble_mask
        self._pending_want_bubble_mask = bool(want_bubble_mask)
        self._pending_want_panels = bool(want_panels)
        try:
            # 跳过 CommonDetector 为 <400px 小图添加纯黑边的逻辑，直接走本模型自身的白底 Letterbox 预处理
            result = await self._detect(
                image,
                detect_size,
                text_threshold,
                box_threshold,
                unclip_ratio,
                verbose,
                result_path_fn,
                det_rearrange_min_effective_short_side,
            )
            # 若 CommonDetector 为 <400px 小图补了白/黑边，同步把 bubble_mask / panels 裁回原图尺寸
            if (
                self._last_bubble_mask is not None
                and orig_h > 0
                and orig_w > 0
                and self._last_bubble_mask.shape[:2] != (orig_h, orig_w)
            ):
                self._last_bubble_mask = self._last_bubble_mask[:orig_h, :orig_w].copy()
                if self._last_bubble_seams:
                    clamped_seams: List[Tuple[int, int, np.ndarray]] = []
                    for sx, sy, smask in self._last_bubble_seams:
                        sh, sw = smask.shape[:2]
                        ix0 = max(0, int(sx))
                        iy0 = max(0, int(sy))
                        ix1 = min(orig_w, int(sx) + sw)
                        iy1 = min(orig_h, int(sy) + sh)
                        if ix1 > ix0 and iy1 > iy0:
                            sub = np.ascontiguousarray(
                                smask[iy0 - sy : iy1 - sy, ix0 - sx : ix1 - sx], dtype=np.uint8
                            ).copy()
                            if np.any(sub):
                                clamped_seams.append((ix0, iy0, sub))
                    self._last_bubble_seams = clamped_seams or None
            if self._last_panels is not None and orig_h > 0 and orig_w > 0:
                clamped_panels: List[Tuple[float, float, float, float]] = []
                for px1, py1, px2, py2 in self._last_panels:
                    cx1 = max(0.0, min(float(orig_w), float(px1)))
                    cy1 = max(0.0, min(float(orig_h), float(py1)))
                    cx2 = max(0.0, min(float(orig_w), float(px2)))
                    cy2 = max(0.0, min(float(orig_h), float(py2)))
                    if cx2 - cx1 >= 1.0 and cy2 - cy1 >= 1.0:
                        clamped_panels.append((cx1, cy1, cx2, cy2))
                self._last_panels = clamped_panels
            return result
        finally:
            self._pending_sfx_filter = False
            self._pending_sfx_include_bubble = False
            self._pending_bubble_mask = None
            self._pending_want_bubble_mask = False
            self._pending_want_panels = False

    async def _infer(
        self,
        image: np.ndarray,
        detect_size: int,
        text_threshold: float,
        box_threshold: float,
        unclip_ratio: float,
        verbose: bool = False,
        result_path_fn=None,
        det_rearrange_min_effective_short_side: float = 341.0,
    ):
        if image is None or not isinstance(image, np.ndarray) or image.size == 0 or len(image.shape) < 2:
            self.logger.error("Koharu Layout HighRes: input image is empty or invalid")
            return [], np.zeros((100, 100), dtype=np.uint8), None

        orig_h, orig_w = image.shape[:2]
        if orig_h == 0 or orig_w == 0:
            self.logger.error(f"Koharu Layout HighRes: invalid image dimensions {orig_h}x{orig_w}")
            return [], np.zeros((100, 100), dtype=np.uint8), None

        use_sfx_filter = bool(getattr(self, "_pending_sfx_filter", False))
        sfx_include_bubble = bool(getattr(self, "_pending_sfx_include_bubble", False))
        external_bubble_mask = getattr(self, "_pending_bubble_mask", None)
        want_bubble_mask = bool(getattr(self, "_pending_want_bubble_mask", False))
        want_panels = bool(getattr(self, "_pending_want_panels", False))
        # 始终解码气泡掩码，供暗色气泡防背景泄漏与自身气泡掩码漏框补回使用（仅在 want_bubble_mask 时回传给下游）
        need_bubbles = True

        text_thr = float(max(0.05, min(text_threshold, 0.99)))
        # onomatopoeia 置信度至少 0.40 起步；即使开启 use_sfx_filter 也先解码 onomatopoeia，
        # 避免强拟声词(如 sfx=0.62 / text=0.28)在 query 消歧阶段漏成弱 text 逃过拟声词过滤。
        sfx_thr = max(text_thr, self._DEFAULT_ONOMATOPOEIA_MIN_CONF)
        # 同类重复框 NMS IoU 固定使用 0.50，避免把 DBNet 的 box_threshold（如 0.7）错当成 IoU 放过重复框
        nms_iou = self._DEFAULT_NMS_IOU

        strip_plan = self._plan_long_strip_slices(
            image,
            det_rearrange_min_effective_short_side=det_rearrange_min_effective_short_side,
        )

        if strip_plan is not None:
            is_vertical, slices = strip_plan
            items = self._detect_long_strip(
                image,
                is_vertical=is_vertical,
                slices=slices,
                text_thr=text_thr,
                sfx_thr=sfx_thr,
                bubble_thr=self._DEFAULT_BUBBLE_CONF,
                need_bubbles=need_bubbles,
                panel_thr=self._DEFAULT_PANEL_CONF,
                need_panels=want_panels,
                verbose=verbose,
                result_path_fn=result_path_fn,
            )
            infer_square = float(max(max(e - s for s, e, _, _ in slices), min(orig_h, orig_w)))
        else:
            items = self._predict_patch_items(
                image,
                text_thr=text_thr,
                sfx_thr=sfx_thr,
                bubble_thr=self._DEFAULT_BUBBLE_CONF,
                need_bubbles=need_bubbles,
                panel_thr=self._DEFAULT_PANEL_CONF,
                need_panels=want_panels,
            )
            infer_square = float(max(orig_h, orig_w))

        # 1. 同类 NMS + text 嵌套抑制（保留全量字块与拟声词 bbox 供气泡内自身掩码扩框避让邻框）
        items = self._suppress_duplicates(items, iou_thr=nms_iou)
        all_lettering_boxes = [
            (id(it), it.label, it.bbox.copy()) for it in items if it.label in ("text", "onomatopoeia")
        ]

        # 预先合成气泡掩码，供字形拟合在气泡内部限定背景采样（避免暗色分镜背景触发极性反相）
        bubble_items = [it for it in items if it.label == "bubble"]
        own_bubble_mask = self._compose_bubble_mask(bubble_items, orig_h, orig_w) if need_bubbles else None
        clean_bubble_mask = own_bubble_mask
        if external_bubble_mask is not None and getattr(external_bubble_mask, "ndim", 0) >= 2:
            eh, ew = external_bubble_mask.shape[:2]
            if 0 < eh <= orig_h and 0 < ew <= orig_w:
                ext_bin = (external_bubble_mask > 0).astype(np.uint8) * 255
                if clean_bubble_mask is None:
                    if (eh, ew) == (orig_h, orig_w):
                        clean_bubble_mask = ext_bin
                    else:
                        clean_bubble_mask = np.zeros((orig_h, orig_w), dtype=np.uint8)
                        clean_bubble_mask[:eh, :ew] = ext_bin
                else:
                    clean_bubble_mask = clean_bubble_mask.copy()
                    clean_bubble_mask[:eh, :ew] = cv2.bitwise_or(
                        clean_bubble_mask[:eh, :ew],
                        ext_bin,
                    )

        # RF-DETR 480x480 掩码头的实际插值画布尺寸：长图切片时为最大单片长边，非切片时为整图长边。
        mask_head_scale = max(get_page_resolution_scale(orig_h, orig_w), infer_square / 1024.0)

        # 1.5 在裁切侧边掩码前，补回 RF-DETR 自身掩码头已分割但 bbox 漏框的气泡内紧邻侧列
        if clean_bubble_mask is not None:
            self._expand_bbox_from_own_bubble_mask(
                items, orig_h, orig_w, clean_bubble_mask, all_lettering_boxes, mask_scale=mask_head_scale
            )

        # 2. 对所有文字/拟声词掩码做原图像素级字形拟合、去噪补洞与防切字扩框（多线程并行）
        lettering_to_clean = [it for it in items if it.label in ("text", "onomatopoeia")]
        if len(lettering_to_clean) > 1:
            workers = min(8, len(lettering_to_clean), os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(
                    pool.map(
                        lambda it: self._clean_lettering_mask(it, image, clean_bubble_mask, mask_scale=mask_head_scale),
                        lettering_to_clean,
                    )
                )
        elif lettering_to_clean:
            self._clean_lettering_mask(lettering_to_clean[0], image, clean_bubble_mask, mask_scale=mask_head_scale)

        # 3. 拟声词共享字形合并 + 跨类去重（优先 text）+ 像素级互斥切分与重叠框收缩 + 行首/行尾漏字扩框
        #    注意：在原生拟声词过滤之前执行互斥切分，可让贴靠气泡边缘的独立拟声词（如「ヒヒヒ…」）
        #    先从重叠对白框中剥离自身笔画，既避免后续修复误擦拟声词，也避免其拉偏对白字号与列数。
        items = self._merge_onomatopoeia(items, iou_thr=nms_iou)
        items = self._filter_cross_class_text_sfx(items, iou_thr=nms_iou)
        self._disjoint_lettering_masks(items, orig_h, orig_w)
        self._expand_clipped_line_ends(items, orig_h, orig_w, clean_bubble_mask)

        # 4. 收集自带分镜框（供下游跳过 Kumiko）
        if want_panels:
            panel_items = [it for it in items if it.label == "panel"]
            self._last_panels = [
                (
                    float(np.clip(it.bbox[0], 0.0, float(orig_w))),
                    float(np.clip(it.bbox[1], 0.0, float(orig_h))),
                    float(np.clip(it.bbox[2], 0.0, float(orig_w))),
                    float(np.clip(it.bbox[3], 0.0, float(orig_h))),
                )
                for it in panel_items
                if float(it.bbox[2]) - float(it.bbox[0]) >= 1.0
                and float(it.bbox[3]) - float(it.bbox[1]) >= 1.0
            ]

        # 5. 原生拟声词过滤
        lettering_items = [it for it in items if it.label in ("text", "onomatopoeia")]

        sfx_filtered_count = 0
        if use_sfx_filter and lettering_items:
            combined_bubble_mask = None
            if not sfx_include_bubble and clean_bubble_mask is not None and np.any(clean_bubble_mask):
                combined_bubble_mask = clean_bubble_mask

            tolerant_bubble_mask = None
            if (
                not sfx_include_bubble
                and combined_bubble_mask is not None
                and any(it.label == "onomatopoeia" for it in lettering_items)
            ):
                tol_px = self._calc_bubble_edge_tol_px(orig_h, orig_w, mask_scale=mask_head_scale)
                tolerant_bubble_mask = self._rect_dilate_bin(combined_bubble_mask, tol_px).astype(np.uint8) * 255

            kept_lettering: List[_DetItem] = []
            for it in lettering_items:
                if it.label != "onomatopoeia":
                    kept_lettering.append(it)
                    continue
                if not sfx_include_bubble and combined_bubble_mask is not None:
                    if self._is_onomatopoeia_in_bubble(it, combined_bubble_mask, tolerant_bubble_mask):
                        kept_lettering.append(it)
                        continue
                sfx_filtered_count += 1
            lettering_items = kept_lettering

        if want_bubble_mask:
            seams: List[Tuple[int, int, np.ndarray]] = []
            if own_bubble_mask is not None:
                text_only_items = [it for it in lettering_items if it.label == "text"]
                seams = self._split_conjoined_bubbles_in_mask(own_bubble_mask, text_only_items)
            self._last_bubble_mask = own_bubble_mask
            self._last_bubble_seams = seams or None

        raw_mask = self._compose_union_mask(lettering_items, orig_h, orig_w)

        textlines: List[Quadrilateral] = []
        for it in lettering_items:
            est_fs, est_dir, est_lines, sub_quads, _, rot_pts = self._analyze_typography(it, orig_h, orig_w)
            if rot_pts is not None:
                pts = rot_pts
            else:
                x1, y1, x2, y2 = [float(v) for v in it.bbox]
                pts = np.round(
                    np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)
                ).astype(np.int32)
            if cv2.contourArea(pts) <= 1.0:
                continue
            quad = Quadrilateral(pts, "", float(it.score))
            quad.font_size = float(est_fs)
            quad.estimated_font_size = float(est_fs)
            quad.estimated_line_count = int(est_lines)
            if sub_quads is not None:
                quad.sub_textlines = sub_quads
            quad.direction = est_dir
            quad.assigned_direction = est_dir
            quad.detected_direction = est_dir
            quad.det_label = it.label
            quad.is_block_box = True
            textlines.append(quad)

        self.logger.info(
            f"Koharu Layout HighRes detected {len(textlines)} regions "
            f"(text_thr={text_thr:.2f}, sfx_thr={sfx_thr:.2f}, nms_iou={nms_iou:.2f}, "
            f"sfx_filtered={sfx_filtered_count})"
        )

        debug_img = self._build_verbose_debug(image, textlines, raw_mask) if verbose else None
        return textlines, raw_mask, debug_img
