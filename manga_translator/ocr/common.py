import itertools
import os
from abc import abstractmethod
from collections import Counter
from typing import List, Optional, Tuple, Union

import networkx as nx
import numpy as np

from ..config import OcrConfig
from ..utils import (
    InfererModule,
    ModelWrapper,
    Quadrilateral,
    TextBlock,
    calc_bbox_mask_overlap_ratio,
)


class CommonOCR(InfererModule):
    def _generate_text_direction(self, bboxes: List[Union[Quadrilateral, TextBlock]]):
        if len(bboxes) > 0:
            if isinstance(bboxes[0], TextBlock):
                for blk in bboxes:
                    for line_idx in range(len(blk.lines)):
                        yield blk, line_idx
            else:
                from ..utils import quadrilateral_can_merge_region

                G = nx.Graph()
                for i, box in enumerate(bboxes):
                    G.add_node(i, box = box)
                for ((u, ubox), (v, vbox)) in itertools.combinations(enumerate(bboxes), 2):
                    if quadrilateral_can_merge_region(ubox, vbox, aspect_ratio_tol=1):
                        G.add_edge(u, v)
                for node_set in nx.algorithms.components.connected_components(G):
                    nodes = list(node_set)
                    # majority vote for direction
                    dirs = [box.direction for box in [bboxes[i] for i in nodes]]
                    majority_dir = Counter(dirs).most_common(1)[0][0]
                    # sort
                    if majority_dir == 'h':
                        nodes = sorted(nodes, key = lambda x: bboxes[x].aabb.y + bboxes[x].aabb.h // 2)
                    elif majority_dir == 'v':
                        nodes = sorted(nodes, key = lambda x: -(bboxes[x].aabb.x + bboxes[x].aabb.w))
                    # yield overall bbox and sorted indices
                    for node in nodes:
                        yield bboxes[node], majority_dir

    def _should_ignore_region(self, region_img: np.ndarray, ignore_bubble: float, 
                              full_image: np.ndarray = None, textline: Quadrilateral = None,
                              ocr_config: OcrConfig = None, bubble_mask: np.ndarray = None) -> bool:
        """
        通用的气泡过滤方法，判断文本区域是否应该被忽略
        
        Args:
            region_img: 裁剪后的文本区域图像（用于简单方法）
            ignore_bubble: 忽略气泡阈值 (0-1)
            full_image: 完整图像（可选，用于高级方法）
            textline: 文本行对象（可选，用于获取坐标）
            ocr_config: OCR配置（可选，用于模型气泡过滤）
            bubble_mask: 当前原图上下文中的气泡蒙版
            
        Returns:
            True: 应该忽略（非气泡区域）
            False: 应该保留（气泡区域）
        """
        from ..utils.bubble import is_ignore

        # 模型气泡过滤（与 ignore_bubble 同阶段，但基于检测模型）
        use_model_filter = bool(getattr(ocr_config, 'use_model_bubble_filter', False)) if ocr_config is not None else False
        if use_model_filter and full_image is not None and textline is not None:
            bbox = textline.aabb
            text_bbox = (int(bbox.x), int(bbox.y), int(bbox.w), int(bbox.h))

            if bubble_mask is not None and np.count_nonzero(bubble_mask) > 0:
                overlap_threshold = float(getattr(ocr_config, 'model_bubble_overlap_threshold', 0.1))
                overlap_threshold = max(0.0, min(1.0, overlap_threshold))
                overlap_ratio = calc_bbox_mask_overlap_ratio(text_bbox, bubble_mask)
                if overlap_ratio < overlap_threshold:
                    self.logger.info(
                        f"Model bubble filter: overlap={overlap_ratio:.3f} < threshold={overlap_threshold:.3f}, filtering region"
                    )
                    return True
        
        # 如果提供了完整图像和文本行，使用高级方法
        if full_image is not None and textline is not None:
            # 获取文本行的边界框
            bbox = textline.aabb
            x, y, w, h = int(bbox.x), int(bbox.y), int(bbox.w), int(bbox.h)
            return is_ignore(region_img, ignore_bubble, full_image, [x, y, w, h])
        
        # 否则使用简单方法
        return is_ignore(region_img, ignore_bubble)

    @staticmethod
    def _select_48px_color_quad(textline: Quadrilateral, direction: str) -> Quadrilateral:
        """为 48px 单行测色模型挑选代表性单行子框：
        当整块检测器（如 koharu_layout_highres）附带了与当前方向一致的 sub_textlines 时，
        选面积最大（字数最完整）的一条单行子框，避免多列整块压扁进 48px 高度导致彩字/描边色失真。
        单行气泡与非整块检测器原样返回 textline。
        """
        subs = getattr(textline, "sub_textlines", None)
        if not isinstance(subs, (list, tuple)) or len(subs) < 2:
            return textline
        pts = getattr(textline, "pts", None)
        if pts is None or getattr(pts, "size", 0) == 0:
            return textline
        px1 = float(pts[:, 0].min())
        py1 = float(pts[:, 1].min())
        px2 = float(pts[:, 0].max())
        py2 = float(pts[:, 1].max())

        best_sq = None
        best_area = 0.0
        for sq in subs:
            sq_pts = getattr(sq, "pts", None)
            if sq_pts is None or getattr(sq_pts, "size", 0) == 0:
                continue
            sq_dir = getattr(sq, "direction", None) or getattr(sq, "assigned_direction", None)
            if sq_dir in ("h", "v") and sq_dir != direction:
                continue
            sx1 = float(sq_pts[:, 0].min())
            sy1 = float(sq_pts[:, 1].min())
            sx2 = float(sq_pts[:, 0].max())
            sy2 = float(sq_pts[:, 1].max())
            if sx2 - sx1 < 2.0 or sy2 - sy1 < 2.0:
                continue
            scx = 0.5 * (sx1 + sx2)
            scy = 0.5 * (sy1 + sy2)
            if scx < px1 or scx > px2 or scy < py1 or scy > py2:
                continue
            area = (sx2 - sx1) * (sy2 - sy1)
            if area > best_area:
                best_area = area
                best_sq = sq

        return best_sq if best_sq is not None else textline

    @classmethod
    def _get_48px_color_region(
        cls,
        image: np.ndarray,
        textline: Quadrilateral,
        direction: str,
        text_height: int = 48,
        max_width: int = 768,
    ) -> np.ndarray:
        """提取专供 48px 测色模型使用的单行 48px 高图像条；超长单行裁取中段 <= max_width。"""
        target_q = cls._select_48px_color_quad(textline, direction)
        region = target_q.get_transformed_region(image, direction, text_height)
        if region is None or region.size == 0 or (region.ndim >= 2 and region.shape[1] <= 0):
            region = textline.get_transformed_region(image, direction, text_height)
        if region is not None and region.ndim >= 2 and max_width > 0 and region.shape[1] > max_width:
            start = (region.shape[1] - max_width) // 2
            region = region[:, start : start + max_width].copy()
        return region

    @staticmethod
    def _is_achromatic_region(
        region: Optional[np.ndarray],
        p99_thr: float = 10.0,
        max_thr: int = 24,
    ) -> bool:
        """判断送入测色的图像裁片本身是否为纯黑白/灰度区（无彩色像素）。
        同时要求 99% 分位通道色差 <= p99_thr 且最大色差 <= max_thr，
        既能过滤黑白漫轻微压缩色噪，又确保哪怕只有个别彩色字符也不会误判为灰度。
        """
        if region is None or not isinstance(region, np.ndarray) or region.size == 0:
            return False
        if region.ndim == 2 or (region.ndim == 3 and region.shape[2] == 1):
            return True
        if region.ndim != 3 or region.shape[2] < 3:
            return False
        rgb = region[:, :, :3]
        chroma = rgb.max(axis=-1).astype(np.int16) - rgb.min(axis=-1).astype(np.int16)
        if int(chroma.max()) > max_thr:
            return False
        return float(np.percentile(chroma, 99)) <= p99_thr

    @classmethod
    def _sanitize_48px_colors(
        cls,
        region: Optional[np.ndarray],
        fg_rgb: Tuple[int, int, int],
        bg_rgb: Tuple[int, int, int],
    ) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
        """若输入图像裁片本身为纯黑白/灰度区，则将 48px 神经网络回归出的轻微偏色
        去色归回中性灰（R=G=B），避免在黑白漫上幻觉出黄绿/米褐描边绕过 fg_bg_compare。
        """
        if not cls._is_achromatic_region(region):
            return fg_rgb, bg_rgb
        fg_luma = min(max(int(round(0.299 * fg_rgb[0] + 0.587 * fg_rgb[1] + 0.114 * fg_rgb[2])), 0), 255)
        bg_luma = min(max(int(round(0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2])), 0), 255)
        return (fg_luma, fg_luma, fg_luma), (bg_luma, bg_luma, bg_luma)

    async def recognize(self, image: np.ndarray, textlines: List[Quadrilateral], config: OcrConfig, verbose: bool = False, bubble_mask: np.ndarray = None) -> List[Quadrilateral]:
        '''
        Performs the optical character recognition, using the `textlines` as areas of interests.
        Returns a `textlines` list with the `textline.text` property set to the detected text string.
        '''
        if bool(getattr(config, 'use_model_bubble_filter', False)):
            threshold = float(getattr(config, 'model_bubble_overlap_threshold', 0.1))
            self.logger.info(f"Model bubble filter enabled (overlap_threshold={threshold:.3f})")
        return await self._recognize(image, textlines, config, verbose, bubble_mask=bubble_mask)

    @abstractmethod
    async def _recognize(self, image: np.ndarray, textlines: List[Quadrilateral], config: OcrConfig, verbose: bool = False, bubble_mask: np.ndarray = None) -> List[Quadrilateral]:
        pass


