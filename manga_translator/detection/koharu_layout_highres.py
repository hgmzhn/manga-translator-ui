"""
Koharu Layout HighRes (RF-DETR Seg 2XL, 1920px) 漫画版面与文本实例分割检测器。
模型来源: https://huggingface.co/mayocream/koharu-layout-highres
包含白底左上角 Letterbox 预处理、单 query 消歧、去重/拟声词合并、
原图像素级字形掩码拟合、连体气泡切分及单字字号与方向估算。
"""

import json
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

from ..utils import Quadrilateral, build_det_rearrange_plan, det_rearrange_patch_array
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
    _NESTED_SUPPRESS_RATIO = 0.80
    _SFX_SHARED_GLYPHS_RATIO = 0.50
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
        self._last_panels: Optional[List[Tuple[float, float, float, float]]] = None

    def take_last_bubble_mask(self) -> Optional[np.ndarray]:
        """取出最近一次检测产出的气泡掩码（与原图同尺寸 uint8 0/255）并清空缓存。"""
        mask = self._last_bubble_mask
        self._last_bubble_mask = None
        return mask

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
        onomatopoeia 留给 _merge_onomatopoeia 按共享字形合并。
        """
        if len(items) <= 1:
            return items
        ranked = sorted(range(len(items)), key=lambda i: items[i].score, reverse=True)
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
        scale_ref = float(max(img_h, img_w)) / 1024.0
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

            # 贴边小气泡一端探出气泡外时，在自身纸底连通域内分别校验行首/行尾是否为纯底（仅进 mask，不在此处扩 bbox）
            plain_head = plain_line
            plain_tail = plain_line
            if not plain_line and plain_box and own_paper_u8 is not None:
                paper_restrict = own_paper_u8
                if bubble_crop is not None:
                    inside_cnt = int(np.count_nonzero(inside))
                    if inside_cnt > 0 and float(np.count_nonzero(inside & bubble_crop)) >= 0.70 * float(inside_cnt):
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

                keep_lut = np.zeros(pieces_n, dtype=bool)
                hx0, hy0, hx1, hy1 = crop_w, crop_h, 0, 0
                for pid in range(1, pieces_n):
                    px = int(pieces_stats[pid, cv2.CC_STAT_LEFT])
                    py = int(pieces_stats[pid, cv2.CC_STAT_TOP])
                    pw = int(pieces_stats[pid, cv2.CC_STAT_WIDTH])
                    ph = int(pieces_stats[pid, cv2.CC_STAT_HEIGHT])
                    if max(pw, ph) > line:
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
    def _clean_lettering_mask(
        cls,
        item: _DetItem,
        image_rgb: np.ndarray,
        bubble_mask: Optional[np.ndarray] = None,
    ) -> None:
        """原图像素级字形掩码精修：
        1. 丢弃 RF-DETR 预测到远处其他区域的杂散 mask 噪点（仅保留贴近 bbox 的连通域）；
        2. 回到原图像素做 Otsu 自适应字形拟合，拉回截断的笔画末端与纯底漏检细笔画，
           并按完整字形反向微扩 bbox 防止切字；
        3. 仅在 bbox 内部填充封闭字心/描边内部洞，最后做 2px/1024px 轻量抗锯齿膨胀。
        """
        if item.mask.size == 0:
            return
        img_h, img_w = image_rgb.shape[:2]
        scale_ref = float(max(img_h, img_w)) / 1024.0
        reach = max(1, min(127, int(round(6.0 * scale_ref))))
        margin = max(1, min(127, int(round(2.0 * scale_ref))))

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
                    scale_ref = (float(max(img_h, img_w)) / 1024.0) if (img_h > 0 and img_w > 0) else 1.0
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
        """对齐 D:\\koharu layers.rs：在互斥切分与拟声词去重之后，基于真实单字字号与排布方向，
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
        exp_pad = max(1, min(4, int(round(2.0 * float(max(img_h, img_w)) / 1024.0))))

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
            if box_ink_cnt == 0:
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
    ) -> None:
        """检测并切分包含多个独立对白块的连体气泡：
        在 own_bubble_mask 内部于窄腰处刻出 2px 级细分隔缝（保护字形像素），
        让下游 balloon_fill 与蒙版膨胀限制自动将连体双气泡按独立空间处理。
        """
        if bubble_mask is None or bubble_mask.size == 0 or len(text_items) < 2:
            return
        img_h, img_w = bubble_mask.shape[:2]
        cc_n, cc_labels, cc_stats, _ = cv2.connectedComponentsWithStats(bubble_mask, connectivity=4)
        if cc_n <= 1:
            return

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

        seam_px = max(2, int(round(float(max(img_h, img_w)) / 1024.0 * 2.0)))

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

            # 回写刻缝结果到全局 bubble_mask（仅修改当前连通域像素）
            carved = comp_bool & (work_mask == 0)
            if np.any(carved):
                roi_dst = bubble_mask[ry : ry + rh, rx : rx + rw]
                roi_dst[carved] = 0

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
    def _calc_bubble_edge_tol_px(cls, img_h: int, img_w: int) -> int:
        return max(1, min(16, int(round(cls._SFX_BUBBLE_EDGE_TOL_PX_1024 * float(max(img_h, img_w)) / 1024.0))))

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
    def _estimate_typography_metrics(
        cls,
        item: _DetItem,
        img_h: int = 0,
        img_w: int = 0,
    ) -> Tuple[float, str, int, Optional[List[Quadrilateral]]]:
        """基于字形掩码的跨行投影轮廓同时估算：
        1. 真实单字字号（取不小于中位宽度行的加权中位数，避免整块多行框字号虚高）；
        2. 文本排版方向（'v' / 'h'），可准确识别“宽大于高的多列短竖排气泡”；
        3. 估算的原始列数/行数（过滤窄注音/振假名），供下游 AI 断句与竖排顶格对齐；
        4. 按主列/主行切出的单行子框列表（按阅读顺序排列），仅在下游选用 48px/32px/paddleocr
           等单行 OCR 时按需启用，块级 OCR 保持整块输入不变。
        """
        bw = max(1.0, float(item.bbox[2] - item.bbox[0]))
        bh = max(1.0, float(item.bbox[3] - item.bbox[1]))
        fallback = min(bw, bh)
        default_dir = "v" if bh >= bw else "h"
        if item.mask.size == 0:
            return fallback, default_dir, 1, None

        # 优先使用未膨胀的原图字形墨迹掩码（并与 disjoint 清洗后的 item.mask 求交），
        # 这样振假名与正文字列之间保留清晰缝隙，不会被膨胀粘连成单列。
        source_mask = item.mask
        src_x0, src_y0 = item.mask_x, item.mask_y
        if item.ink_mask is not None and item.ink_mask.size > 0:
            ix0, iy0 = item.ink_x, item.ink_y
            ix1, iy1 = ix0 + item.ink_mask.shape[1], iy0 + item.ink_mask.shape[0]
            mx0, my0 = item.mask_x, item.mask_y
            mx1, my1 = mx0 + item.mask.shape[1], my0 + item.mask.shape[0]
            ox0, oy0 = max(ix0, mx0), max(iy0, my0)
            ox1, oy1 = min(ix1, mx1), min(iy1, my1)
            if ox1 > ox0 and oy1 > oy0:
                inter = (
                    (item.ink_mask[oy0 - iy0 : oy1 - iy0, ox0 - ix0 : ox1 - ix0] > 0)
                    & (item.mask[oy0 - my0 : oy1 - my0, ox0 - mx0 : ox1 - mx0] > 0)
                )
                if np.any(inter):
                    source_mask = np.where(inter, np.uint8(255), np.uint8(0))
                    src_x0, src_y0 = ox0, oy0

        # 将投影统计与单行切分严格限定在当前 bbox（含少量边缘容差）范围内，
        # 防止大块纯白底页面上 _extract_page_ink 沿 plain_line 误吸入的远处其他段落污染行数与 sub_quads。
        scale_clip = (float(max(img_h, img_w)) / 1024.0) if (img_h > 0 and img_w > 0) else 1.0
        bbox_pad = max(4, min(24, int(round(4.0 * scale_clip))))
        bx0_clip = int(np.floor(float(item.bbox[0]))) - bbox_pad
        by0_clip = int(np.floor(float(item.bbox[1]))) - bbox_pad
        bx1_clip = int(np.ceil(float(item.bbox[2]))) + bbox_pad
        by1_clip = int(np.ceil(float(item.bbox[3]))) + bbox_pad
        cx0 = max(src_x0, bx0_clip)
        cy0 = max(src_y0, by0_clip)
        cx1 = min(src_x0 + source_mask.shape[1], bx1_clip)
        cy1 = min(src_y0 + source_mask.shape[0], by1_clip)
        if cx1 > cx0 and cy1 > cy0 and (
            cx0 > src_x0
            or cy0 > src_y0
            or cx1 < src_x0 + source_mask.shape[1]
            or cy1 < src_y0 + source_mask.shape[0]
        ):
            clipped = source_mask[cy0 - src_y0 : cy1 - src_y0, cx0 - src_x0 : cx1 - src_x0]
            if np.any(clipped):
                source_mask = clipped
                src_x0, src_y0 = cx0, cy0

        mask_bin = (source_mask > 0).astype(np.uint32)
        mh, mw = mask_bin.shape[:2]
        if mh < 4 or mw < 4:
            return fallback, default_dir, 1, None

        def _make_run(profile: np.ndarray, axis_is_col: bool, s: int, e: int) -> Optional[Tuple[int, int, float, int]]:
            if e <= s:
                return None
            breadth = e - s
            ink = int(profile[s:e].sum())
            if ink <= 0:
                return None
            slice_any = mask_bin[:, s:e].any(axis=1) if axis_is_col else mask_bin[s:e, :].any(axis=0)
            nz = np.flatnonzero(slice_any)
            length_along = float(int(nz[-1]) - int(nz[0]) + 1) if nz.size > 0 else 0.0
            return (s, breadth, length_along, ink)

        def _extract_runs(axis_is_col: bool) -> Tuple[np.ndarray, List[Tuple[int, int, float, int]]]:
            """两阶段局部峰值切分，返回 (profile, [(start, breadth, length_along, ink_count), ...])：
            1. 先按低噪声门限切出彼此分离的候选段，避免长列的高 peak 削薄或吞掉 1~2 字短列；
            2. 再在每个候选段内部按自身局部峰值 seg_peak // 8 切开微弱粘连桥，保持振假名与噪点抑制能力。
            """
            profile = mask_bin.sum(axis=0) if axis_is_col else mask_bin.sum(axis=1)
            peak = int(profile.max()) if profile.size else 0
            if peak <= 0:
                return profile, []

            low_gap = min(2, peak // 32)
            raw_segments: List[Tuple[int, int]] = []
            seg_start: Optional[int] = None
            prof_list = profile.tolist()
            for i, val in enumerate(prof_list + [0]):
                if val > low_gap and seg_start is None:
                    seg_start = i
                elif val <= low_gap and seg_start is not None:
                    raw_segments.append((seg_start, i))
                    seg_start = None

            runs: List[Tuple[int, int, float, int]] = []
            for seg_s, seg_e in raw_segments:
                seg_slice = profile[seg_s:seg_e]
                seg_peak = int(seg_slice.max())
                if seg_peak <= 0:
                    continue
                # 用第 90 百分位抑制「ー/――/！」等细长竖笔造成的针状尖峰，
                # 防止单列短字（如「ふっー」）被过高的 seg_gap 拦腰切成 2 列并拉崩字号。
                seg_ref = int(np.percentile(seg_slice, 90)) if seg_slice.size >= 10 else seg_peak
                seg_gap = seg_ref // 8
                sub_spans: List[Tuple[int, int]] = []
                sub_start: Optional[int] = None
                for offset, val in enumerate(prof_list[seg_s:seg_e] + [0]):
                    if val > seg_gap and sub_start is None:
                        sub_start = seg_s + offset
                    elif val <= seg_gap and sub_start is not None:
                        sub_spans.append((sub_start, seg_s + offset))
                        sub_start = None
                # 同一连通段内若切出多个子段，仅在谷底明显低于两侧较小峰值（<= 1/6）时保留切分，
                # 避免宽竖杠尖峰把单字连续笔画的浅谷误切为多列。
                if len(sub_spans) >= 2:
                    merged_spans: List[Tuple[int, int]] = [sub_spans[0]]
                    for cs, ce in sub_spans[1:]:
                        ps, pe = merged_spans[-1]
                        left_pk = int(profile[ps:pe].max())
                        right_pk = int(profile[cs:ce].max())
                        valley_min = int(profile[pe:cs].min()) if cs > pe else 0
                        if valley_min > min(left_pk, right_pk) // 6:
                            merged_spans[-1] = (ps, ce)
                        else:
                            merged_spans.append((cs, ce))
                    sub_spans = merged_spans
                for ss, se in sub_spans:
                    run = _make_run(profile, axis_is_col, ss, se)
                    if run is not None:
                        runs.append(run)
            return profile, runs

        def _split_wide_runs(
            runs: List[Tuple[int, int, float, int]],
            profile: np.ndarray,
            axis_is_col: bool,
            ref_size: float,
            depth: int = 0,
        ) -> List[Tuple[int, int, float, int]]:
            """当多列气泡中已有正常列宽参考 ref_size，但局部两列被振假名/微斜粘连成 >= 1.9x 宽 run 时，
            在内部深谷处切开；单 run（无可靠参考列宽）不调用，避免误切「川/門/い」等双竖笔单列。
            """
            if depth >= 4 or ref_size < 6.0:
                return runs
            out: List[Tuple[int, int, float, int]] = []
            margin = max(2, int(round(0.45 * ref_size)))
            min_half_breadth = max(2.0, 0.55 * ref_size)
            for run in runs:
                s, b, _, _ = run
                if float(b) < 1.90 * ref_size or b <= 2 * margin + 1:
                    out.append(run)
                    continue
                seg = profile[s : s + b].astype(np.float32)
                if seg.size >= 5:
                    smooth = np.convolve(seg, np.array([0.25, 0.5, 0.25], dtype=np.float32), mode="same")
                else:
                    smooth = seg
                search = smooth[margin : b - margin]
                if search.size == 0:
                    out.append(run)
                    continue
                v_rel = margin + int(np.argmin(search))
                v_val = float(smooth[v_rel])
                left_peak = float(smooth[:v_rel].max()) if v_rel > 0 else 0.0
                right_peak = float(smooth[v_rel + 1 :].max()) if v_rel + 1 < b else 0.0
                side_min_peak = min(left_peak, right_peak)
                if side_min_peak <= 0.0 or v_val > 0.35 * side_min_peak:
                    out.append(run)
                    continue

                cut_gap = max(v_val, 0.125 * side_min_peak)
                l_end = v_rel
                while l_end > 0 and float(smooth[l_end - 1]) <= cut_gap:
                    l_end -= 1
                r_start = v_rel + 1
                while r_start < b and float(smooth[r_start]) <= cut_gap:
                    r_start += 1

                left_run = _make_run(profile, axis_is_col, s, s + l_end)
                right_run = _make_run(profile, axis_is_col, s + r_start, s + b)
                if (
                    left_run is None
                    or right_run is None
                    or float(left_run[1]) < min_half_breadth
                    or float(right_run[1]) < min_half_breadth
                ):
                    out.append(run)
                    continue
                out.extend(_split_wide_runs([left_run, right_run], profile, axis_is_col, ref_size, depth + 1))
            return out

        def _weighted_median_run(runs: List[Tuple[int, int, float, int]]) -> Optional[Tuple[int, int, float, int]]:
            if not runs:
                return None
            ordered = sorted(runs, key=lambda r: (r[1], r[3]))
            total = sum(r[3] for r in ordered)
            seen = 0
            for run in ordered:
                seen += run[3]
                if 2 * seen >= total:
                    return run
            return ordered[-1]

        def _median_gap(runs: List[Tuple[int, int, float, int]]) -> float:
            if len(runs) < 2:
                return 0.0
            gaps = sorted(float(runs[i + 1][0] - (runs[i][0] + runs[i][1])) for i in range(len(runs) - 1))
            n = len(gaps)
            return gaps[n // 2] if n % 2 == 1 else 0.5 * (gaps[n // 2 - 1] + gaps[n // 2])

        col_profile, col_runs = _extract_runs(axis_is_col=True)
        row_profile, row_runs = _extract_runs(axis_is_col=False)

        mid_col_run = _weighted_median_run(col_runs)
        mid_row_run = _weighted_median_run(row_runs)
        broad_cols = [r for r in col_runs if mid_col_run is not None and 2 * r[1] > mid_col_run[1]]
        broad_rows = [r for r in row_runs if mid_row_run is not None and 2 * r[1] > mid_row_run[1]]
        col_gap = _median_gap(broad_cols)
        row_gap = _median_gap(broad_rows)
        med_broad_col = _weighted_median_run(broad_cols)
        med_broad_row = _weighted_median_run(broad_rows)

        def _count_col_v_segments(col_run: Tuple[int, int, float, int]) -> int:
            s, b, _, _ = col_run
            if b <= 0:
                return 0
            row_any = mask_bin[:, s : s + b].any(axis=1).tolist()
            min_seg_h = max(2, int(round(0.30 * float(b))))
            cnt = 0
            seg_len = 0
            for v in row_any + [False]:
                if v:
                    seg_len += 1
                elif seg_len > 0:
                    if seg_len >= min_seg_h:
                        cnt += 1
                    seg_len = 0
            return cnt

        # 方向判定：默认按高宽比；
        # 1. 对“宽大于高的多列短竖排气泡”（列长 >= 3 字、列间距 >= 1.5x 行距，且半数以上宽列内
        #    确有 >=2 段垂直字符分段，排除单行窄体英文/汉字大标题如 "Twilight Obscura"）纠正为竖排；
        # 2. 对“高大于宽的密集多行横排块”（>=5 条清晰水平行、列投影糊成 >=4 倍行高的宽块、
        #    每行宽度 >= 5 字且行长宽比 > 列长宽比）纠正为横排，避免误伤正常日漫竖排气泡与 2~3 列白描边竖排独白。
        vertical = bh >= bw
        if (
            not vertical
            and med_broad_col is not None
            and len(broad_cols) >= 2
            and med_broad_col[2] >= 3.0 * float(med_broad_col[1])
            and col_gap > row_gap
            and col_gap >= 1.5 * row_gap
        ):
            stacked_cols = sum(1 for r in broad_cols if _count_col_v_segments(r) >= 2)
            if stacked_cols >= max(2, (len(broad_cols) + 1) // 2):
                vertical = True
        elif (
            vertical
            and med_broad_row is not None
            and med_broad_col is not None
            and len(broad_rows) >= 5
            and med_broad_row[1] > 0
            and med_broad_col[1] > 0
        ):
            row_h = float(med_broad_row[1])
            col_w = float(med_broad_col[1])
            row_aspect = float(med_broad_row[2]) / row_h
            col_aspect = float(med_broad_col[2]) / col_w
            if (
                row_gap >= max(2.0, 0.15 * row_h)
                and row_gap > col_gap
                and row_gap >= 1.5 * col_gap
                and col_w >= 4.0 * row_h
                and row_aspect >= 5.0
                and row_aspect > col_aspect
            ):
                vertical = False

        direction = "v" if vertical else "h"
        active_profile = col_profile if vertical else row_profile
        active_runs = col_runs if vertical else row_runs
        mid_run = _weighted_median_run(active_runs)
        if mid_run is None or mid_run[1] <= 0:
            return fallback, direction, 1, None
        broad = [r for r in active_runs if r[1] >= mid_run[1]]
        est_run = _weighted_median_run(broad) or mid_run
        est_f = float(np.clip(float(est_run[1]), min(10.0, fallback), fallback))

        # 多列气泡中若有局部两列被振假名/紧凑列距粘连成 >=1.9x 宽 run，借助其他正常列宽在深谷处拆回单列
        if len(active_runs) >= 2:
            full_along_pre = float(mh if vertical else mw)
            widest_run = max(active_runs, key=lambda r: (r[1], r[3]))
            widest_ink = max(1, widest_run[3])
            widest_density = float(widest_run[3]) / float(max(1, widest_run[1]))
            split_ref = est_f
            # 若 3/4/5 列中有 2 列粘连导致 est_f 虚高，选墨量与密度接近完整实列的独立列宽作为参考，
            # 同时避免把窄振假名误当参考列宽
            substantial = [
                float(r[1])
                for r in active_runs
                if r[1] >= 8
                and r[2] >= 0.50 * full_along_pre
                and float(r[3]) >= 0.25 * float(widest_ink)
                and (float(r[3]) / float(max(1, r[1]))) >= 0.65 * widest_density
            ]
            if substantial:
                min_sub = min(substantial)
                if min_sub < split_ref:
                    split_ref = min_sub
            split_runs = _split_wide_runs(active_runs, active_profile, vertical, split_ref)
            if len(split_runs) > len(active_runs):
                active_runs = split_runs
                mid_run = _weighted_median_run(active_runs) or mid_run
                broad = [r for r in active_runs if r[1] >= mid_run[1]]
                est_run = _weighted_median_run(broad) or mid_run
                est_f = float(np.clip(float(est_run[1]), min(10.0, fallback), fallback))

        # 先合并同列内被极窄间隙断开的并排符号（如竖排 “!?”、“川”），前提是合并后总宽度不超过单字字号 est_f，
        # 避免误把振假名并入正文字列。
        merged_active: List[Tuple[int, int, float, int]] = []
        max_intra_gap = max(4.0, 0.25 * est_f)
        for run in active_runs:
            if merged_active:
                prev = merged_active[-1]
                gap_px = float(run[0] - (prev[0] + prev[1]))
                combined_breadth = (run[0] + run[1]) - prev[0]
                if gap_px <= max_intra_gap and float(combined_breadth) <= est_f * 1.05:
                    merged_active[-1] = (
                        prev[0],
                        combined_breadth,
                        max(prev[2], run[2]),
                        prev[3] + run[3],
                    )
                    continue
            merged_active.append(run)

        # 估算有效主行/列数：过滤窄注音/振假名，同时保留全高细标点列（如纯 “ー…!” 列）
        full_along = float(mh if vertical else mw)
        peak_run_ink = max((r[3] for r in merged_active), default=1)
        main_lines = [
            r for r in merged_active
            if float(r[1]) > 0.55 * est_f
            or (
                float(r[1]) > 0.35 * est_f
                and r[2] >= 0.70 * full_along
                and float(r[3]) >= 0.25 * float(peak_run_ink)
            )
        ]
        line_count = max(1, len(main_lines))

        # 构造按阅读顺序排列的单行子框（竖排从右到左，横排从上到下），供单行 OCR 自动切行复用
        sub_quads: Optional[List[Quadrilateral]] = None
        if len(main_lines) >= 2:
            ordered_lines = sorted(main_lines, key=lambda r: r[0], reverse=vertical)
            pad_across = min(max(2, int(round(0.08 * est_f))), 5)
            pad_along = max(2, int(round(0.14 * est_f)))
            max_x = float(img_w) if img_w > 0 else float(src_x0 + mw + pad_along)
            max_y = float(img_h) if img_h > 0 else float(src_y0 + mh + pad_along)
            built: List[Quadrilateral] = []
            for start, breadth, _, _ in ordered_lines:
                if vertical:
                    col_slice = mask_bin[:, start : start + breadth]
                    nz_y = np.flatnonzero(col_slice.any(axis=1))
                    if nz_y.size == 0:
                        continue
                    sx0 = max(0.0, float(src_x0 + start - pad_across))
                    sx1 = min(max_x, float(src_x0 + start + breadth + pad_across))
                    sy0 = max(0.0, float(src_y0 + int(nz_y[0]) - pad_along))
                    sy1 = min(max_y, float(src_y0 + int(nz_y[-1]) + 1 + pad_along))
                else:
                    row_slice = mask_bin[start : start + breadth, :]
                    nz_x = np.flatnonzero(row_slice.any(axis=0))
                    if nz_x.size == 0:
                        continue
                    sx0 = max(0.0, float(src_x0 + int(nz_x[0]) - pad_along))
                    sx1 = min(max_x, float(src_x0 + int(nz_x[-1]) + 1 + pad_along))
                    sy0 = max(0.0, float(src_y0 + start - pad_across))
                    sy1 = min(max_y, float(src_y0 + start + breadth + pad_across))
                if sx1 - sx0 < 2.0 or sy1 - sy0 < 2.0:
                    continue
                spts = np.round(
                    np.array([[sx0, sy0], [sx1, sy0], [sx1, sy1], [sx0, sy1]], dtype=np.float32)
                ).astype(np.int32)
                sq = Quadrilateral(spts, "", float(item.score))
                sq.font_size = float(est_f)
                sq.direction = direction
                sq.assigned_direction = direction
                built.append(sq)
            if len(built) >= 2:
                sub_quads = built

        return est_f, direction, line_count, sub_quads

    @classmethod
    def _estimate_single_char_font_size(cls, item: _DetItem) -> float:
        est_fs, _, _, _ = cls._estimate_typography_metrics(item)
        return est_fs

    # ------------------------------------------------------------------
    # 长图重排切片支持
    # ------------------------------------------------------------------

    def _detect_rearranged(
        self,
        image: np.ndarray,
        rearrange_plan: dict,
        text_thr: float,
        sfx_thr: float,
        bubble_thr: float,
        need_bubbles: bool,
        panel_thr: float = 0.40,
        need_panels: bool = False,
    ) -> List[_DetItem]:
        orig_h, orig_w = image.shape[:2]
        transpose = rearrange_plan["transpose"]
        h = rearrange_plan["h"]
        w = rearrange_plan["w"]
        pw_num = rearrange_plan["pw_num"]
        rel_step_list = rearrange_plan["rel_step_list"]

        self.logger.info(
            f"Koharu Layout HighRes unified tiling: original={orig_h}x{orig_w}, "
            f"pw_num={pw_num}, transpose={transpose}"
        )

        patch_array = det_rearrange_patch_array(rearrange_plan)
        mapped_items: List[_DetItem] = []

        for patch_idx, patch in enumerate(patch_array):
            if patch.size == 0 or patch.shape[0] == 0 or patch.shape[1] == 0 or np.all(patch == 0):
                continue

            patch_items = self._predict_patch_items(
                patch,
                text_thr=text_thr,
                sfx_thr=sfx_thr,
                bubble_thr=bubble_thr,
                need_bubbles=need_bubbles,
                panel_thr=panel_thr,
                need_panels=need_panels,
            )
            if not patch_items:
                continue

            patch_h, patch_w = patch.shape[:2]
            _pw = patch_w // pw_num
            if _pw <= 0:
                continue

            for item in patch_items:
                x_min, y_min, x_max, y_max = [float(v) for v in item.bbox]
                jj_start = max(0, int(np.floor(x_min / _pw)))
                jj_end = min(pw_num - 1, int(np.floor(max(x_max - 1e-6, x_min) / _pw)))

                for jj in range(jj_start, jj_end + 1):
                    pidx = patch_idx * pw_num + jj
                    if pidx >= len(rel_step_list):
                        continue
                    stripe_l = jj * _pw
                    stripe_r = (jj + 1) * _pw
                    if x_max <= stripe_l or x_min >= stripe_r:
                        continue

                    t = int(round(float(rel_step_list[pidx]) * h))
                    mx1 = max(0.0, min(float(w), max(x_min, float(stripe_l)) - stripe_l))
                    mx2 = max(0.0, min(float(w), min(x_max, float(stripe_r)) - stripe_l))
                    my1 = max(0.0, min(float(h), y_min + t))
                    my2 = max(0.0, min(float(h), y_max + t))
                    if mx2 - mx1 < 1.0 or my2 - my1 < 1.0:
                        continue

                    # 映射实例掩码到条带局部坐标
                    ix0 = max(item.mask_x, stripe_l)
                    ix1 = min(item.mask_x + item.mask.shape[1], stripe_r)
                    iy0 = item.mask_y
                    iy1 = item.mask_y + item.mask.shape[0]
                    if ix1 > ix0 and iy1 > iy0:
                        sub_m = item.mask[iy0 - item.mask_y : iy1 - item.mask_y, ix0 - item.mask_x : ix1 - item.mask_x]
                        dst_x0 = ix0 - stripe_l
                        dst_y0 = iy0 + t
                        copy_h = min(sub_m.shape[0], h - dst_y0)
                        copy_w = min(sub_m.shape[1], w - dst_x0)
                        if copy_h > 0 and copy_w > 0:
                            sub_m = sub_m[:copy_h, :copy_w].copy()
                        else:
                            sub_m = np.zeros((0, 0), dtype=np.uint8)
                    else:
                        dst_x0, dst_y0 = int(round(mx1)), int(round(my1))
                        sub_m = np.zeros((0, 0), dtype=np.uint8)

                    if transpose:
                        mapped_bbox = np.array([my1, mx1, my2, mx2], dtype=np.float32)
                        mapped_mask = sub_m.T.copy() if sub_m.size else sub_m
                        mapped_mx, mapped_my = dst_y0, dst_x0
                    else:
                        mapped_bbox = np.array([mx1, my1, mx2, my2], dtype=np.float32)
                        mapped_mask = sub_m
                        mapped_mx, mapped_my = dst_x0, dst_y0

                    mapped_bbox[0] = np.clip(mapped_bbox[0], 0.0, float(orig_w))
                    mapped_bbox[1] = np.clip(mapped_bbox[1], 0.0, float(orig_h))
                    mapped_bbox[2] = np.clip(mapped_bbox[2], 0.0, float(orig_w))
                    mapped_bbox[3] = np.clip(mapped_bbox[3], 0.0, float(orig_h))
                    if mapped_bbox[2] - mapped_bbox[0] < 1.0 or mapped_bbox[3] - mapped_bbox[1] < 1.0:
                        continue

                    mapped_items.append(
                        _DetItem(
                            label=item.label,
                            score=item.score,
                            bbox=mapped_bbox,
                            mask_x=mapped_mx,
                            mask_y=mapped_my,
                            mask=mapped_mask,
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
            tag = f"{label}:{quad.prob:.2f} (fs={int(round(quad.font_size))})"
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
        self._last_panels = None
        self._pending_sfx_filter = bool(use_sfx_filter)
        self._pending_sfx_include_bubble = bool(sfx_filter_include_bubble_text)
        self._pending_bubble_mask = bubble_mask
        self._pending_want_bubble_mask = bool(want_bubble_mask)
        self._pending_want_panels = bool(want_panels)
        try:
            result = await super().detect(
                image,
                detect_size,
                text_threshold,
                box_threshold,
                unclip_ratio,
                verbose=verbose,
                min_box_area_ratio=min_box_area_ratio,
                result_path_fn=result_path_fn,
                det_rearrange_min_effective_short_side=det_rearrange_min_effective_short_side,
            )
            # 若 CommonDetector 为 <400px 小图补了白/黑边，同步把 bubble_mask / panels 裁回原图尺寸
            if (
                self._last_bubble_mask is not None
                and orig_h > 0
                and orig_w > 0
                and self._last_bubble_mask.shape[:2] != (orig_h, orig_w)
            ):
                self._last_bubble_mask = self._last_bubble_mask[:orig_h, :orig_w].copy()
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
        need_bubbles = want_bubble_mask or (use_sfx_filter and not sfx_include_bubble)

        text_thr = float(max(0.05, min(text_threshold, 0.99)))
        # onomatopoeia 置信度至少 0.40 起步；即使开启 use_sfx_filter 也先解码 onomatopoeia，
        # 避免强拟声词(如 sfx=0.62 / text=0.28)在 query 消歧阶段漏成弱 text 逃过拟声词过滤。
        sfx_thr = max(text_thr, self._DEFAULT_ONOMATOPOEIA_MIN_CONF)
        nms_iou = float(max(0.10, min(box_threshold, 0.95)))

        rearrange_plan = build_det_rearrange_plan(
            image,
            tgt_size=self.input_size,
            min_effective_short_side=det_rearrange_min_effective_short_side,
        )

        if rearrange_plan is not None:
            items = self._detect_rearranged(
                image,
                rearrange_plan=rearrange_plan,
                text_thr=text_thr,
                sfx_thr=sfx_thr,
                bubble_thr=self._DEFAULT_BUBBLE_CONF,
                need_bubbles=need_bubbles,
                panel_thr=self._DEFAULT_PANEL_CONF,
                need_panels=want_panels,
            )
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

        # 1. 同类 NMS + text 嵌套抑制
        items = self._suppress_duplicates(items, iou_thr=nms_iou)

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

        # 2. 对所有文字/拟声词掩码做原图像素级字形拟合、去噪补洞与防切字扩框（多线程并行）
        lettering_to_clean = [it for it in items if it.label in ("text", "onomatopoeia")]
        if len(lettering_to_clean) > 1:
            workers = min(8, len(lettering_to_clean), os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(lambda it: self._clean_lettering_mask(it, image, clean_bubble_mask), lettering_to_clean))
        elif lettering_to_clean:
            self._clean_lettering_mask(lettering_to_clean[0], image, clean_bubble_mask)

        # 3. 拟声词共享字形合并 + 跨类去重（优先 text）+ 像素级重叠字形互斥切分与重叠框收缩 + 行首/行尾漏字扩框
        items = self._merge_onomatopoeia(items, iou_thr=nms_iou)
        items = self._filter_cross_class_text_sfx(items, iou_thr=nms_iou)
        self._disjoint_lettering_masks(items, orig_h, orig_w)
        self._expand_clipped_line_ends(items, orig_h, orig_w, clean_bubble_mask)

        # 4. 收集自带分镜框与气泡掩码（供下游跳过 Kumiko / MangaLens 及原生拟声词过滤保护气泡）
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
                and np.any(combined_bubble_mask)
                and any(it.label == "onomatopoeia" for it in lettering_items)
            ):
                tol_px = self._calc_bubble_edge_tol_px(orig_h, orig_w)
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
            if own_bubble_mask is not None:
                text_only_items = [it for it in lettering_items if it.label == "text"]
                self._split_conjoined_bubbles_in_mask(own_bubble_mask, text_only_items)
            self._last_bubble_mask = own_bubble_mask

        raw_mask = self._compose_union_mask(lettering_items, orig_h, orig_w)

        textlines: List[Quadrilateral] = []
        for it in lettering_items:
            x1, y1, x2, y2 = [float(v) for v in it.bbox]
            pts = np.round(
                np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.float32)
            ).astype(np.int32)
            if cv2.contourArea(pts) <= 1.0:
                continue
            quad = Quadrilateral(pts, "", float(it.score))
            est_fs, est_dir, est_lines, sub_quads = self._estimate_typography_metrics(it, orig_h, orig_w)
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
