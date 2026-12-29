import os
import re
from typing import List

import cv2
import numpy as np
import torch
from PIL import Image

# 在导入 transformers 之前配置 HuggingFace 镜像
os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')
os.environ.setdefault('HF_HUB_ENDPOINT', 'https://hf-mirror.com')

# 禁用 SSL 验证（解决 hf-mirror.com 证书问题）
import ssl

# import urllib.request
ssl._create_default_https_context = ssl._create_unverified_context
os.environ['CURL_CA_BUNDLE'] = ''
os.environ['REQUESTS_CA_BUNDLE'] = ''
os.environ['HF_HUB_DISABLE_SSL_VERIFY'] = '1'

# 直接导入 transformers 组件，不依赖 manga_ocr 库
from transformers import BertJapaneseTokenizer, VisionEncoderDecoderModel, ViTImageProcessor

from ..config import OcrConfig
from ..utils import Quadrilateral, TextBlock, imwrite_unicode, open_pil_image
from .common import OfflineOCR

# ============ 内置 MangaOCR 功能（不依赖 manga_ocr 库）============

class InternalMangaOcr:
    """
    内置的 MangaOCR 实现，不依赖外部 manga_ocr 库
    基于 transformers 的 VisionEncoderDecoderModel
    """
    def __init__(self, pretrained_model_name_or_path="kha-white/manga-ocr-base", device="cpu", logger=None):
        self.logger = logger
        from ..utils.inference import ensure_serial_mps_loading
        ensure_serial_mps_loading(device)

        # 加载模型组件
        self.processor = ViTImageProcessor.from_pretrained(pretrained_model_name_or_path)
        self.tokenizer = BertJapaneseTokenizer.from_pretrained(pretrained_model_name_or_path)
        self.model = VisionEncoderDecoderModel.from_pretrained(pretrained_model_name_or_path)
        
        # 移动到指定设备
        self.device = device
        self.model.to(device)
        self.model.eval()
    
    def __call__(self, img_or_path, return_prob: bool = False):
        """
        识别图像中的文本
        
        Args:
            img_or_path: PIL.Image 或图像路径
            return_prob: 是否同时返回平均 token 置信度 (text, prob)
            
        Returns:
            str 或 (str, float)
        """
        if isinstance(img_or_path, str):
            img = open_pil_image(img_or_path, eager=False)
        elif isinstance(img_or_path, Image.Image):
            img = img_or_path
        else:
            raise ValueError(f"img_or_path must be a path or PIL.Image; got: {type(img_or_path)}")
        
        # 转换为灰度再转回 RGB（manga_ocr 的预处理方式）
        img = img.convert("L").convert("RGB")
        
        # 预处理
        pixel_values = self.processor(img, return_tensors="pt").pixel_values
        pixel_values = pixel_values.to(self.device)
        
        # 生成文本（可选输出 token 置信度）
        prob = None
        with torch.no_grad():
            if return_prob:
                try:
                    outputs = self.model.generate(
                        pixel_values,
                        max_length=300,
                        return_dict_in_generate=True,
                        output_scores=True,
                    )
                except TypeError:
                    outputs = self.model.generate(pixel_values, max_length=300)
            else:
                outputs = self.model.generate(pixel_values, max_length=300)

        if hasattr(outputs, "sequences"):
            generated_ids = outputs.sequences[0].cpu()
            scores = getattr(outputs, "scores", None)
            if return_prob and scores:
                prob = self._compute_generation_prob(outputs, generated_ids)
        else:
            generated_ids = outputs[0].cpu()
        
        # 解码
        text = self.tokenizer.decode(generated_ids, skip_special_tokens=True)
        
        # 后处理
        text = self._post_process(text)

        if return_prob:
            if not text:
                return text, 0.0
            return text, (prob if prob is not None else 0.9)
        return text

    def _compute_generation_prob(self, outputs, generated_ids):
        """Compute beam-aware geometric mean token probability for the winning sequence."""
        scores = getattr(outputs, "scores", None)
        if not scores:
            return None

        special_ids = set(getattr(self.tokenizer, "all_special_ids", []) or [])
        stop_ids = {
            tok_id
            for tok_id in (
                getattr(self.tokenizer, "eos_token_id", None),
                getattr(self.tokenizer, "sep_token_id", None),
            )
            if tok_id is not None
        }
        beam_indices = getattr(outputs, "beam_indices", None)
        token_logprobs = []

        compute_fn = getattr(self.model, "compute_transition_scores", None)
        if callable(compute_fn):
            try:
                transition_scores = compute_fn(
                    outputs.sequences,
                    scores,
                    beam_indices,
                    normalize_logits=True,
                )
                step_logprobs = transition_scores[0].detach().cpu()
                for lp_tensor, tok_id_tensor in zip(step_logprobs, generated_ids[1:]):
                    tok_id = int(tok_id_tensor.item())
                    if tok_id in stop_ids:
                        break
                    if tok_id in special_ids:
                        continue
                    lp = float(lp_tensor.item())
                    if np.isfinite(lp):
                        token_logprobs.append(lp)
                if token_logprobs:
                    return float(np.clip(np.exp(float(np.mean(token_logprobs))), 0.0, 1.0))
            except Exception:
                token_logprobs.clear()

        beam_row_indices = None
        if beam_indices is not None:
            beam_row_indices = beam_indices[0].detach().cpu().tolist()

        for step_idx, (step_logits, tok_id_tensor) in enumerate(zip(scores, generated_ids[1:])):
            tok_id = int(tok_id_tensor.item())
            if tok_id in stop_ids:
                break
            if tok_id in special_ids:
                continue
            row_idx = 0
            if beam_row_indices is not None and step_idx < len(beam_row_indices):
                candidate_row = int(beam_row_indices[step_idx])
                if 0 <= candidate_row < step_logits.shape[0]:
                    row_idx = candidate_row
            log_probs = torch.log_softmax(step_logits[row_idx].float(), dim=-1)
            if 0 <= tok_id < log_probs.shape[0]:
                lp = float(log_probs[tok_id].item())
                if np.isfinite(lp):
                    token_logprobs.append(lp)

        if token_logprobs:
            return float(np.clip(np.exp(float(np.mean(token_logprobs))), 0.0, 1.0))

        seq_scores = getattr(outputs, "sequences_scores", None)
        if seq_scores is not None and len(seq_scores) > 0:
            val = float(seq_scores[0].item())
            if np.isfinite(val):
                return float(np.clip(np.exp(val), 0.0, 1.0))
        return None
    
    def _post_process(self, text):
        """后处理识别的文本"""
        # 移除所有空格
        text = "".join(text.split())
        
        # 替换省略号
        text = text.replace("…", "...")
        
        # 处理连续的点
        text = re.sub("[・.]{2,}", lambda x: (x.end() - x.start()) * ".", text)
        
        # 半角转全角（ASCII 和数字）
        try:
            import jaconv
            text = jaconv.h2z(text, ascii=True, digit=True)
        except ImportError:
            # 如果没有 jaconv，使用简单的转换
            pass
        
        return text