class OfflineOCR(CommonOCR, ModelWrapper):
    _MODEL_SUB_DIR = 'ocr'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.use_gpu = False  # 子类应该在 _load 中设置这个标志

    async def _recognize(self, *args, **kwargs):
        result = await self.infer(*args, **kwargs)
        return result

    @abstractmethod
    async def _infer(self, image: np.ndarray, textlines: List[Quadrilateral], args: OcrConfig, verbose: bool = False, bubble_mask: np.ndarray = None) -> List[Quadrilateral]:
        pass

    def _cleanup_ocr_memory(self, *objects, force_gpu_cleanup: bool = False):
        """
        OCR 模块统一的内存清理方法
        
        Args:
            *objects: 要删除的对象（变量名或对象引用）
            force_gpu_cleanup: 是否强制清理 GPU 显存
            
        Example:
            # 清理单个对象
            self._cleanup_ocr_memory(region)
            
            # 清理多个对象
            self._cleanup_ocr_memory(region, image_tensor, ret)
            
            # 清理并强制 GPU 清理
            self._cleanup_ocr_memory(region, image_tensor, force_gpu_cleanup=True)
        """
#         import gc
        
        # 删除传入的对象
        for obj in objects:
            try:
                del obj
            except Exception:
                pass
        
        # 如果使用 GPU 或强制清理，清理 GPU 显存
        if force_gpu_cleanup or (hasattr(self, 'use_gpu') and self.use_gpu):
            try:
                import torch
                if torch.cuda.is_available():
                    pass
            except Exception:
                pass
        
        # 轻量级垃圾回收（不强制完整 GC，避免性能影响）
        # 主进程会在批次结束时进行完整的 gc.collect()
        
    def _cleanup_batch_data(self, *data_lists, force_gpu_cleanup: bool = False):
        """
        清理批量数据（列表、字典等容器）
        
        Args:
            *data_lists: 要清理的数据容器（list, dict 等）
            force_gpu_cleanup: 是否强制清理 GPU 显存
            
        Example:
            # 清理列表
            self._cleanup_batch_data(region_imgs, quadrilaterals)
            
            # 清理字典
            self._cleanup_batch_data(out_regions, texts)
        """
#         import gc
        
        for data in data_lists:
            if data is None:
                continue
                
            try:
                if isinstance(data, list):
                    data.clear()
                elif isinstance(data, dict):
                    data.clear()
                del data
            except Exception:
                pass
        
        # GPU 清理
        if force_gpu_cleanup or (hasattr(self, 'use_gpu') and self.use_gpu):
            try:
                import torch
                if torch.cuda.is_available():
                    pass
            except Exception:
                pass

    def _get_ocr_canvas_width(self, valid_widths: List[int], base_align: int = 4, extra_pad: int = 0) -> int:
        """
        Normalize OCR canvas width to reduce dynamic-shape explosion on cuDNN.
        Env vars:
        - MANGA_OCR_FIXED_WIDTH: force a minimum fixed width when > 0
        - MANGA_OCR_WIDTH_BUCKET: round width up to this bucket on GPU (default: 256)
        """
        max_content_width = max(valid_widths) + max(0, int(extra_pad))
        base_align = max(1, int(base_align))
        aligned_width = base_align * ((max_content_width + base_align - 1) // base_align)

        # CPU path keeps the original fine-grained width for lower memory overhead.
        if not (hasattr(self, 'use_gpu') and self.use_gpu):
            return aligned_width

        fixed_width = int(os.environ.get("MANGA_OCR_FIXED_WIDTH", "0") or 0)
        if fixed_width > 0:
            return max(aligned_width, fixed_width)

        bucket = int(os.environ.get("MANGA_OCR_WIDTH_BUCKET", "256") or 1)
        if bucket <= 1:
            return aligned_width
        return bucket * ((aligned_width + bucket - 1) // bucket)