class ModelMangaOCR(OfflineOCR):
    _MODEL_MAPPING = {
        # MangaOCR 模型文件（从 GitHub Release 下载）
        'manga_ocr_model': {
            'url': [
                'https://github.com/hgmzhn/manga-translator-ui/releases/download/v1.9.5/manga_ocr_model.7z',
                'https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/manga_ocr_model.7z',
            ],
            'hash': '5dc27bde275ad981818a06de92a77da18383c0db9b915d6faff2b8acbfe35475',
            'archive': {
                'manga_ocr_model/config.json': 'manga_ocr/config.json',
                'manga_ocr_model/preprocessor_config.json': 'manga_ocr/preprocessor_config.json',
                'manga_ocr_model/pytorch_model.bin': 'manga_ocr/pytorch_model.bin',
                'manga_ocr_model/special_tokens_map.json': 'manga_ocr/special_tokens_map.json',
                'manga_ocr_model/tokenizer_config.json': 'manga_ocr/tokenizer_config.json',
                'manga_ocr_model/vocab.txt': 'manga_ocr/vocab.txt',
            },
        },
    }

    def __init__(self, *args, **kwargs):
        os.makedirs(self.model_dir, exist_ok=True)
        super().__init__(*args, **kwargs)
        self.mocr = None
        self.device = 'cpu'

    async def _load(self, device: str):
        # 使用内置的 MangaOCR 实现（不依赖 manga_ocr 库）
        local_manga_ocr_path = os.path.join(self.model_dir, 'manga_ocr')
        model_path = None
        
        # 1. 优先使用本地下载的模型
        if os.path.exists(local_manga_ocr_path) and os.path.exists(os.path.join(local_manga_ocr_path, 'config.json')):
            model_path = local_manga_ocr_path
        else:
            # 2. 兼容旧版本：查找 HuggingFace 缓存
            hf_cache_dir = os.path.expanduser('~/.cache/huggingface/hub')
            if os.path.exists(hf_cache_dir):
                for item in os.listdir(hf_cache_dir):
                    if 'manga-ocr-base' in item.lower():
                        snapshot_dir = os.path.join(hf_cache_dir, item, 'snapshots')
                        if os.path.exists(snapshot_dir):
                            snapshots = os.listdir(snapshot_dir)
                            if snapshots:
                                hf_model_path = os.path.join(snapshot_dir, snapshots[0])
                                if os.path.exists(os.path.join(hf_model_path, 'config.json')):
                                    model_path = hf_model_path
                                    break
        
        # 3. 如果都没找到，使用在线模型
        if model_path is None:
            model_path = "kha-white/manga-ocr-base"
        
        # 使用内置实现
        manga_ocr_device = device if device in ['cuda', 'mps'] else 'cpu'
        self.mocr = InternalMangaOcr(
            pretrained_model_name_or_path=model_path,
            device=manga_ocr_device,
            logger=self.logger
        )
        self.device = manga_ocr_device
        self.use_gpu = manga_ocr_device in ('cuda', 'mps')

    async def _unload(self):
        if getattr(self, 'mocr', None) is not None:
            del self.mocr
            self.mocr = None

    def _run_mocr_single(self, pil_img: Image.Image) -> tuple[str, float]:
        try:
            result = self.mocr(pil_img, return_prob=True)
        except TypeError:
            result = self.mocr(pil_img)
        if isinstance(result, tuple) and len(result) >= 2:
            txt = str(result[0] or '')
            prob = float(result[1])
            return txt, prob
        txt = str(result or '')
        return txt, (0.9 if txt else 0.0)

    async def _infer(self, image: np.ndarray, textlines: List[Quadrilateral], config: OcrConfig, verbose: bool = False, ignore_bubble: int = 0, bubble_mask: np.ndarray = None) -> List[TextBlock]:
        text_height = 48
        ignore_bubble = config.ignore_bubble
        use_model_bubble_filter = bool(getattr(config, 'use_model_bubble_filter', False))
        threshold = 0.2 if config.prob is None else config.prob

        quadrilaterals = list(self._generate_text_direction(textlines))
        is_quadrilaterals = len(quadrilaterals) > 0 and isinstance(quadrilaterals[0][0], Quadrilateral)

        output_regions = []
        for idx, (cur_region, d) in enumerate(quadrilaterals):
            if ignore_bubble > 0 or use_model_bubble_filter:
                filter_region = cur_region.get_transformed_region(image, d, text_height)
                should_ignore = self._should_ignore_region(
                    filter_region,
                    ignore_bubble,
                    image,
                    cur_region,
                    config,
                    bubble_mask=bubble_mask,
                )
                self._cleanup_ocr_memory(filter_region)
                if should_ignore:
                    self.logger.info(
                        f'[FILTERED] Region {idx} ignored - Non-bubble area detected '
                        f'(ignore_bubble={ignore_bubble}, model_filter={use_model_bubble_filter})'
                    )
                    continue

            if isinstance(cur_region, Quadrilateral):
                cur_region.assigned_direction = d
                crop_height = cur_region.aabb.w if d == 'h' else cur_region.aabb.h
                crop_height = max(1, int(crop_height))
                region_img = cur_region.get_transformed_region(image, 'h', crop_height)
            else:
                region_img = cur_region.get_transformed_region(image, d, text_height)

            if verbose and region_img is not None and region_img.size > 0:
                ocr_result_dir = os.environ.get('MANGA_OCR_RESULT_DIR', 'result/ocrs/')
                os.makedirs(ocr_result_dir, exist_ok=True)
                imwrite_unicode(
                    os.path.join(ocr_result_dir, f'{idx}.png'),
                    cv2.cvtColor(region_img, cv2.COLOR_RGB2BGR),
                    self.logger,
                )

            if region_img is None or region_img.size == 0:
                txt, prob = '', 0.0
            else:
                txt, prob = self._run_mocr_single(Image.fromarray(region_img))
            self._cleanup_ocr_memory(region_img)

            if not txt or prob < threshold:
                self.logger.info(f'[FILTERED] prob: {prob:.4f} < threshold: {threshold} - Text: "{txt}"')
                if isinstance(cur_region, Quadrilateral):
                    cur_region.text = ''
                    cur_region.prob = prob
                    cur_region.fg_r = cur_region.fg_g = cur_region.fg_b = 0
                    cur_region.bg_r = cur_region.bg_g = cur_region.bg_b = 255
                    cur_region._has_native_color = False
                else:
                    cur_region.text.append('')
                    cur_region.update_font_colors(np.array([0, 0, 0]), np.array([255, 255, 255]))
                output_regions.append(cur_region)
                continue

            self.logger.info(f'prob: {prob:.4f} {txt}')
            if isinstance(cur_region, Quadrilateral):
                cur_region.text = txt
                cur_region.prob = prob
                cur_region.fg_r = cur_region.fg_g = cur_region.fg_b = 0
                cur_region.bg_r = cur_region.bg_g = cur_region.bg_b = 255
                cur_region._has_native_color = False
            else:
                cur_region.text.append(txt)
                cur_region.update_font_colors(np.array([0, 0, 0]), np.array([255, 255, 255]))
            output_regions.append(cur_region)

        self._cleanup_batch_data(quadrilaterals, force_gpu_cleanup=True)

        if is_quadrilaterals:
            return output_regions
        return textlines
