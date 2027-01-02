
import asyncio
import copy
import json
import logging
import os
import tempfile
import time
import traceback
import unicodedata
from typing import Any, List, Optional, Tuple

import cv2
import langcodes
import matplotlib
import numpy as np
import py3langid as langid
import regex as re
import torch
from PIL import Image, ImageFile

from .config import Colorizer, Config, Inpainter, Ocr, Renderer, TextColorMode, Translator
from .server_paths import normalize_server_resource_path
from .workflow_stages import (
    PipelineStage,
    WorkflowMode,
    WorkflowPlan,
    resolve_workflow_plan,
)
from .utils import (
    BASE_PATH,
    Context,
    ModelWrapper,
    Quadrilateral,
    TextBlock,
    build_bubble_mask_from_mangalens_result,
    build_det_rearrange_plan,
    detect_bubbles_with_mangalens,
    dump_image,
    erode_bubble_mask,
    imwrite_unicode,
    is_valuable_text,
    load_image,
    open_pil_image,
    resolve_effective_region_line_count,
    save_pil_image,
    sort_regions,
    visualize_textblocks,
)
from .utils.batch_skip import BatchInputPlan, input_path, plan_batch_inputs, slice_batch_indices, split_items_by_context_group
from .utils.box_workflow import (
    encode_single_channel_mask_b64,
    ensure_mask_raw_covers_regions,
    load_detected_boxes_payload,
    normalize_lines_array,
    resolve_saved_region_world_lines,
    serialize_detected_panels,
)
from .utils.bubble import calc_region_bubble_overlap_ratio
from .utils.generic import clean_text_for_langid, is_non_linguistic_symbol_char
from .utils.onnx_runtime import set_onnx_gpu_disabled
from .utils.text_filter import match_filter
from .utils.textblock import apply_saved_render_frame_to_region_dict

matplotlib.use('Agg')  # 使用非GUI后端

from .colorization import dispatch as dispatch_colorization
from .colorization import prepare as prepare_colorization
from .colorization import unload as unload_colorization
from .detection import (
    detector_skips_yolo_obb,
    detector_supports_native_bubble_mask,
    detector_supports_native_panels,
    take_detector_bubble_mask,
    take_detector_bubble_seams,
    take_detector_panels,
)
from .detection import dispatch as dispatch_detection
from .detection import prepare as prepare_detection
from .detection import unload as unload_detection
from .detection.imported_yolo import (
    build_mask_from_textlines,
    load_imported_yolo_textlines,
)
from .inpainting import dispatch as dispatch_inpainting
from .inpainting import prepare as prepare_inpainting
from .inpainting import unload as unload_inpainting
from .inpainting.ballon_fill import (
    MODEL_BUBBLE_SHRINK_RATIO,
    PER_BLOCK_CNN_MAX_SIDE,
    inpaint_regions_per_block,
    solid_fill_pure_bubbles,
)
from .mask_refinement import dilate_mask_simple, dispatch as dispatch_mask_refinement
from .ocr import dispatch as dispatch_ocr
from .ocr import prepare as prepare_ocr
from .ocr import unload as unload_ocr
from .ocr.common import should_ignore_bubble_region
from .rendering import dispatch as dispatch_rendering
from .rendering.rich_text import has_content, is_rich_text_document, plain_text_of
from .text_color import NATIVE_COLOR_OCR_ENGINES, normalize_text_color_mode
from .text_color import dispatch as dispatch_text_color
from .text_color import prepare as prepare_text_color
from .text_color import unload as unload_text_color
from .textline_merge import (
    dispatch as dispatch_textline_merge,
    estimate_block_line_count_from_text_geometry,
)
from .translators import (
    dispatch as dispatch_translation,
)
from .translators import (
    prepare as prepare_translation,
)
from .translators import (
    unload as unload_translation,
)
from .translators.common import (
    ISO_639_1_TO_VALID_LANGUAGES,
    KEEP_LANG_SCRIPT_ARABIC,
    KEEP_LANG_SCRIPT_BOPOMOFO,
    KEEP_LANG_SCRIPT_CJK_SHARED,
    KEEP_LANG_SCRIPT_CYRILLIC,
    KEEP_LANG_SCRIPT_HANGUL,
    KEEP_LANG_SCRIPT_KANA,
    KEEP_LANG_SCRIPT_LATIN,
    KEEP_LANG_SCRIPT_THAI,
    KEEP_LANGUAGE_SCRIPT_FAMILIES,
)
from .upscaling import dispatch as dispatch_upscaling
from .upscaling import prepare as prepare_upscaling
from .upscaling import unload as unload_upscaling
from .utils.ai_image_preprocess import normalize_ai_image
from .utils.path_manager import (
    find_inpainted_path,
    find_json_path,
    get_inpainted_path,
    get_json_path,
    get_original_txt_path,
    get_work_image_path,
)
from .utils.translation_text import remove_trailing_period_if_needed

# Will be overwritten by __main__.py if module is being run directly (with python -m)
logger = logging.getLogger('manga_translator')

_WINDOWS_TRANSIENT_REPLACE_WINERRORS = frozenset({5, 32})
_ATOMIC_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15, 0.2, 0.3)


def _atomic_replace_file(src: str, dst: str) -> None:
    """Atomically replace dst with src, retrying briefly on transient Windows locks."""
    for attempt, delay in enumerate((*_ATOMIC_REPLACE_RETRY_DELAYS, None)):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, 'winerror', None)
            is_transient_windows_lock = os.name == 'nt' and (
                isinstance(exc, PermissionError)
                or winerror in _WINDOWS_TRANSIENT_REPLACE_WINERRORS
            )
            if not is_transient_windows_lock or delay is None:
                raise
            logger.warning(
                'Transient error replacing %s -> %s (attempt %d/%d): %s; retrying in %.2fs',
                src,
                dst,
                attempt + 1,
                len(_ATOMIC_REPLACE_RETRY_DELAYS),
                exc,
                delay,
            )
            time.sleep(delay)


def _atomic_write_text_file(path: str, text: str) -> None:
    """Commit a complete UTF-8 text file without truncating the existing file on failure."""
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    temp_path = None
    try:
        fd, temp_path = tempfile.mkstemp(
            dir=directory,
            prefix=f'.{os.path.basename(path)}.',
            suffix='.tmp',
        )
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _atomic_replace_file(temp_path, path)
        temp_path = None
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _translation_plain_text(value) -> str:
    # 薄委托：富文本→纯文本的唯一实现在 rendering.rich_text.plain_text_of
    return plain_text_of(value)


def _has_translation_text(value) -> bool:
    return has_content(value)

ARCHIVE_EXTRACT_IMAGE_DIRNAME = 'original_images'
ARCHIVE_EXTRACT_META_FILENAME = '.extract_meta.json'
_KEEP_LANG_NONE_VALUES = {'', 'NONE', 'OFF', 'DISABLED'}
_KEEP_LANG_SCRIPT_PATTERNS = (
    (KEEP_LANG_SCRIPT_KANA, re.compile(r'[\p{Hiragana}\p{Katakana}]')),
    (KEEP_LANG_SCRIPT_HANGUL, re.compile(r'\p{Hangul}')),
    (KEEP_LANG_SCRIPT_BOPOMOFO, re.compile(r'\p{Bopomofo}')),
    (KEEP_LANG_SCRIPT_CJK_SHARED, re.compile(r'\p{Han}')),
    (KEEP_LANG_SCRIPT_CYRILLIC, re.compile(r'\p{Cyrillic}')),
    (KEEP_LANG_SCRIPT_ARABIC, re.compile(r'\p{Arabic}')),
    (KEEP_LANG_SCRIPT_THAI, re.compile(r'\p{Thai}')),
    (KEEP_LANG_SCRIPT_LATIN, re.compile(r'\p{Latin}')),
)
# Each CJK/Kana/Hangul/Bopomofo glyph carries roughly a syllable/morpheme (~5
# alphabetic letters), so scoring all scripts on one weighted scale preserves
# CJK bubbles with embedded Latin acronyms (e.g. "VIP会员", "BOSS战", "HPが100回復")
# while keeping long Latin/Cyrillic sentences resilient to a stray OCR glyph.
_KEEP_LANG_CJK_CHAR_WEIGHT = 5


class FileTranslationFailure(Exception):
    """Abort the current file while allowing the overall batch to continue."""

    def __init__(self, stage: str, error: Exception):
        self.stage = stage
        self.original_error = error
        message = str(error).strip() or repr(error)
        super().__init__(message)


def _resolve_archive_output_dir_from_extracted_image(image_path: str, output_folder: str) -> Optional[str]:
    """
    如果 image_path 指向输出目录中的压缩包解压图片，返回对应压缩包输出目录。
    例如: <output>/A/B/1/original_images/page.png -> <output>/A/B/1
    """
    if not image_path or not output_folder:
        return None

    image_parent = os.path.normpath(os.path.dirname(image_path))
    if os.path.basename(image_parent) != ARCHIVE_EXTRACT_IMAGE_DIRNAME:
        return None

    meta_path = os.path.join(image_parent, ARCHIVE_EXTRACT_META_FILENAME)
    if not os.path.isfile(meta_path):
        return None

    archive_output_dir = os.path.normpath(os.path.dirname(image_parent))
    output_root_abs = os.path.normcase(os.path.abspath(output_folder))
    archive_output_abs = os.path.normcase(os.path.abspath(archive_output_dir))

    try:
        common = os.path.commonpath([output_root_abs, archive_output_abs])
    except ValueError:
        return None

    if common != output_root_abs:
        return None

    return archive_output_dir


def _count_keep_language_scripts(text: str) -> dict[str, int]:
    normalized = unicodedata.normalize('NFKC', str(text or '').strip())
    if not normalized:
        return {}

    counts: dict[str, int] = {}
    for char in normalized:
        if is_non_linguistic_symbol_char(char) or char == '\u30fc':
            continue

        matched_script = None
        for script_name, pattern in _KEEP_LANG_SCRIPT_PATTERNS:
            if pattern.match(char):
                matched_script = script_name
                break

        if matched_script is not None:
            counts[matched_script] = counts.get(matched_script, 0) + 1
            continue

        category = unicodedata.category(char)
        # Ignore script-neutral combining marks (e.g. NFD Latin accents) and
        # script-neutral modifier letters (e.g. U+02BC modifier apostrophe).
        if category in ('Mn', 'Lm'):
            continue

        counts['OTHER'] = counts.get('OTHER', 0) + 1

    return counts


def _detect_region_keep_language(text: str, keep_lang: Optional[str] = None) -> str:
    """Detect a region's Unicode writing-system family for keep_lang filtering.

    The optional ``keep_lang`` argument is retained for API compatibility;
    detection is deterministic by script family rather than statistical langid.
    """
    del keep_lang
    counts = _count_keep_language_scripts(text)
    if not counts:
        return 'UNKNOWN'

    scores: dict[str, int] = {}
    kana_count = counts.get(KEEP_LANG_SCRIPT_KANA, 0)
    hangul_count = counts.get(KEEP_LANG_SCRIPT_HANGUL, 0)
    bopomofo_count = counts.get(KEEP_LANG_SCRIPT_BOPOMOFO, 0)
    han_count = counts.get(KEEP_LANG_SCRIPT_CJK_SHARED, 0)

    cjk_marker_count = int(kana_count > 0) + int(hangul_count > 0) + int(bopomofo_count > 0)
    if cjk_marker_count > 0:
        if kana_count > 0:
            scores[KEEP_LANG_SCRIPT_KANA] = (
                kana_count + (han_count if cjk_marker_count == 1 else 0)
            ) * _KEEP_LANG_CJK_CHAR_WEIGHT
        if hangul_count > 0:
            scores[KEEP_LANG_SCRIPT_HANGUL] = (
                hangul_count + (han_count if cjk_marker_count == 1 else 0)
            ) * _KEEP_LANG_CJK_CHAR_WEIGHT
        if bopomofo_count > 0:
            scores[KEEP_LANG_SCRIPT_BOPOMOFO] = (
                bopomofo_count + (han_count if cjk_marker_count == 1 else 0)
            ) * _KEEP_LANG_CJK_CHAR_WEIGHT
    elif han_count > 0:
        scores[KEEP_LANG_SCRIPT_CJK_SHARED] = han_count * _KEEP_LANG_CJK_CHAR_WEIGHT

    for script_name in (
        KEEP_LANG_SCRIPT_CYRILLIC,
        KEEP_LANG_SCRIPT_ARABIC,
        KEEP_LANG_SCRIPT_THAI,
        KEEP_LANG_SCRIPT_LATIN,
    ):
        script_count = counts.get(script_name, 0)
        if script_count > 0:
            scores[script_name] = script_count

    other_count = counts.get('OTHER', 0)
    if other_count > 0:
        scores['UNKNOWN'] = other_count

    if not scores:
        return 'UNKNOWN'

    return max(scores.items(), key=lambda item: item[1])[0]


def _keep_language_matches(detected_lang: str, keep_lang: str) -> bool:
    detected = str(detected_lang or '').strip().upper()
    target = str(keep_lang or '').strip().upper()
    if not detected or detected == 'UNKNOWN' or not target:
        return False
    if detected == target:
        return True
    if target in {'CHS', 'CHT'} and detected in {'CHS', 'CHT'}:
        return True
    allowed_families = KEEP_LANGUAGE_SCRIPT_FAMILIES.get(target)
    if allowed_families and detected in allowed_families:
        return True
    return False


class TranslationInterrupt(Exception):
    """
    Can be raised from within a progress hook to prematurely terminate
    the translation.
    """
    pass

def load_dictionary(file_path):
    dictionary = []
    if file_path:
        path_to_check = file_path if os.path.isabs(file_path) else os.path.join(BASE_PATH, file_path)
        if os.path.exists(path_to_check):
            with open(path_to_check, 'r', encoding='utf-8') as file:
                for line_number, line in enumerate(file, start=1):
                    # Ignore empty lines and lines starting with '#' or '//'
                    if not line.strip() or line.strip().startswith('#') or line.strip().startswith('//'):
                        continue
                    # Remove comment parts
                    line = line.split('#')[0].strip()
                    line = line.split('//')[0].strip()
                    parts = line.split()
                    if len(parts) == 1:
                        # If there is only the left part, the right part defaults to an empty string, meaning delete the left part
                        pattern = re.compile(parts[0])
                        dictionary.append((pattern, '', line_number))
                    elif len(parts) == 2:
                        # If both left and right parts are present, perform the replacement
                        pattern = re.compile(parts[0])
                        dictionary.append((pattern, parts[1], line_number))
                    else:
                        logger.error(f'Invalid dictionary entry at line {line_number}: {line.strip()}')
    return dictionary

def apply_dictionary(text, dictionary):
    for pattern, value, line_number in dictionary:
        text = pattern.sub(value, text)
    return text

def _parse_skip_font_scaling_flag(value, default: bool = True) -> bool:
    """Normalize skip_font_scaling values loaded from JSON."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on')
    if value is None:
        return default
    return bool(value)


def _should_use_per_block_canvas_buckets(device: Optional[str]) -> bool:
    """仅在 ROCm（AMD GPU）下默认启用逐块固定画布桶，避免 MIOpen 逐块重编译算子。

    CUDA/MPS/CPU 动态尺寸开销低，默认保持自然正方形以避免无谓补边算力与多倍镜像。
    可通过环境变量 MANGA_INPAINT_CANVAS_BUCKETS=1/0 显式覆写。
    """
    env = os.environ.get("MANGA_INPAINT_CANVAS_BUCKETS", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return (
        isinstance(device, str)
        and device.startswith("cuda")
        and bool(getattr(torch.version, "hip", None))
    )


def _clear_cuda_per_block_caches(device: Optional[Any]) -> None:
    """在非 ROCm 的 NVIDIA CUDA 逐块修复变尺寸或收尾时清理 cuFFT 计划与显存碎片。"""
    device_str = str(device) if device is not None else ""
    if (
        not device_str.startswith("cuda")
        or bool(getattr(torch.version, "hip", None))
        or not torch.cuda.is_available()
    ):
        return
    try:
        dev = torch.device(device_str)
        device_index = dev.index if dev.index is not None else torch.cuda.current_device()
        cufft_cache = getattr(torch.backends.cuda, "cufft_plan_cache", None)
        if cufft_cache is not None:
            try:
                cufft_cache[device_index].clear()
            except Exception:
                cufft_cache.clear()
        with torch.cuda.device(device_index):
            torch.cuda.empty_cache()
    except Exception:
        pass

class MangaTranslator:
    verbose: bool
    ignore_errors: bool
    _gpu_limited_memory: bool
    device: Optional[str]
    kernel_size: Optional[int]
    models_ttl: int
    _progress_hooks: list[Any]
    result_sub_folder: str
    batch_size: int

    _CONTEXT_INTERMEDIATE_FIELDS = (
        'img_rgb',
        'bubble_mask',
        'bubble_mask_failed',
        'bubble_seams',
        'detected_panels',
        'img_colorized',
        'upscaled',
        'img_inpainted',
        'img_rendered',
        'img_render_alpha',
        'img_alpha',
        'mask',
        'mask_raw',
        'textlines',
    )

    def __init__(self, params: dict = {}):
        self.pre_dict = params.get('pre_dict', None)
        self.post_dict = params.get('post_dict', None)
        self.font_family = None
        self.kernel_size = None
        self.device = None
        self.text_output_file = params.get('save_text_file', None)
        self._gpu_limited_memory = False
        self.ignore_errors = False
        self.verbose = False
        self.models_ttl = 0
        self.batch_size = 1  # 默认不批量处理
        self.disable_onnx_gpu = False

        self._progress_hooks = []
        self._file_completed_hooks = []
        self._add_logger_hook()
        
        # 取消检查回调（用于Web服务器等场景）
        self._cancel_check_callback = None

        params = params or {}
        
        self._batch_contexts = []  # 存储批量处理的上下文
        self._batch_configs = []   # 存储批量处理的配置
        # 内存直通载荷：image_name -> load_text 数据 dict（编辑器导出等场景跳过磁盘往返）
        self._preloaded_load_text_payloads = {}
        # batch_concurrent 四并发模式（默认关闭，可通过配置开启）
        self.batch_concurrent = params.get('batch_concurrent', False)
        
        # 添加模型加载状态标志
        self._models_loaded = False
        
        self.parse_init_params(params)
        self.result_sub_folder = ''

        # The flag below controls whether to allow TF32 on matmul. This flag defaults to False
        # in PyTorch 1.12 and later.
        torch.backends.cuda.matmul.allow_tf32 = True

        # The flag below controls whether to allow TF32 on cuDNN. This flag defaults to True.
        torch.backends.cudnn.allow_tf32 = True

        self._model_usage_timestamps = {}
        self._detector_cleanup_task = None
        self.context_size = params.get('context_size', 0)
        self.all_page_translations = []
        self._original_page_texts = []  # 存储原文页面数据，用于并发模式下的上下文
        self._resume_context_pages = []
        self._resume_context_cursor = 0
        self._resume_context_order = {}
        self._colorizer_history_images = []  # 存储最近已上色页面，用于 AI 上色历史参考
        self._batch_progress_offsets = (0, 0)

        # 调试图片管理相关属性
        self._current_image_context = None  # 存储当前处理图片的上下文信息
        self._saved_image_contexts = {}     # 存储批量处理中每个图片的上下文信息
        
        # 日志文件现在由UI层管理，这里不再创建
        self._log_file_path = None
        
        # 过滤列表开关（默认启用）
        self.filter_text_enabled = params.get('filter_text_enabled', True)
        
        # 确保过滤列表文件存在
        try:
            from .runtime_files import ensure_runtime_files
            ensure_runtime_files()
        except Exception:
            pass

    def parse_init_params(self, params: dict):
        self.verbose = params.get('verbose', False)
        self.font_family = params.get('font_family', None)
        self.models_ttl = params.get('models_ttl', 0)
        self.batch_size = params.get('batch_size', 3)  # 批量大小（翻译批次）
        disable_onnx_gpu = params.get('disable_onnx_gpu', False)
        if isinstance(disable_onnx_gpu, str):
            disable_onnx_gpu = disable_onnx_gpu.strip().lower() in ('1', 'true', 'yes', 'on')
        self.disable_onnx_gpu = bool(disable_onnx_gpu)
        set_onnx_gpu_disabled(self.disable_onnx_gpu)
        if self.disable_onnx_gpu:
            logger.info("ONNX GPU acceleration disabled; ONNX Runtime will use CPUExecutionProvider.")
        
        # batch_concurrent 四并发流水线处理（可选功能）
        # 开启后：检测、OCR、修复、翻译四并发，提升处理速度
            
        self.ignore_errors = params.get('ignore_errors', False)
        # check mps for apple silicon or cuda for nvidia
        device = 'mps' if torch.backends.mps.is_available() else 'cuda'
        self.device = device if params.get('use_gpu', False) else 'cpu'
        if self.using_gpu and ( not torch.cuda.is_available() and not torch.backends.mps.is_available()):
            # GPU不可用时，自动回退到CPU而不是抛出异常
            logger.warning(
                'CUDA or Metal compatible device could not be found in torch whilst --use-gpu was set. '
                'Automatically falling back to CPU mode.'
            )
            self.device = 'cpu'
        if params.get('model_dir'):
            ModelWrapper._MODEL_DIR = params.get('model_dir')
        #todo: fix why is kernel size loaded in the constructor
        self.kernel_size=int(params.get('kernel_size', 3))
        # Set input files
        self.input_files = params.get('input', [])
        # Set save_text
        self.save_text = params.get('save_text', False)
        # Set load_text
        self.load_text = params.get('load_text', False)
        self.translate_json_only = params.get('translate_json_only', False)
        self.save_mask = not params.get('no_save_mask', False)
        self.template = params.get('template', False)
        self.attempts = params.get('attempts', -1)
        self._attempts_override_provided = 'attempts' in params
        self.save_quality = params.get('save_quality', 100)
        self.skip_no_text = params.get('skip_no_text', False)
        self.generate_and_export = params.get('generate_and_export', False)
        self.export_from_local_json = params.get('export_from_local_json', False)
        self.colorize_only = params.get('colorize_only', False)
        self.upscale_only = params.get('upscale_only', False)
        self.inpaint_only = params.get('inpaint_only', False)
        self.detect_only = params.get('detect_only', False)
        self.translate_from_boxes = params.get('translate_from_boxes', False)
        
        # 替换翻译模式（从已翻译图片复制翻译数据到生肉图片）
        self.replace_translation = params.get('replace_translation', False)
        
        
        # batch_concurrent 已在初始化时设置并验证

    @property
    def workflow_plan(self) -> WorkflowPlan:
        """Resolve the active workflow mode and pipeline stage plan."""
        return resolve_workflow_plan(self)
        

        
    def _set_image_context(self, config: Config, image=None):
        """设置当前处理图片的上下文信息，用于生成调试图片子文件夹"""
        from .utils.generic import get_image_md5

        # 使用毫秒级时间戳确保唯一性
        timestamp = str(int(time.time() * 1000))
        detection_size = str(getattr(config.detector, 'detection_size', 1024))
        target_lang = getattr(config.translator, 'target_lang', 'unknown')
        translator = getattr(config.translator, 'translator', 'unknown')

        # 计算图片MD5哈希值
        if image is not None:
            file_md5 = get_image_md5(image)
        else:
            file_md5 = "unknown"

        # 生成子文件夹名：{timestamp}-{file_md5}-{detection_size}-{target_lang}-{translator}
        subfolder_name = f"{timestamp}-{file_md5}-{detection_size}-{target_lang}-{translator}"

        self._current_image_context = {
            'subfolder': subfolder_name,
            'file_md5': file_md5,
            'config': config
        }
        
    def _get_image_subfolder(self) -> str:
        """获取当前图片的调试子文件夹名"""
        if self._current_image_context:
            return self._current_image_context['subfolder']
        return ''
    
    def _save_current_image_context(self, image_md5: str):
        """保存当前图片上下文，用于批量处理中保持一致性"""
        if self._current_image_context:
            self._saved_image_contexts[image_md5] = self._current_image_context.copy()

    def _restore_image_context(self, image_md5: str):
        """恢复保存的图片上下文"""
        if image_md5 in self._saved_image_contexts:
            self._current_image_context = self._saved_image_contexts[image_md5].copy()
            return True
        return False

    @property
    def using_gpu(self):
        return self.device.startswith('cuda') or self.device == 'mps'

    async def translate(self, image: Image.Image, config: Config, image_name: str = None, skip_context_save: bool = False, save_info: dict = None) -> Context:
        """
        Translates a single image by calling translate_batch with batch_size=1.
        
        This is a compatibility wrapper. All translation logic is now unified in translate_batch().

        :param image: Input image.
        :param config: Translation config.
        :param image_name: Image file name for saving results.
        :param save_info: Save configuration (output_folder, format, etc.)
        :return: Translation context.
        """
        # Attach image_name to image object for batch processing
        if image_name and not hasattr(image, 'name'):
            image.name = image_name
        
        # Call unified batch translation with single image
        results = await self.translate_batch(
            images_with_configs=[(image, config)],
            batch_size=1,
            save_info=save_info
        )
        
        # Return the single result
        return results[0] if results else Context()

    def _apply_runtime_cli_overrides(self, config: Config) -> Config:
        if (
            config is not None
            and self._attempts_override_provided
            and hasattr(config, 'cli')
            and hasattr(config.cli, 'attempts')
        ):
            config.cli.attempts = self.attempts
        return config


    def _calculate_output_path(self, image_path: str, save_info: dict) -> str:
        """
        计算输出文件的完整路径
        
        Args:
            image_path: 输入图片的路径
            save_info: 包含输出配置的字典，包括：
                - output_folder: 输出文件夹
                - input_folders: 输入文件夹集合
                - format: 输出格式（可选）
                - save_to_source_dir: 是否输出到原图目录的 manga_translator_work/result 子目录
                
        Returns:
            str: 计算后的输出文件完整路径
        """
        output_folder = save_info.get('output_folder')
        input_folders = save_info.get('input_folders', set())
        output_format = save_info.get('format')
        save_to_source_dir = save_info.get('save_to_source_dir', False)
        
        file_path = image_path
        parent_dir = os.path.normpath(os.path.dirname(file_path))
        
        # 检查是否启用了"输出到原图目录"模式
        if save_to_source_dir:
            # 输出到原图所在目录的 manga_translator_work/result 子目录
            final_output_dir = os.path.join(parent_dir, 'manga_translator_work', 'result')
        else:
            # 原有逻辑：使用配置的输出目录
            final_output_dir = output_folder

            # 优先处理压缩包解压目录：<...>/original_images/<image>
            archive_output_dir = _resolve_archive_output_dir_from_extracted_image(file_path, output_folder)
            if archive_output_dir:
                final_output_dir = archive_output_dir
            else:
                # 计算相对路径以保持文件夹结构
                for folder in input_folders:
                    if parent_dir.startswith(folder):
                        relative_path = os.path.relpath(parent_dir, folder)
                        # Normalize path and avoid adding '.' as a directory component
                        if relative_path == '.':
                            final_output_dir = os.path.join(output_folder, os.path.basename(folder))
                        else:
                            final_output_dir = os.path.join(output_folder, os.path.basename(folder), relative_path)
                        # Normalize to use consistent separators
                        final_output_dir = os.path.normpath(final_output_dir)
                        break
        
        os.makedirs(final_output_dir, exist_ok=True)
        
        # 处理输出文件名和格式
        base_filename, _ = os.path.splitext(os.path.basename(file_path))
        if output_format and output_format.strip() and output_format.lower() != 'none':
            output_filename = f"{base_filename}.{output_format}"
        else:
            output_filename = os.path.basename(file_path)
        
        final_output_path = os.path.join(final_output_dir, output_filename)
        return final_output_path

    def _save_translated_image(
        self,
        image: Image.Image,
        output_path: str,
        image_path: str,
        overwrite: bool = True,
        mode_label: str = "BATCH",
        source_image: Optional[Image.Image] = None,
    ) -> Optional[bool]:
        """
        保存翻译后的图片到指定路径
        
        Args:
            image: 要保存的PIL图片对象
            output_path: 输出文件路径
            image_path: 原始图片路径（用于更新翻译映射表）
            overwrite: 是否覆盖已存在的文件
            mode_label: 模式标签（用于日志）
            
        Returns:
            True when saved, None when a post-plan race created the output, otherwise False.
        """
        if not overwrite and os.path.exists(output_path):
            logger.info(f"  -> ⚠️ [{mode_label}] Skipping existing file: {os.path.basename(output_path)}")
            return None
        
        try:
            save_pil_image(
                image,
                output_path,
                source_image=source_image,
                quality=self.save_quality,
            )
            logger.info(f"  -> ✅ [{mode_label}] Saved successfully: {os.path.basename(output_path)}")
            
            # 更新翻译映射表
            self._update_translation_map(image_path, output_path)
            return True
        except Exception as e:
            logger.error(f"Error saving image to {output_path}: {e}")
            return False
    
    def _save_and_cleanup_context(self, ctx: Context, save_info: dict, config: Config = None, mode_label: str = "BATCH") -> bool:
        """
        统一的保存和清理方法：保存翻译结果、导出PSD并清理内存
        
        Args:
            ctx: Context对象
            save_info: 保存信息字典
            config: Config对象（用于PSD导出）
            mode_label: 模式标签（用于日志）
            
        Returns:
            bool: 是否成功保存
        """
        if not save_info or not ctx.result:
            return False
        
        try:
            overwrite = save_info.get('overwrite', True)
            final_output_path = self._calculate_output_path(ctx.image_name, save_info)
            # 记录本次输出目录，供 _save_text_to_file 写入 JSON，供编辑器后续导出时回写到同一位置
            try:
                ctx.final_output_dir = os.path.dirname(final_output_path)
            except Exception:
                pass
            success = self._save_translated_image(
                ctx.result,
                final_output_path,
                ctx.image_name,
                overwrite,
                mode_label,
                source_image=ctx.input,
            )
            if success is None:
                ctx.output_path = final_output_path
                ctx.success = True
                ctx.skipped = True
                ctx.skip_reason = 'existing_output_race'
                ctx.skip_message = f"Output file appeared during processing: {os.path.basename(final_output_path)}"
            elif success:
                ctx.output_path = final_output_path
                ctx.success = True
            else:
                ctx.output_path = None
                self._mark_context_failure(
                    ctx,
                    RuntimeError(f"Failed to save output file: {os.path.basename(final_output_path)}"),
                    stage='saving',
                )
            
            # 导出可编辑PSD（如果启用）
            if success and config and hasattr(config, 'cli') and hasattr(config.cli, 'export_editable_psd') and config.cli.export_editable_psd:
                try:
                    from .utils.photoshop_export import (
                        get_psd_output_path,
                        photoshop_export,
                        resolve_photoshop_font,
                    )
                    psd_path = get_psd_output_path(ctx.image_name)
                    cli_cfg = getattr(config, 'cli', None)
                    default_font = resolve_photoshop_font(config)
                    line_spacing = getattr(config.render, 'line_spacing', None) if hasattr(config, 'render') else None
                    script_only = getattr(cli_cfg, 'psd_script_only', False)
                    photoshop_export(psd_path, ctx, default_font, ctx.image_name, self.verbose, self._result_path, line_spacing, script_only)
                    logger.info(f"  -> ✅ [PSD] Exported editable PSD: {os.path.basename(psd_path)}")
                except Exception as psd_err:
                    logger.error(f"Error exporting PSD for {os.path.basename(ctx.image_name)}: {psd_err}")
            
            # ✅ 保存后立即清理result以释放内存
            ctx.result = None
            
            return bool(ctx.success)
        except Exception as e:
            logger.error(f"Error in _save_and_cleanup_context: {e}")
            self._mark_context_failure(ctx, e, stage='saving')
            return False

    def _save_text_to_file(self, image_path: str, ctx: Context, config: Config = None) -> bool:
        """保存/回写文本区域到JSON（含translation、font_size等渲染后字段），使用新的目录结构"""
        text_output_file = self.text_output_file
        if not text_output_file:
            # 使用新的路径管理器生成JSON路径
            text_output_file = get_json_path(image_path, create_dir=True)

        data = {}
        image_key = os.path.abspath(image_path)

        # Prepare data for JSON serialization
        regions_data = [region.to_dict() for region in ctx.text_regions]

        is_detect_only_save = bool(getattr(ctx, 'detect_only_complete', False))

        global_font_family = ''
        if not is_detect_only_save:
            if config and hasattr(config, 'render'):
                global_font_family = getattr(config.render, 'font_family', None) or ''
            if not global_font_family:
                global_font_family = self.font_family or ''

        for region in regions_data:
            if not is_detect_only_save and not region.get('font_family') and global_font_family:
                region['font_family'] = global_font_family
            region.pop('font_path', None)

        # 强制使用Config中的排版方向和对齐方式覆盖（如果存在）
        # 这是为了确保即使 textline_merge 检测过程使用了 auto，
        # 最终保存时也会反映用户的强制设置（例如全书强制横排）
        if config and hasattr(config, 'render'):
            try:
                # 覆盖方向
                if hasattr(config.render, 'direction'):
                    dir_val = config.render.direction
                    if hasattr(dir_val, 'value'): dir_val = dir_val.value

                    forced_direction = None
                    if dir_val == 'vertical': forced_direction = 'v'
                    elif dir_val == 'horizontal': forced_direction = 'h'

                    if forced_direction:
                        for region in regions_data:
                            region['direction'] = forced_direction

                # 覆盖对齐方式
                if hasattr(config.render, 'alignment'):
                    align_val = config.render.alignment
                    if hasattr(align_val, 'value'): align_val = align_val.value

                    if align_val in ('left', 'center', 'right'):
                        for region in regions_data:
                            region['alignment'] = align_val

            except Exception as e:
                logger.warning(f"Failed to override region settings from config: {e}")

        # 获取图片尺寸（优先使用保存的尺寸，兼容并发模式）
        if hasattr(ctx, 'original_size') and ctx.original_size:
            original_width, original_height = ctx.original_size
        elif ctx.input and hasattr(ctx.input, 'size'):
            original_width, original_height = ctx.input.size
        else:
            # 如果都没有，使用默认值或从图片文件读取
            logger.warning("Cannot determine image dimensions; using defaults")
            original_width, original_height = 0, 0
        
        data_to_save = (
            {
                'detect_only': True,
                'regions': regions_data,
                'original_width': original_width,
                'original_height': original_height,
            }
            if is_detect_only_save
            else {
                'regions': regions_data,
                'original_width': original_width,
                'original_height': original_height,
            }
        )

        preserved_skip_font_scaling = getattr(ctx, 'skip_font_scaling', None)
        if preserved_skip_font_scaling is None and os.path.exists(text_output_file):
            try:
                with open(text_output_file, 'r', encoding='utf-8') as f:
                    existing_data = json.load(f)
                if existing_data and len(existing_data.values()) > 0:
                    existing_image_data = next(iter(existing_data.values()))
                    if isinstance(existing_image_data, dict) and 'skip_font_scaling' in existing_image_data:
                        preserved_skip_font_scaling = _parse_skip_font_scaling_flag(
                            existing_image_data.get('skip_font_scaling'),
                            default=True,
                        )
            except Exception as e:
                logger.warning(f"Failed to preserve skip_font_scaling from existing JSON {text_output_file}: {e}")

        # 仅检测模式：标记 detect_only 且不锁定字号，后续续跑按译文重新排版。
        if is_detect_only_save:
            data_to_save['detect_only'] = True
            data_to_save['skip_font_scaling'] = False
        # 导出原文 / 仅翻译(JSON)：后续导入渲染应重新执行智能排版，不继承旧字号。
        elif (self.template and self.save_text) or self.translate_json_only:
            data_to_save['skip_font_scaling'] = False
        # 导出翻译模式保留固定字号，便于按已生成结果回放。
        elif self.generate_and_export:
            data_to_save['skip_font_scaling'] = True
        elif preserved_skip_font_scaling is not None:
            data_to_save['skip_font_scaling'] = bool(preserved_skip_font_scaling)

        # 渲染过的 ctx，region.translation 已被 prepare_text_replacements_for_layout
        # 就地替换为终稿（translation_raw 保留替换前文本）；标记后 load_text 重渲染
        # 不再二次替换。未渲染的导出（translate_json_only / 导出原文）译文仍是原始的，
        # 保持缺省 False，导入渲染时才应用替换规则。
        if getattr(ctx, 'img_rendered', None) is not None:
            data_to_save['skip_text_replacements'] = True
        
        # 添加超分和上色配置信息
        if config:
            if config.upscale and config.upscale.upscale_ratio:
                data_to_save['upscale_ratio'] = config.upscale.upscale_ratio
                if config.upscale.upscaler:
                    data_to_save['upscaler'] = config.upscale.upscaler
                logger.info(f"Recording upscaling information in JSON: ratio={config.upscale.upscale_ratio}, upscaler={config.upscale.upscaler}")
            
            if config.colorizer and config.colorizer.colorizer and config.colorizer.colorizer != 'none':
                data_to_save['colorizer'] = config.colorizer.colorizer
                logger.info(f"Recording colorization information in JSON: colorizer={config.colorizer.colorizer}")

        # 导入 YOLO 框的导出类模式不保存蒙版，后续由 load_text 缺失 mask 时再补生成
        skip_mask_export = (
            getattr(ctx, 'used_imported_yolo_labels', False) and
            ((self.template and self.save_text) or self.generate_and_export)
        )

        # 保存优化后的蒙版（ctx.mask），而不是原始蒙版（ctx.mask_raw）
        # 这样加载后可以直接使用，无需再次进行蒙版优化
        mask_to_save = None
        mask_is_refined = False
        if ctx.mask is not None:
            mask_to_save = ctx.mask
            mask_is_refined = True

        if is_detect_only_save:
            # 仅检测模式不写入编辑器精炼 mask_raw（避免编辑器打开时自动触发修补），
            # 而是把原始检测笔画蒙版/气泡掩码/分镜框存入独立缓存字段供续跑复用。
            detect_mask_b64 = encode_single_channel_mask_b64(getattr(ctx, 'mask_raw', None))
            if detect_mask_b64:
                data_to_save['detect_mask_raw'] = detect_mask_b64
            if not getattr(ctx, 'bubble_mask_failed', False):
                detect_bubble_b64 = encode_single_channel_mask_b64(getattr(ctx, 'bubble_mask', None))
                if detect_bubble_b64:
                    data_to_save['detect_bubble_mask'] = detect_bubble_b64
            detect_panels = serialize_detected_panels(getattr(ctx, 'detected_panels', None))
            if detect_panels:
                data_to_save['detect_panels'] = detect_panels
        elif skip_mask_export:
            logger.info("Import YOLO labels enabled in export mode: skipping mask save in JSON")
        elif self.save_mask and mask_to_save is not None:
            try:
                import base64

                import cv2
                _, buffer = cv2.imencode('.png', mask_to_save)
                mask_base64 = base64.b64encode(buffer).decode('utf-8')
                data_to_save['mask_raw'] = mask_base64
                data_to_save['mask_is_refined'] = mask_is_refined
            except Exception as e:
                logger.error(f"Failed to encode mask to base64: {e}")

        inpaint_manifest = None
        manifest_matches = None
        inpaint_sidecar_path = None
        if 'mask_raw' in data_to_save and mask_to_save is not None:
            try:
                from manga_translator.utils.inpaint_manifest import (
                    inpaint_manifest_matches,
                    mask_sha256,
                )

                manifest_matches = inpaint_manifest_matches
                inpaint_sidecar_path = get_inpainted_path(image_path, create_dir=False)
                manifest_index = getattr(self, '_inpaint_manifest_index', None) or {}
                generated = manifest_index.get(
                    (os.path.abspath(image_path), mask_sha256(mask_to_save))
                )
                if generated is not None and inpaint_manifest_matches(
                    generated, mask_to_save, inpaint_sidecar_path
                ):
                    inpaint_manifest = generated
            except Exception as manifest_error:
                logger.warning(f"Failed to bind inpaint manifest to project JSON: {manifest_error}")

        # 保留编辑器写入的画笔/印章图层（后端回写不生产这两个键，避免覆盖丢失）
        if os.path.exists(text_output_file):
            try:
                with open(text_output_file, 'r', encoding='utf-8') as f:
                    existing_data = json.load(f)
                if existing_data and len(existing_data.values()) > 0:
                    existing_image_data = next(iter(existing_data.values()))
                    if isinstance(existing_image_data, dict):
                        for overlay_key in ('paint_overlay', 'stamp_overlay', 'paste_overlay'):
                            overlay_value = existing_image_data.get(overlay_key)
                            if isinstance(overlay_value, str) and overlay_value:
                                data_to_save[overlay_key] = overlay_value
                        # 复数贴片列表（可编辑贴片）原样保留，避免后端回写时丢数据
                        paste_overlays_value = existing_image_data.get('paste_overlays')
                        if isinstance(paste_overlays_value, list):
                            data_to_save['paste_overlays'] = list(paste_overlays_value)
                        # A backend rewrite is also a save boundary: preserve an
                        # existing manifest only when it still matches both mask
                        # and the sidecar bytes currently on disk.
                        existing_manifest = existing_image_data.get('inpaint_manifest')
                        if (
                            inpaint_manifest is None
                            and manifest_matches is not None
                            and inpaint_sidecar_path is not None
                            and manifest_matches(existing_manifest, mask_to_save, inpaint_sidecar_path)
                        ):
                            inpaint_manifest = existing_manifest
            except Exception as e:
                logger.debug(f"Failed to preserve overlay layers from existing JSON {text_output_file}: {e}")

        if inpaint_manifest is not None:
            data_to_save['inpaint_manifest'] = inpaint_manifest

        # 记录本次主翻译流程的输出目录，编辑器再次导出时回写到原目录
        final_output_dir = getattr(ctx, 'final_output_dir', None)
        output_path = getattr(ctx, 'output_path', None)
        if final_output_dir:
            data_to_save['last_export_dir'] = final_output_dir
        if output_path and isinstance(output_path, str):
            data_to_save['last_output_path'] = output_path
        elif os.path.exists(text_output_file):
            # 本轮没有写图（例如仅导出 JSON 模式），保留已有的 last_export_dir
            try:
                with open(text_output_file, 'r', encoding='utf-8') as f:
                    existing_data = json.load(f)
                if existing_data and len(existing_data.values()) > 0:
                    existing_image_data = next(iter(existing_data.values()))
                    if isinstance(existing_image_data, dict):
                        if 'last_export_dir' not in data_to_save:
                            preserved_dir = existing_image_data.get('last_export_dir')
                            if preserved_dir:
                                data_to_save['last_export_dir'] = preserved_dir
                        preserved_output = existing_image_data.get('last_output_path')
                        if preserved_output:
                            data_to_save['last_output_path'] = preserved_output
            except Exception as e:
                logger.debug(f"Failed to preserve last_export_dir from existing JSON {text_output_file}: {e}")

        data[image_key] = data_to_save

        try:
            # Use a custom encoder to handle numpy types
            class NumpyEncoder(json.JSONEncoder):
                def default(self, obj):
                    if isinstance(obj, np.integer):
                        return int(obj)
                    if isinstance(obj, np.floating):
                        return float(obj)
                    if isinstance(obj, np.ndarray):
                        return obj.tolist()
                    return super(NumpyEncoder, self).default(obj)

            json_string = json.dumps(data, ensure_ascii=False, indent=4, cls=NumpyEncoder)

            with open(text_output_file, 'wb') as f:
                f.write(json_string.encode('utf-8'))
            ctx.json_path = text_output_file
            logger.info(f"JSON saved to: {text_output_file}")
            return True
        except Exception as e:
            logger.error(f"Failed to write translation file to {text_output_file}: {e}")
            return False

    def _update_existing_json_metadata_after_load_text(self, image_path: str, ctx: Context) -> bool:
        """在 load_text 复用已定稿排版（skip_font_scaling=True）时，只按需更新顶层元数据，不覆写 regions。"""
        text_output_file = find_json_path(image_path)
        if not text_output_file or not os.path.exists(text_output_file):
            return False

        try:
            with open(text_output_file, 'r', encoding='utf-8') as f:
                existing_data = json.load(f)
        except Exception as e:
            logger.error(f"Failed to read existing JSON {text_output_file} for metadata update: {e}")
            return False

        if not isinstance(existing_data, dict) or not existing_data:
            return False

        _, existing_image_data = next(iter(existing_data.items()))
        ctx.json_path = text_output_file
        if not isinstance(existing_image_data, dict):
            # 旧版 list 结构，保持原文件不被破坏
            return True

        changed = False
        final_output_dir = getattr(ctx, 'final_output_dir', None)
        if isinstance(final_output_dir, str) and final_output_dir:
            if existing_image_data.get('last_export_dir') != final_output_dir:
                existing_image_data['last_export_dir'] = final_output_dir
                changed = True

        output_path = getattr(ctx, 'output_path', None)
        if isinstance(output_path, str) and output_path:
            if existing_image_data.get('last_output_path') != output_path:
                existing_image_data['last_output_path'] = output_path
                changed = True

        if (
            self.save_mask
            and ctx.mask is not None
            and not existing_image_data.get('mask_raw')
        ):
            try:
                import base64

                ok, buffer = cv2.imencode('.png', ctx.mask)
                if ok:
                    existing_image_data['mask_raw'] = base64.b64encode(buffer).decode('utf-8')
                    existing_image_data['mask_is_refined'] = True
                    changed = True
            except Exception as e:
                logger.error(f"Failed to encode mask to base64: {e}")

        # load_text can regenerate a missing sidecar without going through
        # _save_text_to_file.  Attach that generated manifest to the existing
        # project metadata only when it still belongs to the saved mask and
        # the sidecar bytes currently on disk.
        try:
            import hmac

            from manga_translator.utils.inpaint_manifest import (
                INPAINT_MANIFEST_VERSION,
                file_sha256,
                mask_sha256_from_json_entry,
            )

            saved_mask_digest = mask_sha256_from_json_entry(existing_image_data)
            manifest_index = getattr(self, '_inpaint_manifest_index', None) or {}
            generated_manifest = (
                manifest_index.get((os.path.abspath(image_path), saved_mask_digest))
                if saved_mask_digest
                else None
            )
            if isinstance(generated_manifest, dict):
                sidecar_path = get_inpainted_path(image_path, create_dir=False)
                expected_sidecar_digest = generated_manifest.get('sidecar_sha256')
                if (
                    type(generated_manifest.get('version')) is int
                    and generated_manifest.get('version') == INPAINT_MANIFEST_VERSION
                    and generated_manifest.get('mask_sha256') == saved_mask_digest
                    and isinstance(expected_sidecar_digest, str)
                    and os.path.isfile(sidecar_path)
                    and hmac.compare_digest(
                        file_sha256(sidecar_path), expected_sidecar_digest
                    )
                ):
                    if existing_image_data.get('inpaint_manifest') != generated_manifest:
                        existing_image_data['inpaint_manifest'] = generated_manifest
                        changed = True
                else:
                    logger.warning(
                        f"Ignoring generated inpaint manifest for {sidecar_path}: saved mask or sidecar bytes no longer match"
                    )
        except Exception as e:
            logger.warning(
                f"Failed to attach generated inpaint manifest during metadata update for {text_output_file}: {e}"
            )

        if not changed:
            return True

        try:
            json_string = json.dumps(existing_data, ensure_ascii=False, indent=4)
            _atomic_write_text_file(text_output_file, json_string)
            logger.info(f"Updated JSON metadata (regions preserved): {text_output_file}")
            return True
        except Exception as e:
            logger.error(f"Failed to write updated JSON metadata to {text_output_file}: {e}")
            return False

    def _prepare_loaded_regions(self, loaded_regions: List[TextBlock], use_text_as_translation: bool = False) -> None:
        for region in loaded_regions:
            if not hasattr(region, 'font_size') or not region.font_size:
                try:
                    if region.lines.ndim == 3 and region.lines.shape[1] >= 4 and region.lines.shape[2] >= 2:
                        box_height = np.max(region.lines[:, :, 1]) - np.min(region.lines[:, :, 1])
                        region.font_size = min(int(box_height * 0.8), 128)
                    else:
                        logger.warning(f"Invalid lines shape {region.lines.shape}, using default font_size=24")
                        region.font_size = 24
                except Exception as e:
                    logger.warning(f"Error calculating font_size from lines: {e}, using default font_size=24")
                    region.font_size = 24

            if use_text_as_translation and not region.translation:
                region.translation = region.text
                logger.debug(f"Region translation is empty, using original text: {region.text[:50]}...")

    def _apply_pre_dictionary_to_regions(self, ctx: Context) -> None:
        pre_dict = load_dictionary(self.pre_dict)
        pre_replacements = []
        for region in ctx.text_regions:
            if region.text is None or self._is_preset_translated_region(region):
                continue
            original = region.text
            region.text = apply_dictionary(region.text, pre_dict)
            if original != region.text:
                pre_replacements.append(f"{original} => {region.text}")

        if pre_replacements:
            logger.info("Pre-translation replacements:")
            for replacement in pre_replacements:
                logger.info(replacement)
        else:
            logger.info("No pre-translation replacements made.")

    def _delete_original_txt_after_json_translation(self, image_path: str) -> None:
        original_txt_path = get_original_txt_path(image_path, create_dir=False)
        if not os.path.exists(original_txt_path):
            return

        try:
            os.remove(original_txt_path)
            logger.info(f"Deleted original text file after JSON translation: {original_txt_path}")
        except Exception as e:
            logger.warning(f"Failed to delete original text file {original_txt_path}: {e}")

    async def _export_text_from_local_json(
        self,
        images_with_configs: List[tuple],
        global_offset: int = 0,
        global_total: int = None,
        skipped_count: int = 0,
    ) -> List[Context]:
        """Export original or translated text without touching the project JSON."""
        from desktop_qt_ui.services import workflow_service

        generator = (
            workflow_service.generate_translated_text
            if self.generate_and_export
            else workflow_service.generate_original_text
        )
        export_label = "translated" if self.generate_and_export else "original"
        template_path = workflow_service.get_template_path_from_config()
        display_total = global_total if global_total is not None else len(images_with_configs)
        results: List[Context] = []

        logger.info(
            "Local JSON text export enabled: reading existing project JSON only; "
            "detection, OCR, translation, and JSON write-back are skipped."
        )
        for image_or_path, config in images_with_configs:
            await asyncio.sleep(0)
            self._check_cancelled()
            image_name = (
                os.fspath(image_or_path)
                if isinstance(image_or_path, (str, os.PathLike))
                else getattr(image_or_path, 'name', None)
            )
            ctx = Context()
            ctx.text_regions = []
            if image_name:
                ctx.image_name = image_name
            if config is not None:
                ctx.config = config

            try:
                if not image_name:
                    raise ValueError("Input image path is unavailable")
                json_path = find_json_path(image_name)
                if not json_path:
                    raise FileNotFoundError(
                        f"Local project JSON not found for {os.path.basename(image_name)}"
                    )
                export_result = generator(json_path, template_path)
                if export_result.startswith("Error"):
                    raise OSError(export_result)
                ctx.success = True
                ctx.output_path = export_result
                logger.info(
                    f"Local {export_label} text exported for "
                    f"{os.path.basename(image_name)}: {export_result}"
                )
            except Exception as exc:
                logger.error(
                    f"Failed to export local {export_label} text for "
                    f"{os.path.basename(image_name) if image_name else 'unknown input'}: {exc}"
                )
                self._mark_context_failure(ctx, exc, stage='export')

            results.append(ctx)
            self._notify_file_completed(ctx)
            completed = min(global_offset + len(results), display_total)
            failed_count = sum(
                1 for result in results if getattr(result, 'translation_error', None)
            )
            await self._report_progress(
                f"batch:{completed}:{completed}:{display_total}:{failed_count}:{skipped_count}"
            )

        return results

    async def _handle_template_export(
        self,
        ctx: Context,
        config: Config,
        ensure_json_with_empty_regions: bool,
        *,
        imported_yolo_mode_label: str,
        mask_error_mode_label: str,
        empty_regions_mode_label: str,
        generator_name: str,
        export_log_label: str,
        export_error_label: str,
    ) -> None:
        """Shared template export workflow for original/translated text modes."""
        image_name = getattr(ctx, 'image_name', None)
        if not image_name:
            return

        has_regions = hasattr(ctx, 'text_regions') and ctx.text_regions is not None
        has_non_empty_regions = has_regions and bool(ctx.text_regions)

        # 导入 YOLO 框的导出模式不保存蒙版
        if getattr(ctx, 'used_imported_yolo_labels', False):
            logger.info(f"Import YOLO labels enabled in {imported_yolo_mode_label}: skipping mask refinement and mask save")
            ctx.mask = None
            ctx.mask_raw = None
        # 导出模式：强制执行蒙版优化（跳过修复）
        elif has_non_empty_regions and ctx.mask is None and ctx.mask_raw is not None:
            await self._report_progress('mask-generation')
            try:
                ctx.mask = await self._run_mask_refinement(config, ctx)
            except Exception:
                logger.error(f"Error during mask-generation in {mask_error_mode_label}:\n{traceback.format_exc()}")
                ctx.mask = ctx.mask_raw  # 回退到原始蒙版
        elif not has_non_empty_regions and ctx.mask_raw is not None:
            logger.info(
                f"{empty_regions_mode_label}: no text regions for {os.path.basename(image_name)}, "
                "skipping mask refinement and exporting empty JSON/TXT only"
            )

        should_export = has_regions and (has_non_empty_regions or ensure_json_with_empty_regions)
        if not should_export:
            return

        self._save_text_to_file(image_name, ctx, config)

        try:
            json_path = find_json_path(image_name)
            if json_path and os.path.exists(json_path):
                from desktop_qt_ui.services import workflow_service
                template_path = workflow_service.get_template_path_from_config()
                if template_path and os.path.exists(template_path):
                    export_result = getattr(workflow_service, generator_name)(json_path, template_path)
                    ctx.output_path = export_result
                    logger.info(f"{export_log_label} for {os.path.basename(image_name)}: {export_result}")
                else:
                    logger.warning(f"Template file not found for {os.path.basename(image_name)}: {template_path}")
            else:
                logger.warning(f"JSON file not found for {os.path.basename(image_name)}")
        except Exception as e:
            logger.error(f"{export_error_label} for {os.path.basename(image_name)}: {e}")

    async def _handle_generate_and_export(
        self,
        ctx: Context,
        config: Config,
        ensure_json_with_empty_regions: bool = False
    ) -> None:
        """
        Shared generate_and_export workflow:
        1) refine mask if available
        2) save JSON
        3) export translated TXT via template
        """
        await self._handle_template_export(
            ctx,
            config,
            ensure_json_with_empty_regions,
            imported_yolo_mode_label="generate_and_export mode",
            mask_error_mode_label="generate_and_export mode",
            empty_regions_mode_label="Generate-and-export mode",
            generator_name="generate_translated_text",
            export_log_label="Translated text export",
            export_error_label="Failed to export clean text",
        )

    async def _handle_template_and_save_text(
        self,
        ctx: Context,
        config: Config,
        ensure_json_with_empty_regions: bool = True
    ) -> None:
        """
        Shared template+save_text workflow:
        1) refine mask if available
        2) save JSON
        3) export original TXT via template
        """
        await self._handle_template_export(
            ctx,
            config,
            ensure_json_with_empty_regions,
            imported_yolo_mode_label="template mode",
            mask_error_mode_label="template mode",
            empty_regions_mode_label="Template mode",
            generator_name="generate_original_text",
            export_log_label="Original text export",
            export_error_label="Failed to export original text",
        )

    def _save_inpainted_image(
        self,
        image_path: str,
        inpainted_img: np.ndarray,
        mask: Optional[np.ndarray] = None,
    ) -> Optional[str]:
        if inpainted_img is None:
            return None
        inpainted_path = get_inpainted_path(image_path, create_dir=True)
        saved_path = self._save_image_to_path(
            inpainted_path,
            inpainted_img,
            "Inpainted image",
            source_image_path=image_path,
        )
        if saved_path and mask is not None:
            # Bind these exact sidecar bytes to the mask that produced them.
            # The manifest is attached when the matching project JSON is saved.
            try:
                from manga_translator.utils.inpaint_manifest import build_inpaint_manifest

                manifest = build_inpaint_manifest(mask, saved_path)
                index = getattr(self, '_inpaint_manifest_index', None)
                if index is None:
                    index = {}
                    self._inpaint_manifest_index = index
                index[(os.path.abspath(image_path), manifest['mask_sha256'])] = manifest
            except Exception as manifest_error:
                logger.warning(f"Failed to record inpaint manifest for {saved_path}: {manifest_error}")
        return saved_path

    def _save_work_image(self, image_path: str, image_data, label: str = "Work image") -> Optional[str]:
        """保存编辑器专用的上色/超分底图到 editor_base 目录。"""
        work_image_path = get_work_image_path(image_path, create_dir=True)
        return self._save_image_to_path(work_image_path, image_data, label, source_image_path=image_path)

    def _save_editor_base_if_needed(self, ctx, config, image_data=None) -> Optional[str]:
        """在执行了上色或超分时，保存编辑器使用的底图。"""
        input_image = getattr(ctx, 'input', None)
        image_path = getattr(input_image, 'name', None)
        if not image_path:
            return None

        has_colorized = config.colorizer.colorizer != Colorizer.none
        has_upscaled = bool(config.upscale.upscale_ratio)
        if not has_colorized and not has_upscaled:
            return None

        if image_data is None:
            image_data = getattr(ctx, 'upscaled', None) or getattr(ctx, 'img_colorized', None)
        if image_data is None:
            return None

        return self._save_work_image(image_path, image_data, "Processed base image")

    def _save_image_to_path(
        self,
        target_path: str,
        image_data,
        label: str,
        source_image_path: Optional[str] = None,
    ) -> Optional[str]:
        """将图像保存到指定路径。"""
        try:
            if image_data is None:
                return None

            source_image = None
            if isinstance(image_data, Image.Image):
                image_to_save = image_data.copy()
            elif isinstance(image_data, np.ndarray):
                image_to_save = Image.fromarray(image_data)
            else:
                raise TypeError(f"Unsupported work image type: {type(image_data)}")

            try:
                if source_image_path and os.path.exists(source_image_path):
                    try:
                        source_image = open_pil_image(source_image_path, eager=True)
                    except Exception as exc:
                        logger.warning(
                            f"Failed to read source image metadata for {label.lower()}, saving without ICC: "
                            f"{source_image_path}, error={exc}"
                        )

                save_pil_image(
                    image_to_save,
                    target_path,
                    source_image=source_image,
                    quality=self.save_quality,
                )
                if self.verbose:
                    logger.debug(f"{label} saved to: {target_path}")
                return target_path
            finally:
                if source_image is not None:
                    source_image.close()
                image_to_save.close()
        except Exception as e:
            logger.error(f"Failed to save {label.lower()}: {e}")
            return None

    def _preprocess_load_text_mode(self, images_with_configs: List[tuple]):
        """
        load_text模式预处理：自动从TXT文件导入翻译到JSON
        这个方法在翻译开始前统一执行，确保CLI和UI都能使用
        """
        try:
            from manga_translator.utils.path_manager import (
                find_json_path,
                find_txt_files,
            )
            
            # 收集需要处理的图片路径（跳过已注册内存直通载荷的编辑器导出，
            # 避免后台导出重写磁盘 JSON 并与编辑器保存发生文件锁/覆盖竞争）
            preloaded_payloads = getattr(self, '_preloaded_load_text_payloads', None) or {}
            image_paths = []
            for image, config in images_with_configs:
                image_path = None
                if hasattr(image, 'name') and image.name:
                    image_path = image.name
                elif isinstance(image, (str, os.PathLike)):
                    image_path = os.fspath(image)

                if not image_path:
                    continue
                if image_path in preloaded_payloads:
                    logger.debug(
                        f"Skipping TXT to JSON import for preloaded editor export: {os.path.basename(image_path)}"
                    )
                    continue
                image_paths.append(image_path)
            
            if not image_paths:
                return

            # 获取默认模板路径
            template_path = self._get_default_template_path()
            if not template_path or not os.path.exists(template_path):
                logger.warning("Template file not found, skipping TXT to JSON import")
                return
            
            # 批量处理TXT导入
            success_count = 0
            skip_count = 0
            
            for image_path in image_paths:
                try:
                    # 查找JSON和TXT文件
                    json_path = find_json_path(image_path)
                    original_txt_path, translated_txt_path = find_txt_files(image_path)
                    
                    # 如果没有JSON文件，跳过（稍后会报错）
                    if not json_path:
                        skip_count += 1
                        continue
                    
                    # 优先使用原文TXT，其次使用翻译TXT
                    txt_path = original_txt_path if original_txt_path else translated_txt_path
                    
                    if not txt_path:
                        skip_count += 1
                        continue
                    
                    # 执行TXT到JSON的导入
                    from desktop_qt_ui.services.workflow_service import (
                        safe_update_large_json_from_text,
                    )
                    result = safe_update_large_json_from_text(txt_path, json_path, template_path)
                    
                    if not result.startswith("错误"):
                        success_count += 1
                        logger.debug(f"Imported TXT to JSON: {os.path.basename(image_path)}")
                    
                except Exception as e:
                    logger.debug(f"Failed to import TXT for {os.path.basename(image_path)}: {e}")
                    continue
            
            if success_count > 0:
                logger.info(f"TXT to JSON import completed: {success_count} successful, {skip_count} skipped")
            elif skip_count > 0:
                logger.debug(f"No TXT files found for import ({skip_count} images)")
                
        except ImportError as e:
            logger.warning(f"Cannot import workflow_service, skipping TXT to JSON import: {e}")
        except Exception as e:
            logger.warning(f"Error during TXT to JSON import: {e}")

    
    def _get_default_template_path(self) -> Optional[str]:
        """获取默认模板文件路径"""
        try:
            from manga_translator.runtime_paths import get_config_path

            possible_paths = [get_config_path('translation_template.json')]
            
            for path in possible_paths:
                abs_path = os.path.abspath(path)
                if os.path.exists(abs_path):
                    return abs_path
            
            # 如果都不存在，尝试创建默认模板
            default_path = os.path.abspath(possible_paths[0])
            os.makedirs(os.path.dirname(default_path), exist_ok=True)
            
            default_content = '''翻译模板文件

原文: <original>
译文: <translated>

'''
            with open(default_path, 'w', encoding='utf-8') as f:
                f.write(default_content)
            
            logger.info(f"Created default template at: {default_path}")
            return default_path
            
        except Exception as e:
            logger.warning(f"Failed to get/create default template: {e}")
            return None
    
    def set_preloaded_load_text_payload(self, image_name: str, payload: Optional[dict]) -> None:
        """注册内存直通的 load_text 载荷（编辑器导出通道）。

        注册了载荷即视为编辑器导出（ctx.editor_export=True）：内容与布局是
        编辑器授权的最终稿，后端跳过文本替换和工程 JSON 回写。

        ``editor_export_base_kind`` 明确区分 source、paired 和
        backend_inpaint。只有 paired 携带 ``inpainted_rgb`` 并纯渲染；
        backend_inpaint 必须执行修复且绝不读取磁盘 sidecar 或采用 AI renderer
        的原图回退。mask_raw 与修复图均可直接携带 ndarray。
        载荷会被解析过程原地消费，每次 translate 前需重新注册。
        """
        if not image_name:
            return
        if payload is None:
            self._preloaded_load_text_payloads.pop(image_name, None)
        else:
            self._preloaded_load_text_payloads[image_name] = payload

    def _extract_render_overlays(self, image_data: dict):
        """从 JSON/内存载荷提取画笔层与印章层（RGBA），按合成顺序返回列表。

        兼容两种形态：内存直通的 ndarray、JSON 里的 base64 PNG 字符串。
        """
        import base64

        overlays = []
        for key in ('paint_overlay', 'stamp_overlay', 'paste_overlay'):
            value = image_data.get(key)
            arr = None
            if isinstance(value, np.ndarray):
                arr = value
            elif isinstance(value, str) and value:
                try:
                    buf = np.frombuffer(base64.b64decode(value), dtype=np.uint8)
                    bgra = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
                    if bgra is not None and bgra.ndim == 3 and bgra.shape[2] == 4:
                        arr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGBA)
                except Exception as e:
                    logger.warning(f"Failed to decode {key} from JSON: {e}")
            if arr is not None and arr.ndim == 3 and arr.shape[2] == 4 and np.any(arr[..., 3]):
                overlays.append(arr.astype(np.uint8, copy=False))
        return overlays or None

    def _compose_render_overlays_on_inpainted(self, ctx):
        """把画笔/印章/贴片层按顺序 alpha 合成到底图上（渲染前调用）。

        底图优先取 ctx.img_inpainted；无修复图时（如“只有贴片、没有文本框/蒙版”
        的页面）回退到 ctx.upscaled。磁盘加载的可编辑贴片列表（paste_overlays）
        在此物化后追加到叠加层末尾（位于画笔/印章之上，与编辑器一致）。
        """
        pending = getattr(self, '_pending_paste_overlays', None)
        overlays = getattr(self, '_loaded_render_overlays', None) or []
        if not overlays and not pending:
            return

        base = getattr(ctx, 'img_inpainted', None)
        base_holder = 'inpainted'
        if base is None:
            base = getattr(ctx, 'upscaled', None)
            base_holder = 'upscaled'
        if base is None:
            return
        was_pil = hasattr(base, 'resize') and hasattr(base, 'mode')
        try:
            base_arr = np.asarray(base)
        except Exception:
            return
        if base_arr.ndim != 3 or base_arr.shape[2] < 3:
            return
        h, w = base_arr.shape[:2]

        if pending:
            try:
                # 物化磁盘持久化的可编辑贴片列表；解析/合成失败则跳过，不影响其它层
                from desktop_qt_ui.editor.paste_overlay_state import (
                    compose_paste_overlays,
                    parse_page_paste_overlays,
                )

                parsed = parse_page_paste_overlays({'paste_overlays': pending})
                composed = compose_paste_overlays(parsed, (w, h))
                if composed is not None:
                    overlays = list(overlays) + [composed]
                self._pending_paste_overlays = None
            except Exception as materialize_error:
                logger.warning(
                    f"Failed to materialize paste_overlays on disk load: {materialize_error}"
                )
                self._pending_paste_overlays = None

        if not overlays:
            return
        has_alpha = base_arr.shape[2] >= 4
        result = base_arr.copy()
        if has_alpha:
            # RGBA source-over：保留源图透明，并让贴片覆盖到透明区域
            composed_rgb = base_arr[..., :3].astype(np.float32)
            composed_alpha = base_arr[..., 3:4].astype(np.float32)
            for overlay in overlays:
                if overlay.shape[:2] != (h, w):
                    overlay = cv2.resize(overlay, (w, h), interpolation=cv2.INTER_NEAREST)
                overlay_alpha = overlay[..., 3:4].astype(np.float32) / 255.0
                base_coverage = composed_alpha / 255.0
                out_alpha = overlay_alpha + base_coverage * (1.0 - overlay_alpha)
                safe = np.maximum(out_alpha, 1e-6)
                composed_rgb = (
                    overlay[..., :3].astype(np.float32) * overlay_alpha
                    + composed_rgb * base_coverage * (1.0 - overlay_alpha)
                ) / safe
                composed_alpha = out_alpha * 255.0
            result[..., :3] = np.clip(composed_rgb, 0, 255).astype(np.uint8)
            result[..., 3:4] = np.clip(composed_alpha, 0, 255).astype(np.uint8)
        else:
            composed = base_arr[..., :3].astype(np.float32)
            for overlay in overlays:
                if overlay.shape[:2] != (h, w):
                    overlay = cv2.resize(overlay, (w, h), interpolation=cv2.INTER_NEAREST)
                alpha = overlay[..., 3:4].astype(np.float32) / 255.0
                composed = composed * (1.0 - alpha) + overlay[..., :3].astype(np.float32) * alpha
            result[..., :3] = np.clip(composed, 0, 255).astype(np.uint8)
        if base_holder == 'inpainted':
            ctx.img_inpainted = result
        elif was_pil:
            # 底图是 PIL（无文本框回退使用 ctx.upscaled）时按原模式写回 PIL，
            # 避免下游 resize/if ctx.result 等 PIL 语义被 numpy 破坏；
            # RGBA 源图保留透明度输出
            from PIL import Image as _PillowImage

            if has_alpha:
                ctx.upscaled = _PillowImage.fromarray(result)
            else:
                ctx.upscaled = _PillowImage.fromarray(result[..., :3])
        else:
            ctx.upscaled = result
        logger.info(
            f"Composited {len(overlays)} paint/stamp/paste overlay layer(s) onto render base"
        )

    def _load_text_and_regions_from_file(self, image_path: str, config: Config):
        """加载翻译数据，支持新的目录结构和向后兼容"""
        self._loaded_render_overlays = None
        self._pending_paste_overlays = None
        if not image_path:
            return None, None, False, True, False, 0

        preloaded = self._preloaded_load_text_payloads.get(image_path)
        if preloaded is not None:
            # 内存直通：编辑器导出直接注入数据，跳过 JSON 文件查找与解析
            text_file_path = f"<preloaded:{os.path.basename(image_path)}>"
            image_data = preloaded
        else:
            # 使用path_manager查找JSON文件（新位置优先）
            text_file_path = find_json_path(image_path)

            if not text_file_path:
                # 检查旧的TXT格式
                base_path, _ = os.path.splitext(image_path)
                text_file_path_txt = base_path + '_translations.txt'
                if os.path.exists(text_file_path_txt):
                    # If the old format is found, load from it
                    regions = self._load_text_and_regions_from_txt_file(image_path)
                    # Since old format doesn't have mask, we return None for mask and refined status
                    return regions, None, False, True, False, 0
                else:
                    logger.info(f"Translation file not found for: {image_path}")
                    return None, None, False, True, False, 0

            try:
                # Force UTF-8 encoding to handle potential file encoding issues
                with open(text_file_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except Exception as e:
                logger.error(f"Failed to read or parse translation file {text_file_path}: {e}")
                return None, None, False, True, False, 0

            # Don't check the image key. Assume the user knows what they are doing
            # and that the first entry in the JSON is the one they want to load.
            if not data or len(data.values()) == 0:
                logger.warning(f"JSON file {text_file_path} is empty or invalid.")
                return None, None, False, True, False, 0

            # Get the first value from the dictionary, regardless of the key.
            image_data = next(iter(data.values()))
        mask_is_refined = False
        skip_font_scaling = True
        skip_text_replacements = False

        # Handle both old and new JSON formats
        if isinstance(image_data, list):
            # Old format: value is a list of regions
            regions_data = image_data
            mask_raw_data = None
        elif isinstance(image_data, dict):
            # New format: value is a dict with 'regions' and 'mask_raw'
            regions_data = image_data.get('regions', [])
            mask_raw_data = image_data.get('mask_raw', None)
            mask_is_refined = image_data.get('mask_is_refined', False)
            skip_font_scaling = _parse_skip_font_scaling_flag(
                image_data.get('skip_font_scaling', True),
                default=True,
            )
            skip_text_replacements = _parse_skip_font_scaling_flag(
                image_data.get('skip_text_replacements', False),
                default=False,
            )
            # 磁盘加载：可编辑贴片列表在合成阶段物化（内存预载只会带已合成的单数 paste_overlay）
            paste_overlays_value = image_data.get('paste_overlays')
            if (
                image_data.get('paste_overlay') is None
                and isinstance(paste_overlays_value, list)
            ):
                self._pending_paste_overlays = paste_overlays_value
            self._loaded_render_overlays = self._extract_render_overlays(image_data)
        else:
            logger.warning(f"Invalid data format in JSON file {text_file_path}.")
            return None, None, False, True, False, 0

        if preloaded is not None:
            # 编辑器导出：文本替换在编辑阶段已生效，恒跳过
            skip_text_replacements = True

        regions = []
        parse_failure_count = 0
        apply_saved_frame = bool(self.load_text and preloaded is None and skip_font_scaling)
        for raw_region_data in regions_data:
            try:
                if not isinstance(raw_region_data, dict):
                    raise TypeError(f"Expected dict region, got {type(raw_region_data).__name__}")
                region_data = dict(raw_region_data)
                # Convert literal '\\n' to newline characters for the rendering engine
                if 'text' in region_data and isinstance(region_data['text'], str):
                    region_data['text'] = region_data['text'].replace('\\n', '\n')
                if 'translation' in region_data and isinstance(region_data['translation'], str):
                    region_data['translation'] = region_data['translation'].replace('\\n', '\n')

                # If target_lang is missing or empty, set it from the config.
                if not region_data.get('target_lang'):
                    if config and config.translator and config.translator.target_lang:
                        region_data['target_lang'] = config.translator.target_lang
                        logger.debug(f"Region target_lang missing in JSON, falling back to config's target_lang: {config.translator.target_lang}")

                # Convert hex font_color from editor to an 'fg_color' tuple for TextBlock
                if 'font_color' in region_data and isinstance(region_data['font_color'], str):
                    hex_color = region_data.pop('font_color') # Use pop to remove the old key
                    if hex_color.startswith('#') and len(hex_color) == 7:
                        try:
                            r = int(hex_color[1:3], 16)
                            g = int(hex_color[3:5], 16)
                            b = int(hex_color[5:7], 16)
                            region_data['fg_color'] = (r, g, b)
                        except (ValueError, TypeError) as e:
                            logger.warning(f"Could not parse font_color '{hex_color}': {e}")
                
                # Map 'fg_colors' (list) to 'fg_color' (tuple) if present
                if 'fg_colors' in region_data:
                    fg_val = region_data.pop('fg_colors')
                    if isinstance(fg_val, list):
                        region_data['fg_color'] = tuple(fg_val)
                
                # Map 'bg_colors' or 'text_stroke_color' to 'bg_color'
                if 'bg_colors' in region_data:
                    bg_val = region_data.pop('bg_colors')
                    if isinstance(bg_val, list):
                        region_data['bg_color'] = tuple(bg_val)
                elif 'text_stroke_color' in region_data: # Handle UI specific name
                    bg_val = region_data.pop('text_stroke_color')
                    if isinstance(bg_val, list): # List RGB
                         region_data['bg_color'] = tuple(bg_val)
                    elif isinstance(bg_val, str) and bg_val.startswith('#'): # Hex string
                        try:
                            r = int(bg_val[1:3], 16)
                            g = int(bg_val[3:5], 16)
                            b = int(bg_val[5:7], 16)
                            region_data['bg_color'] = (r, g, b)
                        except (ValueError, TypeError):
                             pass
                

                # 描边宽度 - stroke_width 优先级高于 default_stroke_width
                # 用户在编辑器中设置的 stroke_width 应该覆盖原始的 default_stroke_width
                if 'stroke_width' in region_data:
                    region_data['default_stroke_width'] = region_data.pop('stroke_width')
                
                # 确保 line_spacing 和 default_stroke_width 被正确传递
                # 这些参数已经在 region_data 中，会被 TextBlock 构造函数接收

                # Recreate the TextBlock object by unpacking the dictionary
                # This restores all saved attributes
                if 'lines' in region_data and isinstance(region_data['lines'], list):
                    # Fix: Use np.float64 to match TextBlock expectation, not np.int32
                    lines_arr = np.array(region_data['lines'], dtype=np.float64)
                    # 验证并修正形状，确保是 (N, 4, 2)
                    if lines_arr.ndim == 2 and lines_arr.shape == (4, 2):
                        lines_arr = lines_arr.reshape(1, 4, 2)
                    elif lines_arr.ndim != 3 or lines_arr.shape[1] != 4 or lines_arr.shape[2] != 2:
                        logger.warning(f"[Load JSON] Invalid lines shape: {lines_arr.shape}; skipping this region")
                        parse_failure_count += 1
                        continue
                    region_data['lines'] = lines_arr

                # 磁盘 load_text 复用已定稿布局时，将保存的白框偏移/透视四边形折算为世界渲染中心，
                # 与编辑器导出保持一致（内存直通载荷在编辑器侧已完成换算）。
                if apply_saved_frame:
                    apply_saved_render_frame_to_region_dict(region_data)

                # 导入翻译模式：颜色已由用户确认，不需要自动调整描边颜色
                region_data['adjust_bg_color'] = False
                region_data['_lines_already_unrotated'] = True
                try:
                    region = TextBlock(**region_data)
                except Exception as construct_err:
                    # 保险丝：解析失败不应吞掉整个区域（否则回写 JSON 时该区域连同
                    # 原文、坐标一起永久丢失）。先剥掉 translation_rich 降级重试一次
                    # ——丢样式可以，丢区域不行；仍失败才计数跳过。
                    if isinstance(region_data, dict) and 'translation_rich' in region_data:
                        degraded_data = {k: v for k, v in region_data.items() if k != 'translation_rich'}
                        region = TextBlock(**degraded_data)
                        logger.warning(
                            f"Region in {text_file_path} failed to load with translation_rich, "
                            f"discarded rich styling and kept the region: {construct_err}"
                        )
                    else:
                        raise
                regions.append(region)
            except Exception as e:
                parse_failure_count += 1
                logger.error(f"Failed to parse a region in {text_file_path}: {e}")
                continue
        
        mask_raw = None
        if isinstance(mask_raw_data, np.ndarray):
            # 内存直通载荷直接携带 ndarray 蒙版，跳过 base64/PNG 编解码
            mask_raw = mask_raw_data.astype(np.uint8, copy=False)
        elif isinstance(mask_raw_data, str):
            try:
                import base64

                import cv2
                img_bytes = base64.b64decode(mask_raw_data)
                img_array = np.frombuffer(img_bytes, dtype=np.uint8)
                mask_raw = cv2.imdecode(img_array, cv2.IMREAD_UNCHANGED)
            except Exception as e:
                logger.error(f"Failed to decode base64 mask: {e}")
        elif isinstance(mask_raw_data, list):
            mask_raw = np.array(mask_raw_data, dtype=np.uint8)
        
        logger.info(f"Loaded {len(regions)} regions from {text_file_path}")
        if parse_failure_count:
            logger.error(
                f"{parse_failure_count} region(s) in {text_file_path} could not be parsed and were skipped; "
                "JSON write-back will be disabled for this image to protect the project file"
            )
        if mask_raw is not None:
            logger.info(f"Loaded mask_raw from {text_file_path}")

        return regions, mask_raw, mask_is_refined, skip_font_scaling, skip_text_replacements, parse_failure_count

    def _load_text_and_regions_from_txt_file(self, image_path: str) -> Optional[List[TextBlock]]:
        """
        旧的TXT格式加载方法（已废弃）
        现在只支持JSON格式，此方法保留用于向后兼容但不再实现
        """
        logger.warning("TXT format is deprecated and no longer supported. Please use JSON format instead.")
        return None

    # If `revert_upscaling` is True, revert to input size
    # Else leave `ctx` as-is
    async def _revert_upscale(self, config: Config, ctx: Context):
        if config.upscale.revert_upscaling:
            await self._report_progress('downscaling')
            ctx.result = ctx.result.resize(ctx.input.size)

        # 在verbose模式下保存final.png到调试文件夹
        if ctx.result and self.verbose:
            try:
                final_img = np.array(ctx.result)
                if len(final_img.shape) == 3:  # 彩色图片，转换BGR顺序
                    final_img = cv2.cvtColor(final_img, cv2.COLOR_RGB2BGR)
                final_path = self._result_path('final.png')
                imwrite_unicode(final_path, final_img, logger)
            except Exception as e:
                logger.error(f"Error saving final.png debug image: {e}")
                logger.debug(f"Exception details: {traceback.format_exc()}")

        return ctx

    def _get_ai_colorizer_history_pages(self, config: Config) -> int:
        colorizer_config = getattr(config, 'colorizer', None)
        try:
            return max(int(getattr(colorizer_config, 'ai_colorizer_history_pages', 0) or 0), 0)
        except (TypeError, ValueError):
            return 0

    def _should_use_ai_colorizer_history(self, config: Config) -> bool:
        colorizer_config = getattr(config, 'colorizer', None)
        colorizer_type = getattr(colorizer_config, 'colorizer', None)
        return (
            self._get_ai_colorizer_history_pages(config) > 0
            and colorizer_type in {
                Colorizer.openai_colorizer,
                Colorizer.gemini_colorizer,
            }
        )

    def _get_colorizer_history_images(self, config: Config) -> list[Image.Image]:
        if not self._should_use_ai_colorizer_history(config):
            return []

        history_pages = self._get_ai_colorizer_history_pages(config)
        if history_pages <= 0 or not self._colorizer_history_images:
            return []
        return list(self._colorizer_history_images[-history_pages:])

    def _append_colorizer_history_image(self, config: Config, image) -> None:
        if not self._should_use_ai_colorizer_history(config) or image is None:
            return

        if not isinstance(image, Image.Image):
            image = Image.fromarray(np.asarray(image).astype(np.uint8))

        history_image = normalize_ai_image(image).copy()
        self._colorizer_history_images.append(history_image)

        history_pages = self._get_ai_colorizer_history_pages(config)
        if history_pages <= 0 or len(self._colorizer_history_images) <= history_pages:
            return

        stale_images = self._colorizer_history_images[:-history_pages]
        self._colorizer_history_images = self._colorizer_history_images[-history_pages:]
        for stale_image in stale_images:
            if hasattr(stale_image, 'close'):
                try:
                    stale_image.close()
                except Exception:
                    pass

    def _clear_colorizer_history(self) -> None:
        for history_image in self._colorizer_history_images:
            if hasattr(history_image, 'close'):
                try:
                    history_image.close()
                except Exception:
                    pass
        self._colorizer_history_images = []

    async def _run_colorizer(self, config: Config, ctx: Context):
        current_time = time.time()
        self._model_usage_timestamps[("colorizer", config.colorizer.colorizer)] = current_time

        result = await dispatch_colorization(
            config.colorizer.colorizer,
            colorization_size=config.colorizer.colorization_size,
            denoise_sigma=config.colorizer.denoise_sigma,
            device=self.device,
            image=ctx.input,
            config=config,
            colorizer_history_images=self._get_colorizer_history_images(config),
        )
        self._append_colorizer_history_image(config, result)
        return result

    async def _run_upscaling(self, config: Config, ctx: Context):
        current_time = time.time()
        self._model_usage_timestamps[("upscaling", config.upscale.upscaler)] = current_time
        
        # Prepare kwargs for Real-CUGAN (NCNN version) and MangaJaNai
        upscaler_kwargs = {}
        if config.upscale.upscaler == 'realcugan':
            realcugan_model = getattr(config.upscale, 'realcugan_model', None)
            if realcugan_model:
                upscaler_kwargs['model_name'] = realcugan_model
            # tile_size: None=use upscaler default, 0=no tiling, >0=manual tile size
            tile_size = getattr(config.upscale, 'tile_size', None)
            if tile_size is not None:
                upscaler_kwargs['tile_size'] = tile_size
        elif config.upscale.upscaler == 'mangajanai':
            # mangajanai 的 upscale_ratio 可以是字符串 (x2, x4, DAT2 x4) 或数字
            ratio = config.upscale.upscale_ratio
            if isinstance(ratio, str):
                upscaler_kwargs['model_name'] = ratio
                # 从字符串解析实际倍率
                if 'x2' in ratio.lower():
                    actual_ratio = 2
                else:
                    actual_ratio = 4
            elif ratio == 2:
                upscaler_kwargs['model_name'] = 'x2'
                actual_ratio = 2
            else:
                upscaler_kwargs['model_name'] = 'x4'
                actual_ratio = 4

            tile_size = getattr(config.upscale, 'tile_size', None)
            if tile_size is not None:
                upscaler_kwargs['tile_size'] = tile_size
        
        # 获取实际的数字倍率
        if config.upscale.upscaler == 'mangajanai':
            upscale_ratio_num = actual_ratio
        else:
            upscale_ratio_num = config.upscale.upscale_ratio
        
        result = (await dispatch_upscaling(
            config.upscale.upscaler, 
            [ctx.img_colorized], 
            upscale_ratio_num, 
            self.device,
            **upscaler_kwargs
        ))[0]
        
        if self.models_ttl > 0:
            logger.info(f"Upscaling model {config.upscale.upscaler} will be unloaded after {self.models_ttl}s of inactivity")
        else:
            logger.debug(f"Keeping upscaling model {config.upscale.upscaler} loaded because models_ttl=0")
        
        return result

    async def _run_detection(self, config: Config, ctx: Context):
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()
        
        current_time = time.time()
        self._model_usage_timestamps[("detection", config.detector.detector)] = current_time
        import_yolo_labels = bool(getattr(config.detector, 'import_yolo_labels', False))
        ctx.used_imported_yolo_labels = False
        imported_textlines = []
        imported_mask_raw = None
        if import_yolo_labels:
            image_name = getattr(ctx, 'image_name', None)
            input_name = getattr(getattr(ctx, 'input', None), 'name', None)
            image_name_has_dir = bool(image_name and (os.path.isabs(image_name) or os.path.dirname(image_name)))
            input_name_has_dir = bool(input_name and (os.path.isabs(input_name) or os.path.dirname(input_name)))
            if input_name_has_dir and not image_name_has_dir:
                label_lookup_path = input_name
            else:
                label_lookup_path = image_name or input_name
            imported_textlines = load_imported_yolo_textlines(
                getattr(ctx, 'img_rgb', None),
                label_lookup_path,
                logger=logger,
            )
            if imported_textlines:
                imported_mask_raw = build_mask_from_textlines(ctx.img_rgb.shape, imported_textlines)

        should_use_imported_labels_only = (
            import_yolo_labels and
            bool(imported_textlines) and
            self.template and
            self.save_text
        )

        # 若当前检测器原生提供高质量气泡掩码/分镜框（如 koharu_layout_highres），
        # 跳过检测前的 MangaLens 预热，直接在单次检测推理中同步复用气泡掩码与分镜框。
        ctx.detected_panels = None
        detector_provides_bubble_mask = (
            not should_use_imported_labels_only
            and detector_supports_native_bubble_mask(config.detector.detector)
        )
        want_native_bubble_mask = (
            detector_provides_bubble_mask
            and ctx.bubble_mask is None
            and (self.detect_only or self._should_prime_bubble_cache(config))
        )
        want_native_panels = (
            not should_use_imported_labels_only
            and detector_supports_native_panels(config.detector.detector)
            and (
                self.detect_only
                or not bool(getattr(config, 'force_simple_sort', False))
                or (
                    bool(getattr(config.inpainter, 'per_block_inpainting', False))
                    and config.inpainter.inpainter != Inpainter.blur
                )
            )
        )
        if not detector_provides_bubble_mask and (
            not self.detect_only or self._should_prime_bubble_cache_for_detect_only(config)
        ):
            self._prime_bubble_detection_cache(config, ctx)

        if should_use_imported_labels_only:
            logger.info(
                "Import YOLO labels enabled in template mode: skip detector boxes and use imported labels directly"
            )
            ctx.used_imported_yolo_labels = True
            result = (imported_textlines, imported_mask_raw, None)
        else:
            use_yolo_obb = config.detector.use_yolo_obb
            if self.load_text:
                use_yolo_obb = False
            elif use_yolo_obb and detector_skips_yolo_obb(config.detector.detector):
                logger.info(
                    f"Detector '{config.detector.detector.value}' provides native layout/SFX detection; "
                    "skipping YOLO OBB auxiliary detection."
                )
                use_yolo_obb = False
            result = await dispatch_detection(
                config.detector.detector,
                ctx.img_rgb,
                config.detector.detection_size,
                config.detector.text_threshold,
                config.detector.box_threshold,
                config.detector.unclip_ratio,
                self.device,
                self.verbose,
                use_yolo_obb,
                config.detector.yolo_obb_conf,
                config.detector.yolo_obb_overlap_threshold,
                config.detector.min_box_area_ratio,
                self._result_path,
                config.detector.det_rearrange_min_effective_short_side,
                use_sfx_filter=bool(getattr(config.detector, 'use_sfx_filter', False)),
                sfx_filter_include_bubble_text=bool(getattr(config.detector, 'sfx_filter_include_bubble_text', False)),
                bubble_mask=ctx.bubble_mask,
                want_bubble_mask=want_native_bubble_mask,
                want_panels=want_native_panels,
            )

            if want_native_bubble_mask and ctx.bubble_mask is None:
                native_bubble_mask = take_detector_bubble_mask(config.detector.detector)
                native_bubble_seams = take_detector_bubble_seams(config.detector.detector)
                if (
                    native_bubble_mask is not None
                    and getattr(ctx, 'img_rgb', None) is not None
                    and native_bubble_mask.shape[:2] == ctx.img_rgb.shape[:2]
                ):
                    ctx.bubble_mask = native_bubble_mask
                    ctx.bubble_mask_failed = False
                    ctx.bubble_seams = native_bubble_seams
                    logger.info(
                        f"Bubble mask reused from detector '{config.detector.detector.value}' "
                        f"(skipped MangaLens, nonzero={int(np.count_nonzero(native_bubble_mask))})"
                    )
                else:
                    ctx.bubble_seams = None
                    self._prime_bubble_detection_cache(config, ctx)

            if want_native_panels:
                native_panels = take_detector_panels(config.detector.detector)
                if native_panels is not None:
                    ctx.detected_panels = native_panels
                    logger.info(
                        f"Panel boxes reused from detector '{config.detector.detector.value}' "
                        f"(skipped Kumiko, panels={len(native_panels)})"
                    )
        
            # 处理bbox调试图（如果检测器返回了）
            if self.verbose and result and len(result) == 3 and result[2] is not None:
                third_elem = result[2]
                # 检查是否是tuple（包含三张图）
                if isinstance(third_elem, tuple) and len(third_elem) == 3:
                    try:
                        logger.info(f'[DEBUG] Processing 3-element tuple: {[type(x) for x in third_elem]}')
                        bbox_img, binary_mask_img, raw_mask_mask = third_elem
                        # 保存边框调试图
                        bbox_debug_path = self._result_path('bboxes_with_scores.png')
                        imwrite_unicode(bbox_debug_path, bbox_img, logger)
                        logger.info(f'Saved bbox debug image to {bbox_debug_path}')
                        # 保存二值化mask
                        binary_mask_path = self._result_path('mask_binary.png')
                        imwrite_unicode(binary_mask_path, binary_mask_img, logger)
                        logger.info(f'Saved binary mask to {binary_mask_path}')
                        # 暂存raw_mask_mask到ctx以便后续生成对比图
                        ctx.raw_mask_mask = raw_mask_mask
                        logger.info(f'[DEBUG] Stored raw_mask_mask for later comparison (shape: {raw_mask_mask.shape})')
                        result = (result[0], result[1], None)
                    except Exception as e:
                        logger.error(f'Failed to save bbox debug images: {e}')
                # 兼容2张图的情况
                elif isinstance(third_elem, tuple) and len(third_elem) == 2:
                    try:
                        bbox_img, binary_mask_img = third_elem
                        bbox_debug_path = self._result_path('bboxes_with_scores.png')
                        imwrite_unicode(bbox_debug_path, bbox_img, logger)
                        logger.info(f'Saved bbox debug image to {bbox_debug_path}')
                        binary_mask_path = self._result_path('mask_binary.png')
                        imwrite_unicode(binary_mask_path, binary_mask_img, logger)
                        logger.info(f'Saved binary mask to {binary_mask_path}')
                        result = (result[0], result[1], None)
                    except Exception as e:
                        logger.error(f'Failed to save bbox debug images: {e}')
                # 兼容单张图的情况（包括混合检测调试图）
                elif isinstance(third_elem, np.ndarray) and len(third_elem.shape) == 3:
                    try:
                        # 如果实际启用了YOLO辅助检测，优先保存为混合检测调试图
                        if use_yolo_obb:
                            # 保存混合检测调试图
                            hybrid_debug_path = self._result_path('hybrid_detection_boxes.png')
                            imwrite_unicode(hybrid_debug_path, cv2.cvtColor(third_elem, cv2.COLOR_RGB2BGR), logger)
                            logger.info(f'✅ Saved hybrid detection debug image: {hybrid_debug_path}')
                        else:
                            # 保存普通bbox调试图
                            bbox_debug_path = self._result_path('bboxes_with_scores.png')
                            imwrite_unicode(bbox_debug_path, third_elem, logger)
                            logger.info(f'Saved bbox debug image to {bbox_debug_path}')
                        result = (result[0], result[1], None)
                    except Exception as e:
                        logger.error(f'Failed to save bbox debug image: {e}')

            if import_yolo_labels and imported_textlines and not self.load_text:
                detector_box_count = len(result[0]) if result and result[0] else 0
                raw_mask = result[1] if result and len(result) > 1 else None
                if raw_mask is None:
                    raw_mask = imported_mask_raw
                ctx.used_imported_yolo_labels = True
                result = (imported_textlines, raw_mask, result[2] if result and len(result) > 2 else None)
                logger.info(
                    f"Import YOLO labels enabled: replace detector boxes with imported boxes "
                    f"(detector_boxes={detector_box_count}, imported_boxes={len(imported_textlines)})"
                )
        
        # --- BEGIN NON-MAXIMUM SUPPRESSION (NMS) FOR DE-DUPLICATION ---
        if result and result[0]:
            try:
                from shapely.geometry import Polygon

                def calculate_iou(box_1, box_2):
                    poly_1 = Polygon(box_1.pts)
                    poly_2 = Polygon(box_2.pts)
                    if not poly_1.is_valid or not poly_2.is_valid:
                        return 0.0
                    intersection_area = poly_1.intersection(poly_2).area
                    union_area = poly_1.union(poly_2).area
                    if union_area == 0:
                        return 0.0
                    return intersection_area / union_area

                textlines = result[0][:] # Work on a copy
                textlines.sort(key=lambda x: x.prob, reverse=True)
                
                kept_textlines = []
                while textlines:
                    current_box = textlines.pop(0)
                    kept_textlines.append(current_box)
                    remaining_textlines = []
                    for box in textlines:
                        iou = calculate_iou(current_box, box)
                        if iou < 0.9: # IoU threshold, 0.9 means very high overlap
                            remaining_textlines.append(box)
                    textlines = remaining_textlines

                if len(result[0]) != len(kept_textlines):
                    logger.info(f"Removed {len(result[0]) - len(kept_textlines)} duplicate lines via NMS.")
                    result = (kept_textlines, result[1], result[2])

            except Exception as e:
                logger.error(f"An error occurred during Non-Maximum Suppression: {e}")
                pass
        # --- END NON-MAXIMUM SUPPRESSION (NMS) ---

        # 拆分检测框：
        # - 前向流程（OCR/翻译）不包含 other
        # - 保留 other 供 textline_merge 的模型辅助合并阶段使用
        if result and result[0]:
            all_textlines = result[0]
            forward_textlines = []
            other_textlines = []
            for txtln in all_textlines:
                det_label = getattr(txtln, 'det_label', None) or getattr(txtln, 'yolo_label', None)
                if isinstance(det_label, str) and det_label.strip().lower() == 'other':
                    other_textlines.append(txtln)
                else:
                    forward_textlines.append(txtln)
            ctx.model_assisted_other_textlines = other_textlines
            ctx.all_detected_textlines = all_textlines
            if other_textlines:
                logger.info(
                    f"Detection split: total={len(all_textlines)}, "
                    f"forward={len(forward_textlines)}, other_for_model_assisted_merge={len(other_textlines)}"
                )
            result = (forward_textlines, result[1], result[2])

        return result

    _OUTSIDE_BUBBLE_FONT_OVERLAP_THRESHOLD = 0.30

    def _should_prime_bubble_cache_for_detect_only(self, config: Config) -> bool:
        ocr_cfg = getattr(config, 'ocr', None)
        detector_cfg = getattr(config, 'detector', None)
        load_text = bool(getattr(self, 'load_text', False))
        return any(
            (
                bool(getattr(ocr_cfg, 'use_model_bubble_filter', False)),
                (
                    bool(getattr(detector_cfg, 'use_yolo_obb', False))
                    and not detector_skips_yolo_obb(getattr(detector_cfg, 'detector', None))
                    and bool(getattr(detector_cfg, 'use_sfx_filter', False))
                    and not bool(getattr(detector_cfg, 'sfx_filter_include_bubble_text', False))
                    and not load_text
                ),
            )
        )

    def _should_prime_bubble_cache(self, config: Config) -> bool:
        render_cfg = getattr(config, 'render', None)
        ocr_cfg = getattr(config, 'ocr', None)
        detector_cfg = getattr(config, 'detector', None)
        inpainter_cfg = getattr(config, 'inpainter', None)
        translate_from_boxes = bool(getattr(self, 'translate_from_boxes', False))
        load_text = bool(getattr(self, 'load_text', False))
        outside_bubble_font = (
            getattr(render_cfg, 'outside_bubble_font_family', None) or ''
        ).strip()
        return any(
            (
                getattr(render_cfg, 'layout_mode', None) == 'balloon_fill',
                bool(getattr(render_cfg, 'page_font_consistency', False)),
                bool(getattr(render_cfg, 'center_text_in_bubble', False)),
                bool(outside_bubble_font),
                bool(getattr(ocr_cfg, 'use_model_bubble_filter', False)) and not translate_from_boxes,
                bool(getattr(ocr_cfg, 'use_model_bubble_repair_intersection', False)),
                bool(getattr(ocr_cfg, 'limit_mask_dilation_to_bubble_mask', False)),
                bool(getattr(inpainter_cfg, 'solid_fill_pure_bubbles', False))
                and getattr(inpainter_cfg, 'inpainter', None)
                not in (Inpainter.original, Inpainter.none, Inpainter.blur),
                (
                    not translate_from_boxes
                    and bool(getattr(detector_cfg, 'use_yolo_obb', False))
                    and not detector_skips_yolo_obb(getattr(detector_cfg, 'detector', None))
                    and bool(getattr(detector_cfg, 'use_sfx_filter', False))
                    and not bool(getattr(detector_cfg, 'sfx_filter_include_bubble_text', False))
                    and not load_text
                ),
            )
        )

    def _prime_bubble_detection_cache(self, config: Config, ctx: Context) -> None:
        # Keep the mask beside img_rgb in the existing per-image context.
        if ctx.bubble_mask is not None:
            return
        image = getattr(ctx, 'img_rgb', None)
        if image is None or getattr(image, 'size', 0) == 0:
            return
        if not self._should_prime_bubble_cache(config):
            return
        try:
            result = detect_bubbles_with_mangalens(image, return_annotated=False, verbose=False)
            ctx.bubble_mask = build_bubble_mask_from_mangalens_result(result, image.shape[:2])
            ctx.bubble_mask_failed = False
            ctx.bubble_seams = None
            detected = len(result.detections) if result is not None else 0
            logger.info(f"Bubble mask prepared in image context: detections={detected}")
        except Exception as exc:
            ctx.bubble_mask = np.zeros(image.shape[:2], dtype=np.uint8)
            ctx.bubble_mask_failed = True
            ctx.bubble_seams = None
            logger.warning(f"Bubble mask preparation failed: {exc}")

    def _save_labeled_textline_debug_image(self, img_rgb: np.ndarray, textlines: List, filename: str = 'bboxes_unfiltered_labeled.png'):
        """
        在原图上绘制带标签的检测框调试图（仅供 verbose 模式调用）。
        """
        if img_rgb is None or textlines is None:
            return
        if len(textlines) == 0:
            return

        # BGR 颜色映射（OpenCV）
        label_colors = {
            'balloon': (255, 255, 0),       # 青
            'qipao': (0, 255, 0),           # 绿
            'other': (0, 255, 255),         # 黄
            'changfangtiao': (255, 0, 255), # 品红
            'fangkuai': (255, 128, 0),      # 橙
            'kuangwai': (128, 0, 255),      # 紫
            'hengxie': (255, 128, 0),       # 橙
            'shuqing': (128, 0, 255),       # 紫
            'unlabeled': (200, 200, 200),   # 灰
        }

        try:
            canvas_bgr = cv2.cvtColor(np.copy(img_rgb), cv2.COLOR_RGB2BGR)
            label_stats = {}
            for idx, txtln in enumerate(textlines):
                pts = getattr(txtln, 'pts', None)
                if pts is None:
                    continue
                pts = np.asarray(pts, dtype=np.int32)
                if pts.size == 0:
                    continue

                label = getattr(txtln, 'det_label', None) or getattr(txtln, 'yolo_label', None) or 'unlabeled'
                label = str(label).strip().lower() if label is not None else 'unlabeled'
                if not label:
                    label = 'unlabeled'
                color = label_colors.get(label, (80, 80, 255))  # 未知标签：红

                cv2.polylines(canvas_bgr, [pts], True, color=color, thickness=2)

                x = int(np.min(pts[:, 0]))
                y = int(np.min(pts[:, 1])) - 6
                if y < 12:
                    y = int(np.max(pts[:, 1])) + 14
                caption = f'{idx}:{label}'
                cv2.putText(canvas_bgr, caption, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 2, cv2.LINE_AA)
                cv2.putText(canvas_bgr, caption, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)

                label_stats[label] = label_stats.get(label, 0) + 1

            out_path = self._result_path(filename)
            imwrite_unicode(out_path, canvas_bgr, logger)
            logger.info(f'Saved labeled textline debug image to {out_path}')
            logger.info(f'Textline label statistics: {label_stats}')
        except Exception as e:
            logger.error(f'Failed to save labeled textline debug image: {e}')

    async def _unload_model(self, tool: str, model: str, **kwargs):
        logger.info(f"Unloading {tool} model: {model}")
        match tool:
            case 'colorizer':
                await unload_colorization(model)
            case 'detection':
                await unload_detection(model)
            case 'inpainting':
                await unload_inpainting(model)
            case 'ocr':
                await unload_ocr(model)
            case 'text_color':
                await unload_text_color(model)
            case 'upscaling':
                await unload_upscaling(model, **kwargs)
            case 'translation':
                await unload_translation(model)
            case 'textline_merge':
                # textline_merge 不需要卸载（无模型）
                logger.debug("textline_merge does not require unloading")
            case 'rendering':
                # rendering 不需要卸载（无模型）
                logger.debug("rendering does not require unloading")
            case _:
                logger.warning(f"Unknown tool type for unloading: {tool}")
        
        # 清理 Python 内存（对 CPU 和 GPU 都有效）
        import gc
        gc.collect()
        
        # 卸载后主动回收 CUDA 缓存并同步 GPU 任务
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.synchronize()
        
        logger.info(f"Model {tool}/{model} unloaded; memory released")

    # gc.collect() 的耗时取决于进程内对象总数（torch 进程约百毫秒级），与待释放内存无关；
    # 大数组由引用计数即时回收，Python 自动分代 GC 兜底循环引用，
    # 显式全堆扫描按时间限流（覆盖交互式导出的常见间隔）
    _GC_MIN_INTERVAL_S = 60.0
    _last_gc_collect_ts = 0.0

    def _cleanup_gpu_memory(self, aggressive: bool = False):
        """清理 GPU 显存的辅助方法。

        Args:
            aggressive: 是否执行激进清理（empty_cache/ipc_collect）。
                        批次边界与模型卸载后建议 True。
        """
        now = time.monotonic()
        if now - MangaTranslator._last_gc_collect_ts >= MangaTranslator._GC_MIN_INTERVAL_S:
            import gc
            gc.collect()
            MangaTranslator._last_gc_collect_ts = now

        # 仅在 CUDA 设备下执行显存清理；MPS 目前无等价 empty_cache。
        device_str = str(getattr(self, 'device', ''))
        if device_str.startswith('cuda'):
            try:
                import torch
                if torch.cuda.is_available():
                    if aggressive:
                        torch.cuda.empty_cache()
                        if hasattr(torch.cuda, 'ipc_collect'):
                            torch.cuda.ipc_collect()
                    torch.cuda.synchronize()
            except Exception:
                pass

    def _get_cuda_memory_snapshot(self) -> Optional[dict]:
        """获取当前 CUDA 显存快照。非 CUDA 设备返回 None。"""
        device_str = str(getattr(self, 'device', ''))
        if not device_str.startswith('cuda'):
            return None
        try:
            if not torch.cuda.is_available():
                return None
            device = torch.device(device_str)
            device_index = device.index if device.index is not None else torch.cuda.current_device()
            free_bytes, total_bytes = torch.cuda.mem_get_info(device_index)
            return {
                'device': device_index,
                'allocated_mb': torch.cuda.memory_allocated(device_index) / (1024 ** 2),
                'reserved_mb': torch.cuda.memory_reserved(device_index) / (1024 ** 2),
                'peak_allocated_mb': torch.cuda.max_memory_allocated(device_index) / (1024 ** 2),
                'peak_reserved_mb': torch.cuda.max_memory_reserved(device_index) / (1024 ** 2),
                'free_mb': free_bytes / (1024 ** 2),
                'total_mb': total_bytes / (1024 ** 2),
            }
        except Exception:
            return None

    def _log_cuda_memory_snapshot(self, stage: str, include_peak: bool = True):
        """打印 CUDA 显存占用快照，便于定位阶段性显存增长。"""
        if not self.verbose:
            return
        snapshot = self._get_cuda_memory_snapshot()
        if snapshot is None:
            return
        peak_suffix = ""
        if include_peak:
            peak_suffix = (
                f", peak_allocated={snapshot['peak_allocated_mb']:.1f}MB"
                f", peak_reserved={snapshot['peak_reserved_mb']:.1f}MB"
            )
        logger.debug(
            f"[VRAM] {stage}: cuda:{snapshot['device']}, allocated={snapshot['allocated_mb']:.1f}MB, reserved={snapshot['reserved_mb']:.1f}MB{peak_suffix}, free={snapshot['free_mb']:.1f}MB, total={snapshot['total_mb']:.1f}MB"
        )
    
    def _clear_context_intermediate_fields(self, ctx, include_result=False):
        for field_name in self._CONTEXT_INTERMEDIATE_FIELDS:
            if hasattr(ctx, field_name) and getattr(ctx, field_name) is not None:
                delattr(ctx, field_name)
                setattr(ctx, field_name, None)

        if include_result and hasattr(ctx, 'result') and ctx.result is not None:
            del ctx.result
            ctx.result = None

    def _cleanup_context_memory(self, ctx, keep_result=True):
        """
        清理单个上下文的中间数据（用于特殊模式）
        
        Args:
            ctx: Context对象
            keep_result: bool - 是否保留 ctx.result
        """
        # 清理输入图像
        if hasattr(ctx, 'input') and ctx.input is not None:
            if keep_result and hasattr(ctx, 'result') and ctx.input is ctx.result:
                pass
            else:
                if hasattr(ctx.input, 'close'):
                    try:
                        ctx.input.close()
                    except Exception:
                        pass
            del ctx.input
            ctx.input = None
        
        # 清理中间处理图像
        self._clear_context_intermediate_fields(ctx, include_result=not keep_result)
        
        # 强制垃圾回收和GPU显存清理
        self._cleanup_gpu_memory()
        logger.debug('[MEMORY] Context cleanup completed')

    @staticmethod
    def _detach_context_result(ctx):
        """Make ctx.result independent from input images and lazy file handles."""
        result = getattr(ctx, 'result', None)
        if result is None:
            return
        aliased = (
            result is getattr(ctx, 'input', None)
            or result is getattr(ctx, 'upscaled', None)
            or result is getattr(ctx, 'img_colorized', None)
        )
        # dump_image 产物是全新的内存图像；只有输入别名或仍持文件句柄的图才需要复制
        file_backed = isinstance(result, ImageFile.ImageFile) or getattr(result, 'fp', None) is not None
        if not aliased and not file_backed:
            return
        result.load()
        ctx.result = result.copy()

    @staticmethod
    def _align_preloaded_inpainted(inpainted, img_rgb):
        """将内存直通载荷里的修复图规整为与工作图同尺寸的 RGB uint8 数组。"""
        if inpainted is None or img_rgb is None:
            return None
        arr = np.asarray(inpainted)
        if arr.ndim == 2:
            arr = np.repeat(arr[:, :, None], 3, axis=2)
        elif arr.ndim == 3 and arr.shape[2] > 3:
            arr = arr[:, :, :3]
        elif arr.ndim != 3:
            logger.warning(f"[load_text] preloaded inpainted shape invalid: {arr.shape}, ignored")
            return None
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        target_h, target_w = img_rgb.shape[:2]
        if arr.shape[0] != target_h or arr.shape[1] != target_w:
            arr = cv2.resize(arr, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
        return np.ascontiguousarray(arr)

    
    def _cleanup_batch_memory(self, current_batch_images=None, preprocessed_contexts=None, translated_contexts=None, keep_results=True):
        """
        统一的批次内存清理方法
        
        Args:
            current_batch_images: List[(image, config)] - 当前批次的原始图片
            preprocessed_contexts: List[(ctx, config)] - 预处理后的上下文
            translated_contexts: List[(ctx, config)] - 翻译后的上下文
            keep_results: bool - 是否保留 ctx.result（用于返回结果）
        """
#         import gc
        
        # 1. 清理原始图片
        if current_batch_images:
            for image, _ in current_batch_images:
                is_result = False
                if keep_results and translated_contexts:
                    for t_ctx, _ in translated_contexts:
                        if hasattr(t_ctx, 'result') and t_ctx.result is image:
                            is_result = True
                            break
                if not is_result:
                    if hasattr(image, 'close'):
                        try:
                            image.close()
                        except Exception:
                            pass
            current_batch_images.clear()
        
        # 2. 清理预处理上下文中的输入图像
        if preprocessed_contexts:
            for ctx, _ in preprocessed_contexts:
                if hasattr(ctx, 'input') and ctx.input is not None:
                    is_result = False
                    if keep_results and translated_contexts:
                        for t_ctx, _ in translated_contexts:
                            if hasattr(t_ctx, 'result') and t_ctx.result is ctx.input:
                                is_result = True
                                break
                    if not is_result:
                        # 先关闭再删除
                        if hasattr(ctx.input, 'close'):
                            try:
                                ctx.input.close()
                            except Exception:
                                pass
                    del ctx.input
                    ctx.input = None
            preprocessed_contexts.clear()
        
        # 3. 清理翻译上下文中的中间图像
        if translated_contexts:
            for ctx, _ in translated_contexts:
                # 清理中间处理图像（使用 del 显式删除）
                self._clear_context_intermediate_fields(ctx, include_result=not keep_results)
            
            translated_contexts.clear()
        
        # 4. 强制垃圾回收和GPU显存清理
        # 批次边界执行激进显存回收，避免长批处理中显存持续增长。
        self._cleanup_gpu_memory(aggressive=True)
        
        # 5. Windows 特定：强制释放物理内存
        try:
            import ctypes
            ctypes.windll.kernel32.SetProcessWorkingSetSize(-1, -1, -1)
            logger.debug('[MEMORY] Windows working set trimmed')
        except Exception:
            pass  # 非 Windows 系统时忽略
        
        logger.debug('[MEMORY] Batch cleanup completed')

    def _build_image_load_error_context(self, image_name: str, error: Exception, config: Config = None) -> Context:
        ctx = Context()
        ctx.image_name = image_name
        ctx.text_regions = []
        ctx.success = False
        ctx.translation_error = str(error)
        ctx.error = ctx.translation_error
        if config is not None:
            ctx.config = config
        return ctx

    def _format_pipeline_error_message(self, stage: str, error: Exception) -> str:
        stage_labels = {
            "preprocessing": "Preprocessing",
            "ocr": "OCR",
            "colorizing": "Colorization",
            "upscaling": "Upscaling",
            "detection": "Detection",
            "text_color": "Text color estimation",
            "textline_merge": "Text line merging",
            "translation": "Translation",
            "mask-generation": "Mask generation",
            "inpainting": "Inpainting",
            "rendering": "Rendering",
            "saving": "Saving",
        }
        raw_message = str(error).strip() or repr(error)
        stage_label = stage_labels.get(stage, stage or "Processing")
        return f"{stage_label} failed: {raw_message}"

    def _resolve_pipeline_error(self, stage: str, error: Exception) -> tuple[str, Exception]:
        if isinstance(error, FileTranslationFailure):
            stage = error.stage or stage
            error = error.original_error
        return stage, error

    def _build_stage_error_context(
        self,
        image,
        error: Exception,
        config: Config = None,
        stage: str = "",
    ) -> Context:
        stage, error = self._resolve_pipeline_error(stage, error)
        image_name = getattr(image, "name", None) if image is not None else None
        ctx = Context()
        if image is not None:
            ctx.input = image
        if image_name:
            ctx.image_name = image_name
        ctx.text_regions = []
        ctx.success = False
        ctx.translation_error = self._format_pipeline_error_message(stage, error)
        ctx.error = ctx.translation_error
        if config is not None:
            ctx.config = config
        return ctx

    def _mark_context_failure(self, ctx: Context, error: Exception, stage: str = "") -> Context:
        stage, error = self._resolve_pipeline_error(stage, error)
        if ctx is None:
            ctx = Context()
        if ctx.text_regions is None:
            ctx.text_regions = []
        if not getattr(ctx, "image_name", None):
            input_image = getattr(ctx, "input", None)
            input_name = getattr(input_image, "name", None) if input_image is not None else None
            if input_name:
                ctx.image_name = input_name
        ctx.success = False
        ctx.translation_error = self._format_pipeline_error_message(stage, error)
        ctx.error = ctx.translation_error
        return ctx

    def _materialize_batch_inputs(self, batch_items: List[tuple]) -> tuple[list[tuple], list[Context]]:
        """
        Lazily load path-based items so batching stays under backend control.
        """
        loaded_items: list[tuple] = []
        load_errors: list[Context] = []

        for image_or_path, config in batch_items:
            if isinstance(image_or_path, str):
                image_path = image_or_path
                try:
                    with open(image_path, 'rb') as f:
                        image = open_pil_image(f, eager=True)
                    image.name = image_path
                    loaded_items.append((image, config))
                except Exception as exc:
                    logger.error(f"Failed to load image {image_path}: {exc}")
                    load_errors.append(self._build_image_load_error_context(image_path, exc, config))
                continue

            loaded_items.append((image_or_path, config))

        return loaded_items, load_errors

    # Background models cleanup job.
    async def _detector_cleanup_job(self):
        logger.info(f"Model cleanup job started with models_ttl={self.models_ttl} seconds")
        while True:
            if self.models_ttl == 0:
                await asyncio.sleep(1)
                continue
            now = time.time()
            for (tool, model), last_used in list(self._model_usage_timestamps.items()):
                time_since_last_use = now - last_used
                if time_since_last_use > self.models_ttl:
                    logger.info(f"Model {tool}/{model} has been idle for {time_since_last_use:.1f}s (TTL: {self.models_ttl}s), unloading...")
                    await self._unload_model(tool, model)
                    del self._model_usage_timestamps[(tool, model)]
            await asyncio.sleep(1)

    def _resolve_ocr_prob_threshold(self, config: Config) -> float:
        return config.ocr.prob if config.ocr.prob is not None else 0.1

    @staticmethod
    def _get_textline_text(textline) -> str:
        return str(getattr(textline, 'text', '') or '')

    @staticmethod
    def _get_textline_prob(textline) -> float:
        try:
            return float(getattr(textline, 'prob', 1.0))
        except (TypeError, ValueError):
            return 1.0

    def _textline_needs_secondary_ocr(self, textline, prob_threshold: float) -> bool:
        return (
            not self._get_textline_text(textline).strip()
            or self._get_textline_prob(textline) < prob_threshold
        )

    def _filter_ocr_textlines(self, config: Config, textlines, prob_threshold: float):
        filtered_textlines = []
        filter_list_count = 0
        low_confidence_count = 0

        for textline in textlines:
            text = self._get_textline_text(textline)
            if not text.strip():
                continue

            textline_prob = self._get_textline_prob(textline)
            if textline_prob < prob_threshold:
                low_confidence_count += 1
                logger.info(
                    f'OCR filtered low-confidence text line: prob={textline_prob:.4f} < threshold={prob_threshold:.4f}, text="{text}"'
                )
                continue

            if self.filter_text_enabled:
                match_result = match_filter(text)
                if match_result:
                    matched_word, match_type = match_result
                    match_label = {"精确": "exact", "包含": "substring"}.get(match_type, match_type)
                    filter_list_count += 1
                    logger.info(f'OCR filtered text line ({match_label} match): "{text}" -> matched: "{matched_word}"')
                    continue

            if config.render.font_color_fg:
                textline.fg_r, textline.fg_g, textline.fg_b = config.render.font_color_fg
            if config.render.font_color_bg:
                textline.bg_r, textline.bg_g, textline.bg_b = config.render.font_color_bg
            filtered_textlines.append(textline)

        if filter_list_count > 0:
            logger.info(f"OCR filter list: removed {filter_list_count} text lines")
        if low_confidence_count > 0:
            logger.info(f"OCR confidence filter: removed {low_confidence_count} text lines")

        return filtered_textlines

    _BLOCK_LEVEL_OCR_ENGINES = {
        Ocr.mocr,
        Ocr.paddleocr_vl,
        Ocr.hayai_ocr,
        Ocr.openai_ocr,
        Ocr.gemini_ocr,
        'mocr',
        'paddleocr_vl',
        'hayai_ocr',
        'hayai_ocr_v2',
        'openai_ocr',
        'gemini_ocr',
    }

    @classmethod
    def _is_single_line_ocr_engine(cls, ocr_engine) -> bool:
        ocr_val = ocr_engine.value if hasattr(ocr_engine, 'value') else ocr_engine
        return ocr_engine not in cls._BLOCK_LEVEL_OCR_ENGINES and ocr_val not in cls._BLOCK_LEVEL_OCR_ENGINES

    @staticmethod
    def _join_subline_texts(parts: List[str]) -> str:
        def _is_tight_join_char(ch: str) -> bool:
            return (
                '\u2010' <= ch <= '\u204f'
                or '\u3000' <= ch <= '\u9fff'
                or '\uff00' <= ch <= '\uffef'
            )

        joined = ''
        for raw in parts:
            part = (raw or '').strip()
            if not part:
                continue
            if not joined:
                joined = part
                continue
            if _is_tight_join_char(joined[-1]) or _is_tight_join_char(part[0]) or part[0] in '!?.,:;)]}':
                joined += part
            else:
                joined += ' ' + part
        return joined

    async def _dispatch_ocr_with_block_split(
        self,
        ocr_engine,
        image: np.ndarray,
        input_textlines: List[Quadrilateral],
        ocr_config,
        runtime_config: Config,
        bubble_mask: Optional[np.ndarray],
    ) -> List[Quadrilateral]:
        """当整块检测器（如 koharu_layout_highres）附带了按字形投影切出的 sub_textlines，
        且当前 OCR 为 48px/32px/paddleocr 等单行模型时，先拆成单行识别再按原块重组，
        使单行 OCR 无需重新 merge 也能准确识别多列气泡；块级 OCR 及其他检测器零改动直通。
        """
        if not input_textlines or not self._is_single_line_ocr_engine(ocr_engine):
            return await dispatch_ocr(
                ocr_engine,
                image,
                input_textlines,
                ocr_config,
                self.device,
                self.verbose,
                runtime_config=runtime_config,
                bubble_mask=bubble_mask,
                cancel_check=self._cancel_check_callback,
            )

        has_splittable = any(
            len(getattr(tl, 'sub_textlines', None) or []) >= 2 for tl in input_textlines
        )
        if not has_splittable:
            return await dispatch_ocr(
                ocr_engine,
                image,
                input_textlines,
                ocr_config,
                self.device,
                self.verbose,
                runtime_config=runtime_config,
                bubble_mask=bubble_mask,
                cancel_check=self._cancel_check_callback,
            )

        flat_lines: List[Quadrilateral] = []
        split_parent_indices: set = set()
        for p_idx, tl in enumerate(input_textlines):
            subs = getattr(tl, 'sub_textlines', None) or []
            if len(subs) >= 2:
                split_parent_indices.add(p_idx)
                for s_idx, sq in enumerate(subs):
                    # 拷贝子框避免混合 OCR 或二次调用相互污染状态
                    sq_copy = Quadrilateral(sq.pts.copy(), '', float(sq.prob))
                    sq_copy.font_size = float(getattr(sq, 'font_size', tl.font_size))
                    sq_copy.direction = getattr(sq, 'direction', tl.direction)
                    sq_copy.assigned_direction = getattr(sq, 'assigned_direction', tl.assigned_direction)
                    sq_copy._block_split_parent_idx = p_idx
                    sq_copy._block_split_sub_idx = s_idx
                    flat_lines.append(sq_copy)
            else:
                tl._block_split_parent_idx = p_idx
                tl._block_split_sub_idx = 0
                flat_lines.append(tl)

        logger.info(
            f"Single-line OCR '{ocr_engine.value if hasattr(ocr_engine, 'value') else ocr_engine}' "
            f"with block boxes: expanded {len(input_textlines)} blocks -> {len(flat_lines)} projected lines"
        )

        raw_results = await dispatch_ocr(
            ocr_engine,
            image,
            flat_lines,
            ocr_config,
            self.device,
            self.verbose,
            runtime_config=runtime_config,
            bubble_mask=bubble_mask,
            cancel_check=self._cancel_check_callback,
        )

        grouped: dict[int, List[Tuple[int, Quadrilateral]]] = {}
        for res_tl in raw_results:
            p_idx = getattr(res_tl, '_block_split_parent_idx', None)
            s_idx = int(getattr(res_tl, '_block_split_sub_idx', 0))
            if hasattr(res_tl, '_block_split_parent_idx'):
                delattr(res_tl, '_block_split_parent_idx')
            if hasattr(res_tl, '_block_split_sub_idx'):
                delattr(res_tl, '_block_split_sub_idx')
            if p_idx is not None:
                grouped.setdefault(int(p_idx), []).append((s_idx, res_tl))

        # 清理可能被 ignore_bubble 跳过而未出现在 raw_results 中的临时标记
        for tl in input_textlines:
            if hasattr(tl, '_block_split_parent_idx'):
                delattr(tl, '_block_split_parent_idx')
            if hasattr(tl, '_block_split_sub_idx'):
                delattr(tl, '_block_split_sub_idx')

        reassembled: List[Quadrilateral] = []
        for p_idx, parent_tl in enumerate(input_textlines):
            entries = grouped.get(p_idx)
            if not entries:
                continue
            if p_idx not in split_parent_indices:
                reassembled.append(entries[0][1])
                continue

            entries.sort(key=lambda pair: pair[0])
            sub_results = [pair[1] for pair in entries]
            non_empty = [s for s in sub_results if (getattr(s, 'text', '') or '').strip()]
            if non_empty:
                parent_tl.text = self._join_subline_texts([s.text for s in non_empty])
                weights = [max(1.0, float(getattr(s, 'area', 1.0))) for s in non_empty]
                w_sum = sum(weights)
                parent_tl.prob = float(sum(float(getattr(s, 'prob', 0.0)) * w for s, w in zip(non_empty, weights)) / w_sum)
                parent_tl.fg_r = int(round(sum(int(getattr(s, 'fg_r', 0)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl.fg_g = int(round(sum(int(getattr(s, 'fg_g', 0)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl.fg_b = int(round(sum(int(getattr(s, 'fg_b', 0)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl.bg_r = int(round(sum(int(getattr(s, 'bg_r', 255)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl.bg_g = int(round(sum(int(getattr(s, 'bg_g', 255)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl.bg_b = int(round(sum(int(getattr(s, 'bg_b', 255)) * w for s, w in zip(non_empty, weights)) / w_sum))
                parent_tl._has_native_color = all(bool(getattr(s, '_has_native_color', False)) for s in non_empty)
                prev_est = int(getattr(parent_tl, 'estimated_line_count', 1) or 1)
                parent_tl.estimated_line_count = max(prev_est, len(non_empty))
            else:
                parent_tl.text = ''
                parent_tl.prob = max((float(getattr(s, 'prob', 0.0)) for s in sub_results), default=0.0)
                parent_tl._has_native_color = False
            reassembled.append(parent_tl)

        return reassembled

    async def _run_ocr(self, config: Config, ctx: Context):
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()
        
        current_time = time.time()
        self._model_usage_timestamps[("ocr", config.ocr.ocr)] = current_time
        
        # 为OCR创建子文件夹（只在verbose模式下）
        if self.verbose:
            image_subfolder = self._get_image_subfolder()
            if image_subfolder:
                if self.result_sub_folder:
                    ocr_result_dir = os.path.join(BASE_PATH, 'result', self.result_sub_folder, image_subfolder, 'ocrs')
                else:
                    ocr_result_dir = os.path.join(BASE_PATH, 'result', image_subfolder, 'ocrs')
                os.makedirs(ocr_result_dir, exist_ok=True)
            else:
                ocr_result_dir = os.path.join(BASE_PATH, 'result', self.result_sub_folder, 'ocrs')
                os.makedirs(ocr_result_dir, exist_ok=True)
        else:
            # 非verbose模式下使用临时目录或不创建OCR结果目录
            ocr_result_dir = None
        
        # 临时设置环境变量供OCR模块使用
        old_ocr_dir = os.environ.get('MANGA_OCR_RESULT_DIR', None)
        if ocr_result_dir:
            os.environ['MANGA_OCR_RESULT_DIR'] = ocr_result_dir
        
        ocr_prob_threshold = self._resolve_ocr_prob_threshold(config)
        effective_ocr_config = config.ocr
        if getattr(ctx, '_skip_ocr_bubble_filter', False) and (
            bool(getattr(effective_ocr_config, 'use_model_bubble_filter', False))
            or float(getattr(effective_ocr_config, 'ignore_bubble', 0.0) or 0.0) > 0
        ):
            if hasattr(effective_ocr_config, 'model_copy'):
                effective_ocr_config = effective_ocr_config.model_copy(
                    update={'use_model_bubble_filter': False, 'ignore_bubble': 0.0}
                )
            else:
                effective_ocr_config = copy.copy(effective_ocr_config)
                effective_ocr_config.use_model_bubble_filter = False
                effective_ocr_config.ignore_bubble = 0.0
            logger.info(
                "[Translate from Boxes] Skipping OCR bubble filters "
                "(use_model_bubble_filter / ignore_bubble) to preserve reviewed boxes."
            )

        try:
            # --- Primary OCR run ---
            primary_ocr_engine = effective_ocr_config.ocr
            ocr_name = primary_ocr_engine.value if hasattr(primary_ocr_engine, 'value') else primary_ocr_engine
            logger.info(f"Running primary OCR with: {ocr_name}")
            textlines = await self._dispatch_ocr_with_block_split(
                primary_ocr_engine,
                ctx.img_rgb,
                ctx.textlines,
                effective_ocr_config,
                config,
                ctx.bubble_mask,
            )

            # --- BEGIN: HYBRID OCR LOGIC ---
            if effective_ocr_config.use_hybrid_ocr:
                self._check_cancelled()
                # Identify textlines that failed recognition or have low confidence
                # 判断失败条件：文本为空 或 置信度低于阈值
                failed_indices = [
                    i for i, tl in enumerate(textlines) 
                    if self._textline_needs_secondary_ocr(tl, ocr_prob_threshold)
                ]
                
                if failed_indices:
                    # Use textlines[i] instead of ctx.textlines[i] because OCR may have changed the order
                    failed_textlines = [textlines[i] for i in failed_indices]
                    logger.info(f"{len(failed_textlines)} textlines failed or have low confidence (< {ocr_prob_threshold}) with primary OCR. Trying secondary OCR...")
                    
                    secondary_ocr_engine = effective_ocr_config.secondary_ocr
                    # We can reuse the same config object, just switching the engine
                    secondary_config = effective_ocr_config
                    
                    secondary_ocr_name = secondary_ocr_engine.value if hasattr(secondary_ocr_engine, 'value') else secondary_ocr_engine
                    logger.info(f"Running secondary OCR with: {secondary_ocr_name}")
                    secondary_results = await self._dispatch_ocr_with_block_split(
                        secondary_ocr_engine,
                        ctx.img_rgb,
                        failed_textlines,
                        secondary_config,
                        config,
                        ctx.bubble_mask,
                    )
                    
                    # Merge the results back into the original list
                    for i, result_tl in zip(failed_indices, secondary_results):
                        textlines[i] = result_tl # Replace the failed textline with the new result
                    
                    logger.info("Secondary OCR processing finished.")
                    
                    # ✅ 混合OCR完成后清理,防止两次OCR调用累积
#                     import gc
                    if 'secondary_results' in locals():
                        del secondary_results
                    if 'failed_textlines' in locals():
                        del failed_textlines
                    if 'failed_indices' in locals():
                        del failed_indices
                    self._cleanup_gpu_memory()
            # --- END: HYBRID OCR LOGIC ---

        finally:
            # 恢复环境变量
            if old_ocr_dir is not None:
                os.environ['MANGA_OCR_RESULT_DIR'] = old_ocr_dir
            elif 'MANGA_OCR_RESULT_DIR' in os.environ:
                del os.environ['MANGA_OCR_RESULT_DIR']

        return self._filter_ocr_textlines(config, textlines, ocr_prob_threshold)

    @staticmethod
    def _needs_standalone_48px_text_color(config: Config) -> bool:
        mode = normalize_text_color_mode(getattr(config.ocr, 'text_color_mode', TextColorMode.image))
        if mode != TextColorMode.ocr48px:
            return False
        if config.render.font_color_fg and config.render.font_color_bg:
            return False
        primary_native = config.ocr.ocr in NATIVE_COLOR_OCR_ENGINES
        secondary_native = (not config.ocr.use_hybrid_ocr) or (
            config.ocr.secondary_ocr in NATIVE_COLOR_OCR_ENGINES
        )
        return not (primary_native and secondary_native)

    async def _run_text_color(self, config: Config, ctx: Context):
        await asyncio.sleep(0)
        self._check_cancelled()

        if not ctx.textlines:
            return ctx.textlines

        forced_fg = config.render.font_color_fg
        forced_bg = config.render.font_color_bg
        if forced_fg and forced_bg:
            for textline in ctx.textlines:
                textline.fg_r, textline.fg_g, textline.fg_b = forced_fg
                textline.bg_r, textline.bg_g, textline.bg_b = forced_bg
            return ctx.textlines

        mode = normalize_text_color_mode(getattr(config.ocr, 'text_color_mode', TextColorMode.image))
        if mode == TextColorMode.ocr48px and any(
            not getattr(tl, '_has_native_color', False) for tl in ctx.textlines
        ):
            self._model_usage_timestamps[("text_color", TextColorMode.ocr48px)] = time.time()

        textlines = await dispatch_text_color(
            mode,
            ctx.img_rgb,
            ctx.textlines,
            device=self.device,
            mask_raw=getattr(ctx, 'mask_raw', None),
            bubble_mask=getattr(ctx, 'bubble_mask', None),
            skip_native_colored=(mode == TextColorMode.ocr48px),
            verbose=self.verbose,
        )

        if forced_fg or forced_bg:
            for textline in textlines:
                if forced_fg:
                    textline.fg_r, textline.fg_g, textline.fg_b = forced_fg
                if forced_bg:
                    textline.bg_r, textline.bg_g, textline.bg_b = forced_bg

        return textlines

    async def _run_textline_merge(self, config: Config, ctx: Context):
        current_time = time.time()
        self._model_usage_timestamps[("textline_merge", "textline_merge")] = current_time
        # Filter out languages to skip  
        if config.translator.skip_lang is not None:  
            skip_langs = [lang.strip().upper() for lang in config.translator.skip_lang.split(',')]
            filtered_textlines = []  
            for txtln in ctx.textlines:  
                try:  
                    cleaned_txt = clean_text_for_langid(txtln.text)
                    if cleaned_txt:
                        detected_lang, confidence = langid.classify(cleaned_txt)
                        source_language = ISO_639_1_TO_VALID_LANGUAGES.get(detected_lang, 'UNKNOWN')
                        if source_language != 'UNKNOWN':
                            source_language = source_language.upper()
                    else:
                        source_language = 'UNKNOWN'
                except Exception:  
                    source_language = 'UNKNOWN'  
    
                # Print detected source_language and whether it's in skip_langs  
                # logger.info(f'Detected source language: {source_language}, in skip_langs: {source_language in skip_langs}, text: "{txtln.text}"')  
    
                if source_language in skip_langs:  
                    logger.info(f'Filtered out: {txtln.text}')  
                    logger.info(f'Reason: Detected language {source_language} is in skip_langs')  
                    continue  # Skip this region  
                filtered_textlines.append(txtln)  
            ctx.textlines = filtered_textlines  
    
        merge_input_textlines = list(ctx.textlines)
        enable_model_assisted_merge = bool(getattr(config.ocr, 'merge_special_require_full_wrap', True))
        model_assisted_other_textlines = []
        if enable_model_assisted_merge:
            model_assisted_other_textlines = getattr(ctx, 'model_assisted_other_textlines', None) or []
            if model_assisted_other_textlines:
                logger.info(
                    f"Model-assisted merge uses auxiliary 'other' boxes only: "
                    f"ocr_textlines={len(merge_input_textlines)}, "
                    f"other_aux={len(model_assisted_other_textlines)}"
                )

        text_regions = await dispatch_textline_merge(
            merge_input_textlines,
            ctx.img_rgb.shape[1],
            ctx.img_rgb.shape[0],
            config,
            verbose=self.verbose,
            model_assisted_other_textlines=(
                model_assisted_other_textlines if enable_model_assisted_merge else None
            )
        )
        for region in text_regions:
            if not hasattr(region, "text_raw"):
                region.text_raw = region.text      # Save initial OCR results for downstream processing.

        # 应用合并后的面积过滤（基于合并后的大框）
        # 只过滤单个检测框的小区域，保留包含多个检测框的合并区域
        if config.detector.min_box_area_ratio > 0:
            img_h, img_w = ctx.img_rgb.shape[:2]
            img_total_pixels = img_h * img_w
            
            rearrange_plan = build_det_rearrange_plan(
                ctx.img_rgb,
                tgt_size=config.detector.detection_size,
                min_effective_short_side=config.detector.det_rearrange_min_effective_short_side,
            )
            require_rearrange = rearrange_plan is not None
            
            if require_rearrange:
                h = int(rearrange_plan['h'])
                w = int(rearrange_plan['w'])
                patch_size = int(rearrange_plan['patch_size'])
                asp_ratio = h / w
                
                # 限制面积过滤参考块的最大长宽比（不超过 3:1）。
                # 检测切片可以更高以占满模型长边，但过滤阈值不能因此过度放大。
                max_patch_aspect_ratio = 3.0
                patch_aspect_ratio = patch_size / w
                if patch_aspect_ratio > max_patch_aspect_ratio:
                    adjusted_ph = max_patch_aspect_ratio * w
                    tile_pixels = adjusted_ph * w
                    logger.info(f"Extreme image aspect ratio detected ({asp_ratio:.2f}); limiting area-filter reference aspect ratio: actual tile={patch_size}x{w} (ratio={patch_aspect_ratio:.2f}), reference tile={adjusted_ph:.0f}x{w} (ratio={max_patch_aspect_ratio:.2f}), area={tile_pixels:.0f} pixels")
                else:
                    tile_pixels = patch_size * w
                    logger.info(f"Extreme image aspect ratio detected ({asp_ratio:.2f}); using tile area ({patch_size}x{w}={tile_pixels} pixels) for filtering")
            else:
                tile_pixels = img_total_pixels  # 不切割，使用整图
            
            before_filter_count = len(text_regions)
            filtered_out_regions = []
            filtered_in_regions = []
            
            for region in text_regions:
                # 计算合并的检测框数量
                num_textlines = len(region.lines)
                
                # 如果包含多个检测框，说明是真正的文本区域，保留
                if num_textlines > 1:
                    filtered_in_regions.append(region)
                    continue
                
                # 只对单个检测框的区域进行面积过滤
                region_area = region.real_area
                # 使用切割块面积（如果有切割）或整图面积
                area_ratio = region_area / tile_pixels
                
                if region_area <= 16 or area_ratio <= config.detector.min_box_area_ratio:
                    filtered_out_regions.append((region, area_ratio, num_textlines, require_rearrange))
                else:
                    filtered_in_regions.append(region)
            
            text_regions = filtered_in_regions
            after_filter_count = len(text_regions)
            
            if filtered_out_regions:
                reference_desc = f'tile({patch_size}x{w})' if require_rearrange else f'full image({img_w}x{img_h})'
                filter_ratio = len(filtered_out_regions) / before_filter_count * 100 if before_filter_count > 0 else 0
                # Info级别：只显示摘要
                logger.info(f"Post-merge area filter: reference={reference_desc}, minimum area ratio={config.detector.min_box_area_ratio:.4f} ({config.detector.min_box_area_ratio*100:.2f}%), before={before_filter_count}, after={after_filter_count}, removed={len(filtered_out_regions)} ({filter_ratio:.1f}%, single-box regions only)")
                # Verbose模式：显示详细信息
                if self.verbose:
                    for idx, (region, ratio, num_lines, was_rearranged) in enumerate(filtered_out_regions):
                        # 获取框的宽高
                        x1, y1, x2, y2 = region.xyxy
                        width = x2 - x1
                        height = y2 - y1
                        logger.debug(f'  Removing single-box region [{idx+1}]: size={width:.0f}x{height:.0f}, area={region.real_area:.1f} pixels, ratio={ratio*100:.3f}%, text="{region.text[:20]}"')

        keep_lang = str(getattr(config.translator, 'keep_lang', 'none') or 'none').strip().upper()
        keep_lang_enabled = keep_lang not in _KEEP_LANG_NONE_VALUES
        keep_lang_filtered_count = 0

        new_text_regions = []
        for region in text_regions:
            # 跳过text为None的区域
            if region.text is None:
                logger.warning("Skipping region with text=None")
                continue
                
            # Remove leading spaces after pre-translation dictionary replacement                
            original_text = region.text  
            stripped_text = original_text.strip()  
            
            # Record removed leading characters  
            removed_start_chars = original_text[:len(original_text) - len(stripped_text)]  
            if removed_start_chars:  
                logger.info(f'Removed leading characters: "{removed_start_chars}" from "{original_text}"')  
            
            stripped_text = self._clean_unpaired_brackets(stripped_text)
              
            region.text = stripped_text.strip()

            if keep_lang_enabled and region.text:
                detected_keep_lang = _detect_region_keep_language(region.text, keep_lang=keep_lang)
                if not _keep_language_matches(detected_keep_lang, keep_lang):
                    keep_lang_filtered_count += 1
                    logger.info(f'Filtered out: {region.text}')
                    logger.info(
                        f'Reason: Detected source language {detected_keep_lang} '
                        f'does not match keep_lang={keep_lang}.'
                    )
                    continue

            # 过滤空文本、过短文本、无价值文本
            if not region.text \
                    or len(region.text) < config.ocr.min_text_length \
                    or not is_valuable_text(region.text) \
                    or (not config.translator.no_text_lang_skip and langcodes.tag_distance(region.source_lang, config.translator.target_lang) == 0):
                if region.text and region.text.strip():
                    logger.info(f'Filtered out: {region.text}')
                    if len(region.text) < config.ocr.min_text_length:
                        logger.info('Reason: Text length is less than the minimum required length.')
                    elif not is_valuable_text(region.text):
                        logger.info('Reason: Text is not considered valuable.')
                    elif langcodes.tag_distance(region.source_lang, config.translator.target_lang) == 0:
                        logger.info('Reason: Text language matches the target language and no_text_lang_skip is False.')
                elif not region.text:
                    logger.info('Filtered out: Empty text region')
            else:
                if config.render.font_color_fg or config.render.font_color_bg:
                    if config.render.font_color_bg:
                        region.adjust_bg_color = False
                new_text_regions.append(region)
        if keep_lang_enabled and keep_lang_filtered_count > 0:
            logger.info(
                f"Post-merge language filter: keep_lang={keep_lang}, removed {keep_lang_filtered_count} text regions"
            )
        text_regions = new_text_regions
        text_regions = sort_regions(
            text_regions,
            right_to_left=config.render.rtl,
            img=ctx.img_rgb,
            force_simple_sort=config.force_simple_sort,
            panels=getattr(ctx, 'detected_panels', None),
        )   
        
        
        
        return text_regions

    @staticmethod
    def _clean_unpaired_brackets(stripped_text: str) -> str:
        """Remove unpaired brackets and fix mismatched closing brackets."""
        bracket_pairs = {
            '(': ')', '（': '）', '[': ']', '【': '】', '{': '}', '〔': '〕', '〈': '〉', '「': '」',
            '"': '"', '＂': '＂', "'": "'", "“": "”", '《': '》', '『': '』', '〝': '〞', '﹁': '﹂', '﹃': '﹄',
            '⸂': '⸃', '⸄': '⸅', '⸉': '⸊', '⸌': '⸍', '⸜': '⸝', '⸠': '⸡', '‹': '›', '«': '»', '＜': '＞', '<': '>'
        }
        left_symbols = set(bracket_pairs.keys())
        right_symbols = set(bracket_pairs.values())
        if not (any(s in stripped_text for s in left_symbols) or any(s in stripped_text for s in right_symbols)):
            return stripped_text

        stack = []
        to_skip = []
        for i, char in enumerate(stripped_text):
            if char in left_symbols:
                stack.append((i, char))
            elif char in right_symbols:
                if stack:
                    stack.pop()
                else:
                    to_skip.append(i)
        for pos, _ in stack:
            to_skip.append(pos)

        has_removed_symbols = len(to_skip) > 0
        skip_set = set(to_skip)
        result_chars = []
        stack = []
        for i, char in enumerate(stripped_text):
            if i in skip_set:
                continue
            if char in left_symbols:
                stack.append(char)
                result_chars.append(char)
            elif char in right_symbols:
                if stack:
                    left_bracket = stack.pop()
                    expected_right = bracket_pairs.get(left_bracket)
                    if char != expected_right:
                        result_chars.append(expected_right)
                        logger.info(f'Fixed mismatched bracket: replaced "{char}" with "{expected_right}"')
                    else:
                        result_chars.append(char)
            else:
                result_chars.append(char)

        new_stripped_text = ''.join(result_chars)
        if has_removed_symbols:
            logger.info(f'Removed unpaired bracket from "{stripped_text}"')
        elif new_stripped_text != stripped_text:
            logger.info(f'Fixed brackets: "{stripped_text}" → "{new_stripped_text}"')
        return new_stripped_text

    def _filter_regions_by_min_area(
        self,
        config: Config,
        ctx: Context,
        text_regions: List[TextBlock],
    ) -> List[TextBlock]:
        """Apply single-box min_box_area_ratio filtering consistent with _run_textline_merge."""
        if not text_regions or config.detector.min_box_area_ratio <= 0:
            return text_regions

        img_h, img_w = ctx.img_rgb.shape[:2]
        img_total_pixels = img_h * img_w
        rearrange_plan = build_det_rearrange_plan(
            ctx.img_rgb,
            tgt_size=config.detector.detection_size,
            min_effective_short_side=config.detector.det_rearrange_min_effective_short_side,
        )
        if rearrange_plan is not None:
            w = int(rearrange_plan['w'])
            patch_size = int(rearrange_plan['patch_size'])
            max_patch_aspect_ratio = 3.0
            if (patch_size / w) > max_patch_aspect_ratio:
                tile_pixels = (max_patch_aspect_ratio * w) * w
            else:
                tile_pixels = patch_size * w
        else:
            tile_pixels = img_total_pixels

        if tile_pixels <= 0:
            return text_regions

        filtered: List[TextBlock] = []
        removed = 0
        for region in text_regions:
            if len(region.lines) > 1:
                filtered.append(region)
                continue
            region_area = region.real_area
            area_ratio = region_area / tile_pixels
            if region_area <= 16 or area_ratio <= config.detector.min_box_area_ratio:
                removed += 1
            else:
                filtered.append(region)

        if removed > 0:
            logger.info(
                f"[Detect Only] Post-merge area filter removed {removed}/{len(text_regions)} tiny single-box region(s)"
            )
        return filtered

    def _filter_textlines_by_bubble(
        self,
        config: Config,
        ctx: Context,
        textlines: List[Quadrilateral],
    ) -> List[Quadrilateral]:
        """Apply geometry/image-based bubble filters (use_model_bubble_filter / ignore_bubble) during detect_only."""
        if not textlines:
            return textlines
        ocr_cfg = getattr(config, 'ocr', None)
        if ocr_cfg is None:
            return textlines
        use_model_filter = bool(getattr(ocr_cfg, 'use_model_bubble_filter', False))
        ignore_bubble = float(getattr(ocr_cfg, 'ignore_bubble', 0.0) or 0.0)
        if not use_model_filter and not (0.0 < ignore_bubble <= 1.0):
            return textlines

        if use_model_filter and ctx.bubble_mask is None:
            self._prime_bubble_detection_cache(config, ctx)

        kept: List[Quadrilateral] = []
        removed = 0
        for textline in textlines:
            if should_ignore_bubble_region(
                ctx.img_rgb,
                textline,
                ocr_cfg,
                bubble_mask=ctx.bubble_mask,
                ignore_bubble=ignore_bubble,
                logger=logger,
            ):
                removed += 1
                continue
            kept.append(textline)

        if removed > 0:
            logger.info(
                f"[Detect Only] Bubble filter removed {removed}/{len(textlines)} non-bubble textline(s) "
                f"(ignore_bubble={ignore_bubble}, model_filter={use_model_filter})"
            )
        return kept

    async def _run_detect_only_preprocess(self, config: Config, ctx: Context) -> Context:
        """Run detection + textline merge only, clearing placeholder texts for manual box review."""
        logger.info("=== Detect Only Mode ===")
        logger.info("Pipeline: Detection → Textline Merge → Save JSON (skip OCR, translation, inpainting, rendering)")

        ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
        ctx.bubble_mask = None
        ctx.bubble_mask_failed = False
        ctx.bubble_seams = None

        if ctx.img_rgb is None or ctx.img_rgb.size == 0 or len(ctx.img_rgb.shape) < 2 or ctx.img_rgb.shape[0] == 0 or ctx.img_rgb.shape[1] == 0:
            err = RuntimeError("Failed to load image: img_rgb is empty or invalid")
            if not self.ignore_errors:
                raise err
            raise FileTranslationFailure("preprocessing", err) from err

        await self._report_progress('detection')
        try:
            ctx.textlines, ctx.mask_raw, _ = await self._run_detection(config, ctx)
        except Exception as e:
            logger.error(f"Error during detection:\n{traceback.format_exc()}")
            if not self.ignore_errors:
                raise
            raise FileTranslationFailure("detection", e) from e

        if ctx.textlines:
            ctx.textlines = self._filter_textlines_by_bubble(config, ctx, ctx.textlines)

        if not ctx.textlines:
            logger.info("[Detect Only] No textlines remaining after detection/bubble filter; saving empty region list.")
            ctx.text_regions = []
            ctx.mask = None
            ctx.detect_only_complete = True
            await self._report_progress('detect-only-complete', True)
            return ctx

        for textline in ctx.textlines:
            textline.text = "TEXT"

        fallback_line_spacing = 1.0
        fallback_letter_spacing = 1.0
        if hasattr(config, 'render'):
            if getattr(config.render, 'line_spacing', None) is not None:
                fallback_line_spacing = float(config.render.line_spacing)
            if getattr(config.render, 'letter_spacing', None) is not None:
                fallback_letter_spacing = float(config.render.letter_spacing)

        await self._report_progress('textline_merge')
        try:
            text_regions = await dispatch_textline_merge(
                ctx.textlines,
                ctx.img_rgb.shape[1],
                ctx.img_rgb.shape[0],
                config,
                verbose=self.verbose,
                model_assisted_other_textlines=(
                    getattr(ctx, 'model_assisted_other_textlines', None)
                    if bool(getattr(config.ocr, 'merge_special_require_full_wrap', True))
                    else None
                ),
            )
        except Exception:
            logger.error(f"[Detect Only] Error during textline merge:\n{traceback.format_exc()}")
            logger.warning("[Detect Only] Falling back to simple text_regions (1 textline = 1 region)")
            text_regions = []
            for textline in ctx.textlines:
                text_regions.append(
                    TextBlock(
                        lines=[textline.pts],
                        texts=["TEXT"],
                        font_size=int(textline.font_size) if hasattr(textline, 'font_size') else 20,
                        angle=0,
                        prob=textline.prob if hasattr(textline, 'prob') else 1.0,
                        fg_color=(0, 0, 0),
                        bg_color=(255, 255, 255),
                        line_spacing=fallback_line_spacing,
                        letter_spacing=fallback_letter_spacing,
                        is_block_box=bool(getattr(textline, 'is_block_box', False)),
                        estimated_line_count=getattr(textline, 'estimated_line_count', None),
                        detected_direction=getattr(textline, 'detected_direction', None),
                        det_label=getattr(textline, 'det_label', None),
                        sub_lines=(
                            [
                                np.asarray(sq.pts, dtype=np.float64).tolist()
                                for sq in (getattr(textline, 'sub_textlines', None) or [])
                                if getattr(sq, 'pts', None) is not None
                            ]
                            if len(getattr(textline, 'sub_textlines', None) or []) >= 2
                            else None
                        ),
                    )
                )

        text_regions = self._filter_regions_by_min_area(config, ctx, text_regions)
        if text_regions:
            text_regions = sort_regions(
                text_regions,
                right_to_left=config.render.rtl,
                img=ctx.img_rgb,
                force_simple_sort=config.force_simple_sort,
                panels=getattr(ctx, 'detected_panels', None),
            )

        for region in text_regions:
            region.texts = [""]
            region.text = ""
            region.text_raw = ""
            region.translation = ""
            region.translation_raw = ""
            region.translation_rich = None
            region.font_family = ""

        ctx.text_regions = text_regions
        ctx.mask = None
        ctx.detect_only_complete = True
        logger.info(f"[Detect Only] Completed: saved {len(text_regions)} region box(es)")
        await self._report_progress('detect-only-complete', True)
        return ctx

    @staticmethod
    def _parse_saved_upscale_ratio(raw_ratio: Any) -> float:
        """Parse JSON-stored upscale_ratio (number or mangajanai label) into a numeric scale."""
        if raw_ratio is None or isinstance(raw_ratio, bool):
            return 1.0
        if isinstance(raw_ratio, (int, float)):
            return float(raw_ratio) if raw_ratio > 0 else 1.0
        if isinstance(raw_ratio, str):
            text = raw_ratio.strip().lower()
            if not text or text in ("none", "不使用", "0"):
                return 1.0
            if "x2" in text:
                return 2.0
            if "x4" in text:
                return 4.0
            try:
                val = float(text.lstrip("x"))
                return val if val > 0 else 1.0
            except ValueError:
                return 1.0
        return 1.0

    @staticmethod
    def _parse_saved_rgb(raw_value: Any, fallback: Tuple[int, int, int]) -> Tuple[int, int, int]:
        if isinstance(raw_value, (list, tuple)) and len(raw_value) == 3:
            try:
                return (int(raw_value[0]), int(raw_value[1]), int(raw_value[2]))
            except (TypeError, ValueError):
                return fallback
        if isinstance(raw_value, str) and raw_value.startswith('#') and len(raw_value) == 7:
            try:
                return (int(raw_value[1:3], 16), int(raw_value[3:5], 16), int(raw_value[5:7], 16))
            except (TypeError, ValueError):
                return fallback
        return fallback

    @staticmethod
    def _match_ocr_results_to_box_specs(
        ocr_input: List[Quadrilateral],
        ocr_output: List[Quadrilateral],
    ) -> dict[int, List[Tuple[int, Quadrilateral]]]:
        """Group OCR/colored Quadrilateral results back to their originating saved region index."""
        grouped: dict[int, List[Tuple[int, Quadrilateral]]] = {}
        unmatched: List[Quadrilateral] = []

        for tl in ocr_output:
            owner_idx = getattr(tl, '_owner_region_idx', None)
            line_idx = int(getattr(tl, '_owner_line_idx', 0))
            if owner_idx is not None:
                grouped.setdefault(int(owner_idx), []).append((line_idx, tl))
            else:
                unmatched.append(tl)

        if unmatched and ocr_input:
            input_centers = [
                (
                    int(getattr(src, '_owner_region_idx', -1)),
                    int(getattr(src, '_owner_line_idx', 0)),
                    np.mean(np.asarray(src.pts, dtype=np.float64), axis=0),
                )
                for src in ocr_input
                if getattr(src, '_owner_region_idx', None) is not None
            ]
            for tl in unmatched:
                pts = np.asarray(tl.pts, dtype=np.float64)
                if pts.size == 0 or not input_centers:
                    continue
                center = np.mean(pts, axis=0)
                best_owner, best_line, _ = min(
                    input_centers,
                    key=lambda item: float(np.sum((item[2] - center) ** 2)),
                )
                if best_owner >= 0:
                    grouped.setdefault(best_owner, []).append((best_line, tl))

        for tl in ocr_input:
            if hasattr(tl, '_owner_region_idx'):
                delattr(tl, '_owner_region_idx')
            if hasattr(tl, '_owner_line_idx'):
                delattr(tl, '_owner_line_idx')
        for tl in ocr_output:
            if hasattr(tl, '_owner_region_idx'):
                delattr(tl, '_owner_region_idx')
            if hasattr(tl, '_owner_line_idx'):
                delattr(tl, '_owner_line_idx')

        for entries in grouped.values():
            entries.sort(key=lambda pair: pair[0])
        return grouped

    @staticmethod
    def _extract_saved_preset_translation(raw_region: dict) -> Tuple[str, str, Any, bool]:
        """从已保存的区域字典提取手动预设译文（兼容 translation 与 translation_rich）。"""
        if not isinstance(raw_region, dict):
            return "", "", None, False
        raw_rich = raw_region.get("translation_rich")
        preset_rich = None
        if is_rich_text_document(raw_rich):
            try:
                if has_content(raw_rich):
                    preset_rich = copy.deepcopy(raw_rich)
            except (TypeError, ValueError) as exc:
                logger.warning(
                    f"[Translate from Boxes] Ignoring invalid translation_rich: {exc}"
                )
        plain_val = str(raw_region.get("translation") or "").replace("\\n", "\n")
        if preset_rich is not None:
            preset_translation = (
                plain_val if plain_val.strip() else _translation_plain_text(preset_rich)
            )
        else:
            preset_translation = plain_val.strip()
        if not (preset_rich is not None or preset_translation):
            return "", "", None, False
        raw_val = str(raw_region.get("translation_raw") or "").replace("\\n", "\n")
        preset_translation_raw = raw_val if raw_val.strip() else preset_translation
        return preset_translation, preset_translation_raw, preset_rich, True

    @staticmethod
    def _is_preset_translated_region(region: Any) -> bool:
        """判断 TextBlock 是否携带手动预设译文（续翻时跳过重翻与自动后处理过滤）。"""
        if not getattr(region, '_preset_translation', False):
            return False
        if _translation_plain_text(getattr(region, 'translation', '')).strip():
            return True
        rich = getattr(region, 'translation_rich', None)
        if is_rich_text_document(rich):
            try:
                return has_content(rich)
            except (TypeError, ValueError):
                return False
        return False

    async def _run_translate_from_boxes_preprocess(self, config: Config, ctx: Context) -> Context:
        """Load reviewed boxes from JSON (skip detection), then run OCR, text color, and mask seeding."""
        logger.info("=== Translate from Existing Boxes Mode ===")
        logger.info("Pipeline: Load JSON Boxes → OCR → Text Color → Translation → Mask Refinement → Inpainting → Rendering")

        image_name = getattr(ctx, 'image_name', None) or getattr(ctx.input, 'name', None)
        payload = load_detected_boxes_payload(image_name)
        if payload is None:
            err = FileNotFoundError(
                f"Detected boxes JSON not found for {os.path.basename(image_name or '')}; "
                "please run 'Detect Only' first."
            )
            if not self.ignore_errors:
                raise err
            raise FileTranslationFailure("preprocessing", err) from err

        ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
        ctx.bubble_mask = None
        ctx.bubble_mask_failed = False
        ctx.bubble_seams = None
        ctx.detected_panels = payload.get("detect_panels")

        if ctx.img_rgb is None or ctx.img_rgb.size == 0 or len(ctx.img_rgb.shape) < 2 or ctx.img_rgb.shape[0] == 0 or ctx.img_rgb.shape[1] == 0:
            err = RuntimeError("Failed to load image: img_rgb is empty or invalid")
            if not self.ignore_errors:
                raise err
            raise FileTranslationFailure("preprocessing", err) from err

        img_h, img_w = ctx.img_rgb.shape[:2]
        raw_regions = payload.get("regions") or []
        base_mask_raw = payload.get("detect_mask_raw")
        from_detect_only = bool(payload.get("detect_only", False))
        ctx._from_detect_only_json = from_detect_only

        if not raw_regions:
            logger.info("[Translate from Boxes] Saved JSON has 0 boxes; skipping OCR/translation/rendering.")
            ctx.text_regions = []
            ctx.mask_raw = np.zeros((img_h, img_w), dtype=np.uint8)
            ctx.result = ctx.upscaled
            await self._report_progress('skip-no-regions', True)
            return await self._revert_upscale(config, ctx)

        cached_bubble = payload.get("detect_bubble_mask")
        if cached_bubble is not None and cached_bubble.size > 0:
            if cached_bubble.shape[:2] != (img_h, img_w):
                cached_bubble = cv2.resize(cached_bubble, (img_w, img_h), interpolation=cv2.INTER_NEAREST)
            ctx.bubble_mask = np.where(cached_bubble > 0, np.uint8(255), np.uint8(0))
            ctx.bubble_mask_failed = False
            logger.info(
                f"[Translate from Boxes] Reused cached bubble mask from JSON "
                f"(nonzero={int(np.count_nonzero(ctx.bubble_mask))})"
            )
        else:
            self._prime_bubble_detection_cache(config, ctx)

        # Align saved box coordinates if upscale settings changed between detect_only and resume.
        scale_x, scale_y = 1.0, 1.0
        ref_w, ref_h = None, None
        if base_mask_raw is not None and getattr(base_mask_raw, "ndim", 0) >= 2:
            ref_h, ref_w = int(base_mask_raw.shape[0]), int(base_mask_raw.shape[1])
        else:
            ow = payload.get("original_width")
            oh = payload.get("original_height")
            if isinstance(ow, (int, float)) and isinstance(oh, (int, float)) and ow > 0 and oh > 0:
                saved_ratio = self._parse_saved_upscale_ratio(payload.get("upscale_ratio"))
                ref_w = int(round(float(ow) * saved_ratio))
                ref_h = int(round(float(oh) * saved_ratio))
        if ref_w and ref_h and (abs(ref_w - img_w) > 2 or abs(ref_h - img_h) > 2):
            scale_x = float(img_w) / float(ref_w)
            scale_y = float(img_h) / float(ref_h)
            logger.warning(
                f"[Translate from Boxes] Image size ({img_w}x{img_h}) differs from saved JSON reference "
                f"({ref_w}x{ref_h}); rescaling box coordinates by ({scale_x:.3f}, {scale_y:.3f})."
            )
            if ctx.detected_panels:
                ctx.detected_panels = [
                    (
                        int(round(x1 * scale_x)),
                        int(round(y1 * scale_y)),
                        int(round(x2 * scale_x)),
                        int(round(y2 * scale_y)),
                    )
                    for x1, y1, x2, y2 in ctx.detected_panels
                ]

        box_specs: List[dict] = []
        ocr_textlines: List[Quadrilateral] = []
        for raw_region in raw_regions:
            if not isinstance(raw_region, dict):
                continue
            world_lines, is_custom_box = resolve_saved_region_world_lines(raw_region)
            if world_lines is None or len(world_lines) == 0:
                continue
            if scale_x != 1.0 or scale_y != 1.0:
                world_lines = world_lines.copy()
                world_lines[..., 0] *= scale_x
                world_lines[..., 1] *= scale_y

            preset_text = str(raw_region.get("text") or "").replace("\\n", "\n").strip()
            (
                preset_translation,
                preset_translation_raw,
                preset_translation_rich,
                has_preset_translation,
            ) = self._extract_saved_preset_translation(raw_region)
            spec_idx = len(box_specs)
            spec = {
                "raw": raw_region,
                "world_lines": world_lines,
                "is_custom_box": is_custom_box,
                "preset_text": preset_text,
                "preset_translation": preset_translation,
                "preset_translation_raw": preset_translation_raw,
                "preset_translation_rich": preset_translation_rich,
                "has_preset_translation": has_preset_translation,
            }
            box_specs.append(spec)

            if not preset_text and not has_preset_translation:
                prob = float(raw_region.get("prob", 1.0) or 1.0)
                raw_dir = raw_region.get("detected_direction") or raw_region.get("direction")
                assigned_dir = None
                if raw_dir in ("v", "vertical"):
                    assigned_dir = "v"
                elif raw_dir in ("h", "horizontal"):
                    assigned_dir = "h"
                saved_fs = float(raw_region.get("font_size") or -1)
                raw_is_block = bool(raw_region.get("is_block_box", False))
                is_block = bool(is_custom_box or raw_is_block)
                det_label = raw_region.get("det_label")
                saved_sub_lines = (
                    normalize_lines_array(raw_region.get("sub_lines"))
                    if (not is_custom_box and is_block and len(world_lines) == 1)
                    else None
                )

                for line_idx, poly in enumerate(world_lines):
                    pts_i = np.round(poly).astype(np.int64)
                    pts_i[:, 0] = np.clip(pts_i[:, 0], 0, max(img_w - 1, 0))
                    pts_i[:, 1] = np.clip(pts_i[:, 1], 0, max(img_h - 1, 0))
                    q = Quadrilateral(pts_i, "", prob)
                    if saved_fs > 0 and raw_is_block:
                        q.font_size = min(float(q.font_size), saved_fs * min(scale_x, scale_y))
                    if assigned_dir in ("h", "v"):
                        q.assigned_direction = assigned_dir
                        q.direction = assigned_dir
                    q.is_block_box = is_block
                    if isinstance(det_label, str) and det_label.strip():
                        q.det_label = det_label.strip().lower()
                    if saved_sub_lines is not None and len(saved_sub_lines) >= 2:
                        sub_quads = []
                        for sub_poly in saved_sub_lines:
                            sp = sub_poly.copy()
                            if scale_x != 1.0 or scale_y != 1.0:
                                sp[:, 0] *= scale_x
                                sp[:, 1] *= scale_y
                            sp_i = np.round(sp).astype(np.int64)
                            sp_i[:, 0] = np.clip(sp_i[:, 0], 0, max(img_w - 1, 0))
                            sp_i[:, 1] = np.clip(sp_i[:, 1], 0, max(img_h - 1, 0))
                            sq = Quadrilateral(sp_i, "", prob)
                            if assigned_dir in ("h", "v"):
                                sq.assigned_direction = assigned_dir
                                sq.direction = assigned_dir
                            sub_quads.append(sq)
                        if len(sub_quads) >= 2:
                            q.sub_textlines = sub_quads
                    q._owner_region_idx = spec_idx
                    q._owner_line_idx = line_idx
                    ocr_textlines.append(q)

        if not box_specs:
            logger.info("[Translate from Boxes] No valid boxes parsed from JSON; skipping.")
            ctx.text_regions = []
            ctx.mask_raw = np.zeros((img_h, img_w), dtype=np.uint8)
            ctx.result = ctx.upscaled
            await self._report_progress('skip-no-regions', True)
            return await self._revert_upscale(config, ctx)

        # Pass only the genuine detector stroke mask (never solid fallback blocks)
        # into text_color so pixel color estimation keeps has_mask=False on newly
        # drawn boxes and uses real strokes on original detected boxes.
        if base_mask_raw is not None and getattr(base_mask_raw, "size", 0) > 0:
            aligned_raw = np.asarray(base_mask_raw)
            if aligned_raw.ndim == 3:
                aligned_raw = aligned_raw[..., 0]
            if aligned_raw.shape[:2] != (img_h, img_w):
                aligned_raw = cv2.resize(aligned_raw, (img_w, img_h), interpolation=cv2.INTER_NEAREST)
            ctx.mask_raw = np.where(aligned_raw > 0, np.uint8(255), np.uint8(0))
        else:
            ctx.mask_raw = None

        grouped_ocr: dict[int, List[Tuple[int, Quadrilateral]]] = {}
        if ocr_textlines:
            ctx.textlines = ocr_textlines
            await self._report_progress('ocr')
            ctx._skip_ocr_bubble_filter = True
            try:
                ocr_results = await self._run_ocr(config, ctx)
            except Exception as e:
                logger.error(f"[Translate from Boxes] Error during OCR:\n{traceback.format_exc()}")
                if not self.ignore_errors:
                    raise
                raise FileTranslationFailure("ocr", e) from e
            finally:
                ctx._skip_ocr_bubble_filter = False

            ctx.textlines = ocr_results
            try:
                colored_results = await self._run_text_color(config, ctx)
            except Exception as e:
                logger.error(f"[Translate from Boxes] Error during text_color:\n{traceback.format_exc()}")
                if not self.ignore_errors:
                    raise
                raise FileTranslationFailure("text_color", e) from e

            grouped_ocr = self._match_ocr_results_to_box_specs(ocr_textlines, colored_results)

        default_global_font = (getattr(config.render, 'font_family', None) or self.font_family or '').strip()
        default_line_spacing = getattr(config.render, 'line_spacing', None)
        default_letter_spacing = getattr(config.render, 'letter_spacing', None)
        default_stroke_width = getattr(config.render, 'stroke_width', 0.07)

        keep_lang = str(getattr(config.translator, 'keep_lang', 'none') or 'none').strip().upper()
        keep_lang_enabled = keep_lang not in _KEEP_LANG_NONE_VALUES
        skip_langs = (
            [lang.strip().upper() for lang in config.translator.skip_lang.split(',')]
            if config.translator.skip_lang is not None
            else []
        )

        rebuilt_regions: List[TextBlock] = []
        for spec_idx, spec in enumerate(box_specs):
            raw = spec["raw"]
            world_lines = spec["world_lines"]
            is_custom_box = spec["is_custom_box"]
            preset_text = spec["preset_text"]
            preset_translation = spec["preset_translation"]
            preset_translation_raw = spec["preset_translation_raw"]
            preset_translation_rich = spec["preset_translation_rich"]
            has_preset_translation = spec["has_preset_translation"]

            if preset_text or has_preset_translation:
                texts = [preset_text]
                fg_color = self._parse_saved_rgb(
                    raw.get("font_color") or raw.get("fg_colors") or raw.get("fg_color"),
                    (0, 0, 0),
                )
                bg_color = self._parse_saved_rgb(
                    raw.get("bg_colors") or raw.get("bg_color") or raw.get("text_stroke_color"),
                    (255, 255, 255),
                )
                prob = float(raw.get("prob", 1.0) or 1.0)
                raw_fs = float(raw.get("font_size") or -1)
                raw_is_block = bool(raw.get("is_block_box", False))
                if raw_fs <= 0 or is_custom_box:
                    est_fs = float(np.mean([Quadrilateral(np.round(p).astype(np.int64), "", 1.0).font_size for p in world_lines]))
                    if raw_fs > 0 and raw_is_block:
                        est_fs = min(est_fs, raw_fs * min(scale_x, scale_y))
                    font_size = max(int(round(est_fs)), 12)
                else:
                    if scale_x != 1.0 or scale_y != 1.0:
                        font_size = max(int(round(raw_fs * min(scale_x, scale_y))), 12)
                    else:
                        font_size = int(round(raw_fs))
            else:
                entries = grouped_ocr.get(spec_idx) or []
                matched_tls = [tl for _, tl in entries if (getattr(tl, 'text', '') or '').strip()]
                if not matched_tls:
                    continue

                texts = [tl.text for tl in matched_tls]
                weights = [max(1.0, float(getattr(tl, 'area', 1.0))) for tl in matched_tls]
                w_sum = sum(weights)
                prob = float(sum(float(getattr(tl, 'prob', 1.0)) * w for tl, w in zip(matched_tls, weights)) / w_sum)
                fg_color = (
                    int(round(sum(int(getattr(tl, 'fg_r', 0)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                    int(round(sum(int(getattr(tl, 'fg_g', 0)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                    int(round(sum(int(getattr(tl, 'fg_b', 0)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                )
                bg_color = (
                    int(round(sum(int(getattr(tl, 'bg_r', 255)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                    int(round(sum(int(getattr(tl, 'bg_g', 255)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                    int(round(sum(int(getattr(tl, 'bg_b', 255)) * w for tl, w in zip(matched_tls, weights)) / w_sum)),
                )
                raw_fs = float(raw.get("font_size") or -1)
                raw_is_block = bool(raw.get("is_block_box", False))
                if raw_fs > 0 and not is_custom_box:
                    if scale_x != 1.0 or scale_y != 1.0:
                        font_size = max(int(round(raw_fs * min(scale_x, scale_y))), 12)
                    else:
                        font_size = int(round(raw_fs))
                else:
                    est_fs = float(np.mean([float(getattr(tl, 'font_size', 20)) for tl in matched_tls]))
                    if raw_fs > 0 and raw_is_block:
                        est_fs = min(est_fs, raw_fs * min(scale_x, scale_y))
                    font_size = max(int(round(est_fs)), 12)

            if config.render.font_color_fg:
                fg_color = tuple(config.render.font_color_fg)
            if config.render.font_color_bg:
                bg_color = tuple(config.render.font_color_bg)

            saved_font = str(raw.get("font_family") or "").strip()
            if saved_font == default_global_font and not has_preset_translation and (
                from_detect_only or not str(raw.get("translation") or "").strip()
            ):
                saved_font = ""

            saved_angle = float(raw.get("angle") or 0.0)
            saved_dir = raw.get("direction", "auto")
            if saved_dir == "vertical":
                saved_dir = "v"
            elif saved_dir == "horizontal":
                saved_dir = "h"
            if saved_dir not in ("h", "v", "auto"):
                saved_dir = "auto"

            saved_align = raw.get("alignment", "auto")
            if saved_align not in ("left", "center", "right", "auto"):
                saved_align = "auto"

            ls = raw.get("line_spacing")
            line_spacing = float(ls) if ls is not None else (float(default_line_spacing) if default_line_spacing is not None else 1.0)
            lts = raw.get("letter_spacing")
            letter_spacing = float(lts) if lts is not None else (float(default_letter_spacing) if default_letter_spacing is not None else 1.0)
            sw = raw.get("stroke_width", raw.get("default_stroke_width"))
            stroke_w = float(sw) if sw is not None else float(default_stroke_width)

            region = TextBlock(
                lines=world_lines,
                texts=texts,
                font_size=font_size,
                angle=saved_angle,
                translation=preset_translation if has_preset_translation else "",
                translation_raw=preset_translation_raw if has_preset_translation else "",
                translation_rich=copy.deepcopy(preset_translation_rich) if preset_translation_rich is not None else None,
                fg_color=fg_color,
                bg_color=bg_color,
                line_spacing=line_spacing,
                letter_spacing=letter_spacing,
                font_family=saved_font,
                direction=saved_dir,
                alignment=saved_align,
                default_stroke_width=stroke_w,
                target_lang=config.translator.target_lang,
                prob=prob,
                adjust_bg_color=not bool(config.render.font_color_bg),
                is_block_box=bool(is_custom_box or raw.get("is_block_box", False)),
                estimated_line_count=None if is_custom_box else raw.get("estimated_line_count"),
                detected_direction=raw.get("detected_direction"),
                det_label=raw.get("det_label"),
            )
            cleaned_text = (region.text or "").strip()
            if not preset_text and not has_preset_translation and cleaned_text:
                cleaned_text = self._clean_unpaired_brackets(cleaned_text).strip()
            region.text = cleaned_text
            region.text_raw = cleaned_text
            region._is_custom_box = is_custom_box
            if has_preset_translation:
                region._preset_translation = True

            if not region.text and not has_preset_translation:
                continue

            if region.is_block_box and len(world_lines) == 1:
                pts_arr = np.round(world_lines[0]).astype(np.int64)
                if pts_arr.shape == (4, 2):
                    raw_est = None if is_custom_box else raw.get("estimated_line_count")
                    proj_est = (
                        int(raw_est)
                        if isinstance(raw_est, (int, float))
                        and not isinstance(raw_est, bool)
                        and int(raw_est) >= 1
                        else 1
                    )
                    block_tl = Quadrilateral(pts_arr, region.text, prob)
                    if region.det_label:
                        block_tl.det_label = region.det_label
                    if region.detected_direction in ("h", "v"):
                        block_tl.detected_direction = region.detected_direction
                        block_tl.assigned_direction = region.detected_direction
                    elif saved_dir in ("h", "v"):
                        block_tl.assigned_direction = saved_dir
                    refined_lines, refined_fs = estimate_block_line_count_from_text_geometry(
                        block_tl, region, proj_est
                    )
                    region.estimated_line_count = int(refined_lines)
                    if refined_fs is not None and refined_fs > 0:
                        region.font_size = int(refined_fs)

            if not preset_text and not has_preset_translation:
                if skip_langs:
                    try:
                        cleaned_txt = clean_text_for_langid(region.text)
                        if cleaned_txt:
                            det_lang, _ = langid.classify(cleaned_txt)
                            src_lang = ISO_639_1_TO_VALID_LANGUAGES.get(det_lang, 'UNKNOWN')
                            if src_lang != 'UNKNOWN' and src_lang.upper() in skip_langs:
                                logger.info(f'[Translate from Boxes] Filtered skip_lang ({src_lang}): "{region.text}"')
                                continue
                    except Exception:
                        pass

                if keep_lang_enabled:
                    detected_keep_lang = _detect_region_keep_language(region.text, keep_lang=keep_lang)
                    if not _keep_language_matches(detected_keep_lang, keep_lang):
                        logger.info(
                            f'[Translate from Boxes] Filtered keep_lang ({detected_keep_lang} != {keep_lang}): "{region.text}"'
                        )
                        continue

                if (
                    len(region.text) < config.ocr.min_text_length
                    or not is_valuable_text(region.text)
                    or (
                        not config.translator.no_text_lang_skip
                        and langcodes.tag_distance(region.source_lang, config.translator.target_lang) == 0
                    )
                ):
                    logger.info(f'[Translate from Boxes] Filtered non-translatable text: "{region.text}"')
                    continue

            rebuilt_regions.append(region)

        if not rebuilt_regions:
            logger.info("[Translate from Boxes] No translatable text found in saved boxes.")
            ctx.text_regions = []
            ctx.result = ctx.upscaled
            await self._report_progress('skip-no-text', True)
            return await self._revert_upscale(config, ctx)

        ctx.text_regions = sort_regions(
            rebuilt_regions,
            right_to_left=config.render.rtl,
            img=ctx.img_rgb,
            force_simple_sort=config.force_simple_sort,
            panels=getattr(ctx, 'detected_panels', None),
        )
        self._apply_pre_dictionary_to_regions(ctx)
        # Rebuild final mask_raw seed strictly from surviving text_regions.
        ctx.mask_raw = ensure_mask_raw_covers_regions(base_mask_raw, (img_h, img_w), ctx.text_regions)
        ctx.mask = None
        logger.info(
            f"[Translate from Boxes] Prepared {len(ctx.text_regions)} region(s) from saved JSON "
            f"(skipped detection)"
        )
        return ctx

    def _prune_context_history(self):
        """
        Prune translation history to prevent memory leaks in large batch tasks.
        Keeps only the most recent pages needed for context.
        """
        # Minimum history to keep (context_size + buffer)
        # If context_size is 0, keep a small buffer (e.g., 5) just in case
        keep_size = max(self.context_size, 1) + 5
        
        if len(self.all_page_translations) > keep_size:
            # Remove oldest entries
            trim_count = len(self.all_page_translations) - keep_size
            self.all_page_translations = self.all_page_translations[trim_count:]
            if len(self._original_page_texts) >= trim_count:
                self._original_page_texts = self._original_page_texts[trim_count:]
            # Also clean up saved image contexts if they are too old (simple heuristic)
            if len(self._saved_image_contexts) > keep_size * 2:
                # Keep only the last N keys
                keys = list(self._saved_image_contexts.keys())
                keys_to_remove = keys[:-keep_size*2]
                for k in keys_to_remove:
                    del self._saved_image_contexts[k]

    @staticmethod
    def _get_context_region_count(region: Any) -> int:
        return resolve_effective_region_line_count(region)

    def _build_page_context_entries(self, ctx: Context) -> List[dict]:
        entries = []
        if not getattr(ctx, 'text_regions', None):
            return entries

        for region in ctx.text_regions:
            original_text = getattr(region, 'text', None)
            translated_text = getattr(region, 'translation', None)
            if original_text is None or not translated_text:
                continue

            entries.append({
                "text": original_text,
                "translation": translated_text,
                "original_region_count": self._get_context_region_count(region),
            })

        return entries

    def _normalize_context_page_entries(self, page: Any) -> List[dict]:
        """
        历史上下文页兼容两种结构：
        1. 旧结构：{original_text: translation}
        2. 新结构：[{"text": ..., "translation": ..., "original_region_count": ...}, ...]
        """
        normalized_entries: List[dict] = []

        if isinstance(page, dict):
            for original_text, translated_text in page.items():
                normalized_entries.append({
                    "text": original_text,
                    "translation": translated_text,
                })
            return normalized_entries

        if not isinstance(page, list):
            return normalized_entries

        for entry in page:
            if not isinstance(entry, dict):
                continue

            original_text = entry.get("text")
            translated_text = entry.get("translation")
            if original_text is None or translated_text is None:
                continue

            normalized_entry = {
                "text": original_text,
                "translation": translated_text,
            }

            region_count = entry.get("original_region_count")
            if isinstance(region_count, (int, float)):
                normalized_entry["original_region_count"] = max(int(region_count), 1)

            normalized_entries.append(normalized_entry)

        return normalized_entries

    def _page_has_context_entries(self, page: Any) -> bool:
        for entry in self._normalize_context_page_entries(page):
            original_text = str(entry.get("text") or "").strip()
            translated_text = str(entry.get("translation") or "").strip()
            if original_text and translated_text:
                return True
        return False

    def _build_prev_context(
        self,
        use_original_text=False,
        current_page_index=None,
        batch_index=None,
        batch_original_texts=None,
        include_new_terms=False,
    ):
        """
        跳过句子数为0的页面，取最近 context_size 个非空页面，构造成历史多轮对话：
        - user: 过去发送给 AI 的文本请求（不附带图片）
        - assistant: 过去 AI 返回的单行 JSON 结果

        最终返回 JSON 数组字符串；如果没有任何非空页面，返回空串。

        Args:
            use_original_text: 是否使用原文而不是译文作为上下文（当前未使用）
            current_page_index: 当前页面索引，用于确定上下文范围
            batch_index: 当前页面在批次中的索引（当前未使用）
            batch_original_texts: 当前批次的原文数据（当前未使用）
            include_new_terms: 开启自动术语提取时在历史 assistant JSON 中补充 new_terms 字段以对齐输出 schema
        """
        if self.context_size <= 0:
            return ""

        # 使用指定页面索引之前的页面作为上下文
        if current_page_index is not None:
            available_pages = self.all_page_translations[:current_page_index] if self.all_page_translations else []
        else:
            # 使用所有已完成的页面
            available_pages = self.all_page_translations or []

        if not available_pages:
            return ""

        # 筛选出有句子的页面
        non_empty_pages = [
            page for page in available_pages
            if self._page_has_context_entries(page)
        ]
        # 实际要用的页数
        pages_used = min(self.context_size, len(non_empty_pages))
        if pages_used == 0:
            return ""
        tail = non_empty_pages[-pages_used:]

        # 构造成历史 user / assistant 多轮消息
        history_turns = []
        for page in tail:
            page_entries = []
            for entry in self._normalize_context_page_entries(page):
                original_text = entry.get("text")
                translated_text = entry.get("translation")
                original_clean = (original_text or "").replace('\n', ' ').replace('\ufffd', '').strip()
                translated_clean = (translated_text or "").strip()
                if original_clean and translated_clean:
                    page_entry = {
                        "text": original_clean,
                        "translation": translated_clean,
                    }
                    region_count = entry.get("original_region_count")
                    if isinstance(region_count, int) and region_count > 0:
                        page_entry["original_region_count"] = region_count
                    page_entries.append(page_entry)

            if not page_entries:
                continue

            input_data = [
                {
                    "id": index + 1,
                    "text": entry["text"],
                    **({"original_region_count": entry["original_region_count"]} if "original_region_count" in entry else {}),
                }
                for index, entry in enumerate(page_entries)
            ]
            output_data = {
                "translations": [
                    {"id": index + 1, "translation": entry["translation"]}
                    for index, entry in enumerate(page_entries)
                ]
            }
            if include_new_terms:
                output_data["new_terms"] = []
            user_prompt = (
                "Please translate the following manga text regions:\n\n"
                "All texts to translate (JSON Array):\n"
                + json.dumps(input_data, ensure_ascii=False, separators=(',', ':'))
                + "\n\nCRITICAL: Provide translations in the exact same order as the input array. "
                + "Follow the OUTPUT FORMAT specified in the System Prompt."
            )
            assistant_response = json.dumps(output_data, ensure_ascii=False, separators=(',', ':'))
            history_turns.append({
                "user": user_prompt,
                "assistant": assistant_response,
            })

        if not history_turns:
            return ""

        return json.dumps(history_turns, ensure_ascii=False, separators=(',', ':'))

    async def _load_and_prepare_prompts(self, config: Config, ctx: Context):
        """Loads custom HQ and line break prompts into the context object."""
        from .translators.prompt_loader import (
            load_custom_prompt,
            load_line_break_prompt,
        )
        
        # Load custom high-quality prompt from file if specified (supports .yaml/.json)
        ctx.custom_prompt_json = None
        if config.translator.high_quality_prompt_path:
            try:
                prompt_path = normalize_server_resource_path(config.translator.high_quality_prompt_path)
                if not os.path.isabs(prompt_path):
                    prompt_path = os.path.join(BASE_PATH, prompt_path)
                
                ctx.custom_prompt_json = load_custom_prompt(prompt_path)
                if ctx.custom_prompt_json:
                    logger.info(f"Successfully loaded custom HQ prompt from: {prompt_path}")
                    # Log the parsed content for user verification
                    from .translators.common import _flatten_prompt_data
                    _flatten_prompt_data(ctx.custom_prompt_json)
                    # logger.info(f"--- Parsed Custom Prompt Content ---\n{parsed_content}\n------------------------------------")
                else:
                    logger.warning(f"Custom HQ prompt file not found or invalid: {prompt_path}")
            except Exception as e:
                logger.error(f"Error loading custom HQ prompt: {e}")

        # Load AI line break prompt if enabled (supports .yaml/.json)
        ctx.line_break_prompt_json = None
        if config.render.disable_auto_wrap: # This is the "AI断句" switch
            try:
                dict_dir = os.path.join(BASE_PATH, 'dict')
                ctx.line_break_prompt_json = load_line_break_prompt(dict_dir)
                if ctx.line_break_prompt_json:
                    logger.info("AI line breaking is enabled. Loaded line break prompt.")
                else:
                    logger.warning("AI line breaking is enabled, but line break prompt file not found.")
            except Exception as e:
                logger.error(f"Failed to load line break prompt: {e}")
        return ctx

    async def _run_mask_refinement(self, config: Config, ctx: Context):
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()
        
        return await dispatch_mask_refinement(
            ctx.text_regions,
            ctx.img_rgb,
            ctx.mask_raw,
            method='fit_text',
            dilation_offset=config.mask_dilation_offset,
            verbose=self.verbose,
            kernel_size=self.kernel_size,
            use_model_bubble_repair_intersection=bool(getattr(config.ocr, 'use_model_bubble_repair_intersection', False)),
            limit_mask_dilation_to_bubble_mask=bool(getattr(config.ocr, 'limit_mask_dilation_to_bubble_mask', False)),
            debug_path_fn=self._result_path if self.verbose else None,
            bubble_mask=ctx.bubble_mask,
        )

    def _fallback_simple_mask_dilation(self, config: Config, ctx: Context):
        target_shape = ctx.img_rgb.shape[:2] if getattr(ctx, 'img_rgb', None) is not None else None
        fallback_kernel_size = getattr(
            config,
            'kernel_size',
            self.kernel_size if getattr(self, 'kernel_size', None) is not None else 3,
        )
        return dilate_mask_simple(
            getattr(ctx, 'mask_raw', None),
            dilation_offset=getattr(config, 'mask_dilation_offset', 0),
            kernel_size=fallback_kernel_size,
            target_shape=target_shape,
            apply_kernel=True,
        )

    async def _run_inpainting(self, config: Config, ctx: Context):
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()

        img_shape = tuple(ctx.img_rgb.shape[:2]) if getattr(ctx, 'img_rgb', None) is not None else None
        mask_shape = tuple(ctx.mask.shape[:2]) if getattr(ctx, 'mask', None) is not None else None
        logger.info(
            f"[Inpainting] inpainter={config.inpainter.inpainter}, precision={getattr(config.inpainter, 'inpainting_precision', 'n/a')}, inpainting_size={config.inpainter.inpainting_size}, image_shape={img_shape}, mask_shape={mask_shape}"
        )
        snapshot = self._get_cuda_memory_snapshot()
        if snapshot is not None:
            try:
                torch.cuda.reset_peak_memory_stats(snapshot['device'])
            except Exception:
                pass
            self._log_cuda_memory_snapshot("inpainting/before_dispatch", include_peak=False)
        
        # BT 式修复，两个独立开关：
        # solid_fill_pure_bubbles - 纯色气泡直接填背景色跳过模型
        # per_block_inpainting - 按优化蒙版连通块规划分镜内局部裁窗逐块修复
        img_for_inpaint = ctx.img_rgb
        mask_for_inpaint = ctx.mask
        is_non_model_inpainter = config.inpainter.inpainter in (
            Inpainter.original,
            Inpainter.none,
            Inpainter.blur,
        )
        solid_fill = (
            getattr(config.inpainter, 'solid_fill_pure_bubbles', False)
            and not is_non_model_inpainter
        )
        per_block = (
            getattr(config.inpainter, 'per_block_inpainting', False)
            and not is_non_model_inpainter
        )
        text_regions = getattr(ctx, 'text_regions', None) or []
        if (solid_fill and text_regions) or per_block:
            try:
                filled_img = ctx.img_rgb
                remaining_mask = ctx.mask
                if solid_fill and text_regions:
                    # 修复蒙版决定实际可填区域；膨胀后的 raw 蒙版仅用于从气泡中扣除文字、采样背景色。
                    mask_tight = getattr(ctx, 'mask_raw', None)
                    if mask_tight is not None:
                        if mask_tight.shape[:2] != ctx.mask.shape[:2]:
                            mask_tight = cv2.resize(mask_tight, ctx.mask.shape[:2][::-1],
                                                    interpolation=cv2.INTER_LINEAR)
                        # BT REFINEMASK_INPAINT 等效：笔画掩码外扩 2px，
                        # 盖住文字边缘抗锯齿像素，否则背景纯度采样会被灰边顶爆
                        mask_tight = cv2.dilate(
                            np.where(mask_tight >= 127, 255, 0).astype(np.uint8), None, iterations=2)
                        try:
                            self._prime_bubble_detection_cache(config, ctx)
                            bubble_mask = erode_bubble_mask(
                                ctx.bubble_mask,
                                erode_ratio=MODEL_BUBBLE_SHRINK_RATIO,
                            )
                        except Exception as bubble_exc:
                            logger.warning(f"[Inpainting] Bubble detection failed; skipping solid-color filling: {bubble_exc}")
                            bubble_mask = np.zeros(ctx.img_rgb.shape[:2], dtype=np.uint8)
                        filled_img, remaining_mask, filled_count = solid_fill_pure_bubbles(
                            ctx.img_rgb, ctx.mask, text_regions, mask_tight, bubble_mask,
                            config.ocr.model_bubble_overlap_threshold)
                        logger.info(
                            f"[Inpainting] Filled solid-color bubbles directly: {filled_count}/{len(text_regions)} text regions skipped the inpainting model")

                if per_block:
                    if remaining_mask is ctx.mask:
                        remaining_mask = ctx.mask.copy()

                    block_dispatch_time = 0.0
                    prev_block_shape = None

                    per_block_size_limit = int(config.inpainter.inpainting_size or 0)
                    if config.inpainter.inpainter in (
                        Inpainter.lama_large,
                        Inpainter.lama_mpe,
                        Inpainter.default,
                    ):
                        per_block_size_limit = (
                            min(per_block_size_limit, PER_BLOCK_CNN_MAX_SIDE)
                            if per_block_size_limit > 0
                            else PER_BLOCK_CNN_MAX_SIDE
                        )

                    async def _inpaint_block(crop, msk):
                        nonlocal block_dispatch_time, prev_block_shape
                        self._check_cancelled()
                        block_shape = tuple(crop.shape[:2]) if getattr(crop, 'ndim', 0) >= 2 else None
                        if prev_block_shape is not None and block_shape != prev_block_shape:
                            _clear_cuda_per_block_caches(self.device)
                        t0 = time.perf_counter()
                        try:
                            return await dispatch_inpainting(
                                config.inpainter.inpainter, crop, msk, config.inpainter,
                                per_block_size_limit or config.inpainter.inpainting_size,
                                self.device, self.verbose)
                        finally:
                            prev_block_shape = block_shape
                            block_dispatch_time += time.perf_counter() - t0

                    use_canvas_buckets = _should_use_per_block_canvas_buckets(self.device)
                    detected_panels = getattr(ctx, 'detected_panels', None)
                    try:
                        result, block_count = await inpaint_regions_per_block(
                            filled_img, remaining_mask, _inpaint_block, text_regions,
                            per_block_size_limit,
                            use_canvas_buckets=use_canvas_buckets,
                            panels=detected_panels)
                    finally:
                        if prev_block_shape is not None:
                            _clear_cuda_per_block_caches(self.device)
                    # dispatch 含按需下载/加载模型，首次调用会明显偏大，故不称 model time
                    logger.info(
                        f"[Inpainting] Per-block inpainting completed: {block_count} blocks, "
                        f"canvas_buckets={'on' if use_canvas_buckets else 'off'}, "
                        f"dispatch total {block_dispatch_time:.2f}s (incl. first model load)")
                    return result

                img_for_inpaint, mask_for_inpaint = filled_img, remaining_mask
                if not np.any(mask_for_inpaint):
                    logger.info("[Inpainting] Remaining mask is empty; skipping inpainting model")
                    return img_for_inpaint
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"BT-style inpainting failed; falling back to full-page inpainting: {e}")
                img_for_inpaint, mask_for_inpaint = ctx.img_rgb, ctx.mask

        current_time = time.time()
        self._model_usage_timestamps[("inpainting", config.inpainter.inpainter)] = current_time
        try:
            result = await dispatch_inpainting(
                config.inpainter.inpainter,
                img_for_inpaint,
                mask_for_inpaint,
                config.inpainter,
                config.inpainter.inpainting_size,
                self.device,
                self.verbose,
            )
            return result
        finally:
            self._log_cuda_memory_snapshot("inpainting/after_dispatch")

    def _should_skip_inpainting_for_ai_renderer(self, config: Config) -> bool:
        return config.render.renderer in (
            Renderer.openai_renderer,
            Renderer.gemini_renderer,
        )

    def _assign_default_region_fonts(self, config: Config, ctx: Context) -> None:
        """Assign main or outside-bubble fallback font to regions without an explicit font."""
        text_regions = getattr(ctx, 'text_regions', None)
        if not text_regions:
            return

        fallback_font_family = config.render.font_family or self.font_family or ''
        outside_font_family = (
            getattr(config.render, 'outside_bubble_font_family', None) or ''
        ).strip()

        bubble_mask = getattr(ctx, 'bubble_mask', None)
        img_rgb = getattr(ctx, 'img_rgb', None)
        can_use_outside_font = (
            bool(outside_font_family)
            and not getattr(ctx, 'editor_export', False)
            and not bool(getattr(ctx, 'bubble_mask_failed', False))
            and bubble_mask is not None
            and getattr(bubble_mask, 'ndim', 0) >= 2
            and bubble_mask.shape[0] > 0
            and bubble_mask.shape[1] > 0
            and (
                img_rgb is None
                or getattr(img_rgb, 'ndim', 0) < 2
                or bubble_mask.shape[:2] == img_rgb.shape[:2]
            )
        )

        outside_assigned = 0
        for region in text_regions:
            if getattr(region, 'font_family', ''):
                continue
            if can_use_outside_font:
                overlap = calc_region_bubble_overlap_ratio(region, bubble_mask)
                if overlap < self._OUTSIDE_BUBBLE_FONT_OVERLAP_THRESHOLD:
                    region.font_family = outside_font_family
                    outside_assigned += 1
                    continue
            region.font_family = fallback_font_family

        if outside_assigned > 0:
            logger.info(
                f"[Rendering] Assigned outside-bubble font '{outside_font_family}' to "
                f"{outside_assigned}/{len(text_regions)} region(s)"
            )

    async def _run_text_rendering(
        self,
        config: Config,
        ctx: Context,
        skip_font_scaling: bool = False,
        skip_text_replacements: bool = False,
    ):
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()

        current_time = time.time()
        self._model_usage_timestamps[("rendering", config.render.renderer)] = current_time

        self._assign_default_region_fonts(config, ctx)

        render_base_img = (
            ctx.img_inpainted
            if getattr(ctx, 'editor_export', False)
            else (
                ctx.img_rgb
                if self._should_skip_inpainting_for_ai_renderer(config)
                else ctx.img_inpainted
            )
        )
        if render_base_img is None:
            raise RuntimeError("Rendering requires a final inpainted image")

        ctx.img_render_alpha = None
        if config.render.renderer == Renderer.none:
            output = render_base_img
        else:
            # Request debug image for balloon_fill mode when verbose
            need_debug_img = self.verbose and config.render.layout_mode == 'balloon_fill'
            render_alpha = None
            if getattr(ctx, 'img_alpha', None) is not None and render_base_img is not None:
                render_alpha = np.zeros(render_base_img.shape[:2], dtype=np.uint8)
            result = await dispatch_rendering(
                render_base_img,
                ctx.text_regions,
                config,
                ctx.img_rgb,
                return_debug_img=need_debug_img,
                skip_font_scaling=skip_font_scaling,
                skip_text_replacements=skip_text_replacements or bool(getattr(ctx, 'skip_text_replacements', False)),
                render_alpha=render_alpha,
                bubble_mask=ctx.bubble_mask,
                bubble_seams=getattr(ctx, 'bubble_seams', None),
            )
            
            # Handle debug image if returned
            if need_debug_img and isinstance(result, tuple):
                output, debug_img = result
                # Save balloon_fill debug image
                if debug_img is not None:
                    try:
                        debug_path = self._result_path('balloon_fill_boxes.png')
                        # debug_img 在 rendering 阶段已统一为 BGR，这里直接保存
                        imwrite_unicode(debug_path, debug_img, logger)
                        logger.info(f"📸 Balloon fill debug image saved: {debug_path}")
                    except Exception as e:
                        logger.error(f"Failed to save balloon_fill debug image: {e}")
                semantic_records = getattr(config, '_chinese_linebreak_debug_records', None)
                if isinstance(semantic_records, list) and semantic_records:
                    try:
                        semantic_debug_path = self._result_path('chinese_linebreak_debug.json')
                        semantic_debug_data = {
                            "version": 1,
                            "type": "chinese_linebreak_debug",
                            "records": semantic_records,
                        }
                        with open(semantic_debug_path, 'w', encoding='utf-8') as f:
                            json.dump(semantic_debug_data, f, ensure_ascii=False, indent=2)
                        logger.info(f"Chinese linebreak debug JSON saved: {semantic_debug_path}")
                    except Exception as e:
                        logger.error(f"Failed to save Chinese linebreak debug JSON: {e}")
                    finally:
                        config._chinese_linebreak_debug_records = None
                elif hasattr(config, '_chinese_linebreak_debug_records'):
                    config._chinese_linebreak_debug_records = None
            else:
                output = result

            if render_alpha is not None and np.any(render_alpha):
                ctx.img_render_alpha = render_alpha
        
        # ✅ 渲染完成后立即清理不再需要的图像数据
        if hasattr(ctx, 'img_rgb') and ctx.img_rgb is not None:
            del ctx.img_rgb
            ctx.img_rgb = None
        ctx.bubble_mask = None
        ctx.bubble_mask_failed = False
        ctx.bubble_seams = None
        if hasattr(ctx, 'img_inpainted') and ctx.img_inpainted is not None:
            del ctx.img_inpainted
            ctx.img_inpainted = None
        
        # 强制垃圾回收，释放内存
        import gc
        gc.collect()
        
        return output

    def _create_confidence_heatmap(self, mask: np.ndarray, vmin: float = 0.0, vmax: float = 1.0, equalize: bool = True) -> np.ndarray:
        """
        将灰度mask转换为带颜色条的置信度热力图
        
        Args:
            mask: 灰度mask数组 (0-255)
            vmin: 颜色映射的最小值 (0-1)，低于此值显示为最低颜色
            vmax: 颜色映射的最大值 (0-1)，高于此值显示为最高颜色
            equalize: 是否应用直方图均衡化增强对比度
        
        Returns:
            带颜色条的BGR图像
        """
        # 如果是多通道图像，转换为单通道
        if len(mask.shape) == 3:
            mask = cv2.cvtColor(mask, cv2.COLOR_BGR2GRAY)
        
        # 直方图均衡化增强对比度
        if equalize:
            mask = cv2.equalizeHist(mask)
        
        # 归一化mask到0-1范围
        if mask.max() > 0:
            mask_normalized = mask.astype(np.float32) / 255.0
        else:
            mask_normalized = mask.astype(np.float32)
        
        # 调整映射范围：将[vmin, vmax]映射到[0, 1]
        if vmin != 0.0 or vmax != 1.0:
            mask_normalized = np.clip((mask_normalized - vmin) / (vmax - vmin), 0, 1)
        
        # 应用颜色映射（使用jet colormap）
        colormap = matplotlib.colormaps['jet']
        colored_mask = colormap(mask_normalized)
        
        # 转换为BGR格式 (matplotlib返回RGBA)
        colored_mask_bgr = (colored_mask[:, :, :3] * 255).astype(np.uint8)
        colored_mask_bgr = cv2.cvtColor(colored_mask_bgr, cv2.COLOR_RGB2BGR)
        
        # 创建带颜色条的图像
        h, w = mask.shape
        # 创建颜色条 (宽度为图像宽度的10%，最小50像素)
        colorbar_width = max(50, int(w * 0.1))
        colorbar_height = h
        
        # 生成颜色条
        colorbar = np.linspace(1, 0, colorbar_height).reshape(-1, 1)
        colorbar = np.tile(colorbar, (1, colorbar_width))
        colored_colorbar = colormap(colorbar)
        colored_colorbar_bgr = (colored_colorbar[:, :, :3] * 255).astype(np.uint8)
        colored_colorbar_bgr = cv2.cvtColor(colored_colorbar_bgr, cv2.COLOR_RGB2BGR)
        
        # 创建带文字标注的颜色条
        # 添加白色边框和文字背景
        colorbar_with_labels = np.ones((colorbar_height, colorbar_width + 100, 3), dtype=np.uint8) * 255
        colorbar_with_labels[:, :colorbar_width] = colored_colorbar_bgr
        
        # 添加刻度和文字
        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = 0.5
        font_thickness = 1
        num_ticks = 11  # 显示11个刻度
        
        for i in range(num_ticks):
            # 映射到实际值范围 [vmax, vmin]
            normalized_value = 1.0 - i / (num_ticks - 1)  # 从1.0到0.0
            actual_value = vmin + normalized_value * (vmax - vmin)  # 映射到[vmin, vmax]
            y_pos = int(i * (colorbar_height - 1) / (num_ticks - 1))
            
            # 绘制刻度线
            cv2.line(colorbar_with_labels, 
                    (colorbar_width, y_pos), 
                    (colorbar_width + 10, y_pos), 
                    (0, 0, 0), 1)
            
            # 绘制文字
            text = f'{actual_value:.2f}'
            text_size = cv2.getTextSize(text, font, font_scale, font_thickness)[0]
            text_y = y_pos + text_size[1] // 2
            cv2.putText(colorbar_with_labels, text, 
                       (colorbar_width + 15, text_y), 
                       font, font_scale, (0, 0, 0), font_thickness)
        
        # 添加标题
        title = 'Confidence'
        title_size = cv2.getTextSize(title, font, font_scale, font_thickness)[0]
        title_x = colorbar_width + (100 - title_size[0]) // 2
        cv2.putText(colorbar_with_labels, title, 
                   (title_x, 20), 
                   font, font_scale, (0, 0, 0), font_thickness)
        
        # 拼接原图和颜色条
        result_image = np.hstack([colored_mask_bgr, colorbar_with_labels])
        
        return result_image

    def _result_path(self, path: str) -> str:
        """
        Returns path to result folder where intermediate images are saved when using verbose flag
        or web mode input/result images are cached.
        """
        # 只有在verbose模式下才使用图片级子文件夹
        if self.verbose:
            image_subfolder = self._get_image_subfolder()
            if image_subfolder:
                if self.result_sub_folder:
                    result_path = os.path.join(BASE_PATH, 'result', self.result_sub_folder, image_subfolder, path)
                else:
                    result_path = os.path.join(BASE_PATH, 'result', image_subfolder, path)
                # 确保目录存在
                os.makedirs(os.path.dirname(result_path), exist_ok=True)
                return result_path
        
        # 在server/web模式下（result_sub_folder为空）且为非verbose模式时
        # 需要创建一个子文件夹来保存final.png
        if not self.result_sub_folder:
            # When no subfolder is specified (like in desktop-ui mode),
            # the 'path' parameter is expected to be an absolute path to the output file.
            # Therefore, we don't join it with BASE_PATH.
            base_dir = os.path.join(BASE_PATH, 'result')
            result_path = os.path.join(base_dir, path)
        else:
            result_path = os.path.join(BASE_PATH, 'result', self.result_sub_folder, path)
        
        # 确保目录存在
        dir_to_create = os.path.dirname(result_path)
        if dir_to_create:
            os.makedirs(dir_to_create, exist_ok=True)
        return result_path

    def add_progress_hook(self, ph):
        self._progress_hooks.append(ph)

    def add_file_completed_hook(self, hook):
        """注册单张图片翻译完成回调。"""
        self._file_completed_hooks.append(hook)

    def _notify_file_completed(self, ctx: Context):
        """在单张图片成功完成处理或命中已有输出跳过时通知已注册的回调（幂等）。"""
        if ctx is None:
            return
        if getattr(ctx, 'translation_error', None):
            return
        if getattr(ctx, 'skip_reason', None) == 'missing_required_original_text':
            return
        if getattr(ctx, 'success', None) is False:
            return
        if not (getattr(ctx, 'success', False) or getattr(ctx, 'result', None) is not None):
            return
        if getattr(ctx, '_file_completed_notified', False):
            return
        ctx._file_completed_notified = True
        for hook in list(getattr(self, '_file_completed_hooks', ())):
            try:
                hook(ctx)
            except Exception as exc:
                logger.debug(f"File completed hook error (ignored): {exc}")
    
    def set_cancel_check_callback(self, callback):
        """设置取消检查回调函数"""
        self._cancel_check_callback = callback
    
    def _check_cancelled(self):
        """检查任务是否被取消"""
        if self._cancel_check_callback and self._cancel_check_callback():
            logger.warning("[Stage] Task cancelled")
            raise asyncio.CancelledError("Task cancelled")

    async def _report_progress(self, state: str, finished: bool = False):
        failed_offset, skipped_offset = getattr(self, '_batch_progress_offsets', (0, 0))
        if (failed_offset or skipped_offset) and isinstance(state, str) and state.startswith('batch:'):
            parts = state.split(':')
            try:
                if len(parts) >= 6:
                    parts[4] = str(int(parts[4]) + failed_offset)
                    parts[5] = str(int(parts[5]) + skipped_offset)
                    state = ':'.join(parts)
                elif len(parts) == 5:
                    parts[4] = str(int(parts[4]) + failed_offset)
                    if skipped_offset:
                        parts.append(str(skipped_offset))
                    state = ':'.join(parts)
                elif len(parts) == 4:
                    parts.extend([str(failed_offset), str(skipped_offset)])
                    state = ':'.join(parts)
            except ValueError:
                pass
        for ph in self._progress_hooks:
            await ph(state, finished)

    def _add_logger_hook(self):
        # TODO: Pass ctx to logger hook
        LOG_MESSAGES = {
            'upscaling': 'Running upscaling',
            'detection': 'Running text detection',
            'ocr': 'Running ocr',
            'mask-generation': 'Running mask refinement',
            'inpainting': 'Running inpainting',
            'translating': 'Running text translation',
            'rendering': 'Running rendering',
            'colorizing': 'Running colorization',
            'downscaling': 'Running downscaling',
        }
        LOG_MESSAGES_SKIP = {
            'skip-no-regions': 'No text regions! - Skipping',
            'skip-no-text': 'No text regions with text! - Skipping',
            'error-translating': 'Text translator returned empty queries',
            'cancelled': 'Image translation cancelled',
        }
        LOG_MESSAGES_ERROR = {
            # 'error-lang':           'Target language not supported by chosen translator',
        }

        async def ph(state, finished):
            if state in LOG_MESSAGES:
                logger.info(LOG_MESSAGES[state])
            elif state in LOG_MESSAGES_SKIP:
                logger.warning(LOG_MESSAGES_SKIP[state])
            elif state in LOG_MESSAGES_ERROR:
                logger.error(LOG_MESSAGES_ERROR[state])

        self.add_progress_hook(ph)

    async def translate_batch(self, images_with_configs: List[tuple], batch_size: int = None, image_names: List[str] = None, save_info: dict = None, global_offset: int = 0, global_total: int = None) -> List[Context]:
        """Translate a complete ordered input list and return processed and skipped results."""
        if len(images_with_configs) > 1:
            groups = split_items_by_context_group(images_with_configs, save_info)
            if len(groups) > 1:
                display_total = global_total if global_total is not None else global_offset + len(images_with_configs)
                prev_offsets = getattr(self, '_batch_progress_offsets', (0, 0))
                base_failed, base_skipped = prev_offsets
                offset, prior_failed, prior_skipped = global_offset, 0, 0
                all_results: List[Context] = []
                logger.info(f"[Context Group] Splitting {len(images_with_configs)} images into {len(groups)} isolated context groups")
                try:
                    for group_idx, (group_key, start, end) in enumerate(groups, start=1):
                        self._check_cancelled()
                        label = group_key[6:] if group_key.startswith('group:') else (os.path.basename(group_key) if group_key != '__default__' else group_key)
                        logger.info(f"[Context Group] Group {group_idx}/{len(groups)}: {label or group_key} ({end - start} images)")
                        self._batch_progress_offsets = (base_failed + prior_failed, base_skipped + prior_skipped)
                        group_results = await self.translate_batch(
                            images_with_configs[start:end],
                            batch_size=batch_size,
                            image_names=image_names[start:end] if image_names else None,
                            save_info=save_info,
                            global_offset=offset,
                            global_total=display_total,
                        )
                        all_results.extend(group_results)
                        offset += end - start
                        prior_failed += sum(
                            1 for c in group_results
                            if getattr(c, 'translation_error', None)
                            or (not getattr(c, 'skipped', False) and getattr(c, 'success', None) is False)
                        )
                        prior_skipped += sum(1 for c in group_results if getattr(c, 'skipped', False))
                finally:
                    self._batch_progress_offsets = prev_offsets
                return all_results

        if self.filter_text_enabled:
            from .utils.text_filter import load_filter_list
            load_filter_list(force_reload=True)

        source_items = [
            (image, self._apply_runtime_cli_overrides(config))
            for image, config in images_with_configs
        ]
        plan = plan_batch_inputs(self, source_items, save_info)
        images_with_configs = plan.pending_items
        skipped_count = plan.skipped_count
        self.all_page_translations.clear()
        self._original_page_texts.clear()
        self._clear_colorizer_history()
        display_total = global_total if global_total is not None else global_offset + len(source_items)
        processing_offset = global_offset + skipped_count
        self._prepare_resume_context(plan)

        if skipped_count:
            for skipped_ctx in plan.skipped_contexts:
                if getattr(skipped_ctx, 'skip_reason', None) == 'missing_required_original_text':
                    continue
                self._notify_file_completed(skipped_ctx)
            completed = min(processing_offset, display_total)
            await self._report_progress(
                f"batch:{completed}:{completed}:{display_total}:0:{skipped_count}"
            )
        if not images_with_configs:
            return plan.merge_results([])

        batch_size = batch_size or self.batch_size
        workflow = self.workflow_plan
        if workflow.local_json_export:
            contexts = await self._export_text_from_local_json(
                images_with_configs,
                global_offset=processing_offset,
                global_total=display_total,
                skipped_count=skipped_count,
            )
            return plan.merge_results(contexts)

        if self.load_text:
            preloaded_payloads = getattr(self, '_preloaded_load_text_payloads', None) or {}
            has_disk_load_text = False
            for img, _ in images_with_configs:
                img_path = None
                if hasattr(img, 'name') and img.name:
                    img_path = img.name
                elif isinstance(img, (str, os.PathLike)):
                    img_path = os.fspath(img)
                if img_path and img_path not in preloaded_payloads:
                    has_disk_load_text = True
                    break
            if has_disk_load_text:
                logger.info("Load text mode detected: Auto-importing translations from TXT to JSON...")
                self._preprocess_load_text_mode(images_with_configs)

        if self.replace_translation:
            logger.info("Replace translation mode detected: Will extract translations from translated images")
            contexts = await self._translate_batch_replace_translation(
                images_with_configs,
                save_info,
                processing_offset,
                display_total,
            )
            return plan.merge_results(contexts)

        is_template_save_mode = workflow.template_export_only
        has_incompatible_mode = not workflow.supports_concurrent
        effective_batch_concurrent = self.batch_concurrent and workflow.supports_concurrent

        is_hq_translator = False
        first_config = images_with_configs[0][1]
        if first_config and hasattr(first_config.translator, 'translator'):
            translator_type = first_config.translator.translator
            is_hq_translator = translator_type in [Translator.openai_hq, Translator.gemini_hq]
            if is_hq_translator and workflow.supports_hq_batch and not effective_batch_concurrent:
                logger.info(f"Detected high-quality translator {translator_type}; enabling high-quality translation mode")
                contexts = await self._translate_batch_high_quality(
                    images_with_configs,
                    save_info,
                    global_offset=processing_offset,
                    global_total=display_total,
                    batch_size=batch_size,
                    skipped_count=skipped_count,
                )
                return plan.merge_results(contexts)
            if is_hq_translator and not workflow.supports_hq_batch:
                logger.warning("Translation import/export or detect-only mode detected; skipping high-quality translation and using the standard pipeline.")

        if workflow.force_single_batch:
            mode_label = "Detect Only" if workflow.mode is WorkflowMode.DETECT_ONLY else "Template+SaveText"
            logger.info(f"{mode_label} mode detected. Using one-item backend batches.")
            batch_size = 1
        elif batch_size <= 1 and not effective_batch_concurrent:
            logger.debug('Batch size <= 1, using one-item backend batches')
            batch_size = 1

        if self.batch_concurrent and has_incompatible_mode:
            incompatible_modes = list(workflow.active_concurrent_block_labels)
            logger.info(f"⚠️  Concurrent pipeline disabled: current modes [{', '.join(incompatible_modes)}] do not support concurrent processing")

        if effective_batch_concurrent:
            mode_desc = "high-quality translation" if is_hq_translator else "standard translation"
            logger.info(
                f"🚀 Concurrent pipeline enabled ({mode_desc}): {len(images_with_configs)} images, translation batch size: {batch_size}"
            )
            from .utils.concurrent_pipeline import ConcurrentPipeline

            self._current_save_info = save_info
            pipeline = ConcurrentPipeline(self, batch_size)
            file_paths = [input_path(item) for item in images_with_configs]
            configs = [item[1] for item in images_with_configs]
            contexts = await pipeline.process_batch(
                file_paths,
                configs,
                progress_offset=processing_offset,
                progress_total=display_total,
                skipped_count=skipped_count,
            )
            self._prune_context_history()
            return plan.merge_results(contexts)

        logger.info(f'Starting batch translation: {len(images_with_configs)} images, batch size: {batch_size}')
        logger.info("[Stage] Batch translation task started")
        if self._detector_cleanup_task is None:
            self._detector_cleanup_task = asyncio.create_task(self._detector_cleanup_job())

        results = []

        async def report_completed_image_progress():
            if results:
                self._notify_file_completed(results[-1])
            if display_total <= 0:
                return
            completed = min(processing_offset + len(results), display_total)
            failed_count = sum(1 for ctx in results if getattr(ctx, 'translation_error', None))
            current_skipped = skipped_count + sum(1 for ctx in results if getattr(ctx, 'skipped', False))
            await self._report_progress(
                f"batch:{completed}:{completed}:{display_total}:{failed_count}:{current_skipped}"
            )

        batch_slices = slice_batch_indices(
            images_with_configs,
            batch_size,
            self._resume_context_pages,
            self._resume_context_order,
        )
        total_batches = len(batch_slices)

        # 分批处理所有图片
        for batch_num, (batch_start, batch_end) in enumerate(batch_slices, start=1):
            current_batch_images = []
            preprocessed_contexts = []
            translated_contexts = []
            
            try:
                await asyncio.sleep(0)  # 检查是否被取消
                self._check_cancelled()  # 检查取消标志

                current_batch_items = images_with_configs[batch_start:batch_end]
                if current_batch_items:
                    self._append_resume_context_before(input_path(current_batch_items[0]))

                # 计算全局图片编号（考虑前端分批加载的偏移量）
                global_batch_start = processing_offset + batch_start + 1
                global_batch_end = processing_offset + batch_end
                progress_state = f"batch:{global_batch_start}:{global_batch_end}:{display_total}:0:{skipped_count}"
                
                logger.info(f"Processing rolling batch {batch_num}/{total_batches} (images {global_batch_start}-{global_batch_end})")
                logger.info(f"[Stage] Processing batch {batch_num}/{total_batches}")

                current_batch_images, load_error_contexts = self._materialize_batch_inputs(current_batch_items)
                if load_error_contexts:
                    results.extend(load_error_contexts)
                    await report_completed_image_progress()
                if not current_batch_images:
                    await self._report_progress(progress_state)
                    continue

                # --- 阶段1: 预处理（检测、OCR、文本行合并） ---
                
                # 特殊情况：load_text模式（从JSON加载翻译）
                if self.load_text:
                    logger.info("Load text mode: Loading translations from JSON and skipping text detection/OCR/translation")
                    for i, (image, config) in enumerate(current_batch_images):
                        await asyncio.sleep(0)
                        self._check_cancelled()  # 检查取消标志
                        try:
                            self._set_image_context(config, image)
                            image_name = image.name if hasattr(image, 'name') else None
                            
                            # 直接处理 load_text 模式，不调用 translate() 避免无限循环
                            ctx = Context()
                            ctx.input = image
                            ctx.image_name = image_name
                            ctx.verbose = self.verbose
                            ctx.save_quality = self.save_quality
                            ctx.config = config
                            ctx.inpainted_regenerated = False

                            # 统一标志：注册过内存载荷 == 编辑器导出。
                            # 后端视为授权终稿，只做纯渲染（不回写 JSON、不做文本替换、
                            # 蒙版已精炼、修复图直接复用）。
                            preloaded_payload = self._preloaded_load_text_payloads.get(image_name) if image_name else None
                            ctx.editor_export = preloaded_payload is not None
                            editor_export_kind = (
                                preloaded_payload.get('editor_export_base_kind')
                                if preloaded_payload is not None
                                else None
                            )
                            if ctx.editor_export and editor_export_kind not in {
                                'source', 'paired', 'backend_inpaint'
                            }:
                                raise ValueError(
                                    f"Invalid editor export base kind: {editor_export_kind!r}"
                                )
                            
                            # 加载翻译数据
                            loaded_regions, loaded_mask, mask_is_refined, skip_font_scaling, skip_text_replacements, region_parse_failures = self._load_text_and_regions_from_file(image_name, config)
                            if loaded_regions is None:
                                json_path = os.path.splitext(image_name)[0] + '_translations.json' if image_name else 'unknown'
                                raise FileNotFoundError(f"Translation file not found or invalid: {json_path}")

                            # 如果regions是空列表，记录日志但继续处理（渲染原图）
                            if not loaded_regions:
                                logger.info(f"No text regions found in JSON for {os.path.basename(image_name)}, will render original image")

                            self._prepare_loaded_regions(loaded_regions, use_text_as_translation=True)

                            ctx.text_regions = loaded_regions
                            ctx.skip_font_scaling = skip_font_scaling
                            ctx.skip_text_replacements = skip_text_replacements
                            # 有区域解析失败时禁止回写 JSON，避免把丢失的区域覆盖进工程文件
                            ctx.load_text_parse_failures = region_parse_failures
                            
                            preloaded_inpainted_raw = preloaded_payload.get('inpainted_rgb') if preloaded_payload else None
                            # Strict editor export never consults an unverified historical sidecar.
                            existing_inpainted_path = None
                            if preloaded_payload is None and image_name:
                                existing_inpainted_path = find_inpainted_path(image_name)

                            # load_text 始终基于原图处理，不走上色/超分，也不把已有修复图塞进 img_colorized/upscaled
                            ctx.img_colorized = ctx.input
                            ctx.upscaled = ctx.input
                            
                            ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
                            ctx.bubble_mask = None
                            ctx.bubble_mask_failed = False
                            ctx.bubble_seams = None
                            
                            # 验证加载的图片
                            if ctx.img_rgb is None or ctx.img_rgb.size == 0:
                                logger.error("[Batch] Failed to load image: img_rgb is empty or invalid")
                                continue
                            
                            if len(ctx.img_rgb.shape) < 2 or ctx.img_rgb.shape[0] == 0 or ctx.img_rgb.shape[1] == 0:
                                logger.error(f"[Batch] Invalid loaded image dimensions: {ctx.img_rgb.shape}")
                                continue

                            import_yolo_labels = bool(getattr(config.detector, 'import_yolo_labels', False))
                            if loaded_mask is not None or not import_yolo_labels:
                                # load_text 不跑 OCR；skip_font_scaling（编辑器授权布局）恒用
                                # center_box 锚点，气泡蒙版不参与摆放，渲染侧也不消费气泡缓存。
                                # 只有自动布局（balloon_fill/气泡内居中）或仍需蒙版精炼且开启
                                # 气泡范围优化时才预热。
                                # 导入 YOLO 框且需要重新跑检测生成 mask 的场景，后续 _run_detection 会自行预热。
                                mask_refinement_will_run = not (loaded_mask is not None and mask_is_refined)
                                render_needs_bubble_cache = (
                                    not skip_font_scaling
                                    and (
                                        getattr(config.render, 'layout_mode', None) == 'balloon_fill'
                                        or bool(getattr(config.render, 'page_font_consistency', False))
                                        or bool(getattr(config.render, 'center_text_in_bubble', False))
                                        or bool(
                                            (
                                                getattr(config.render, 'outside_bubble_font_family', None)
                                                or ''
                                            ).strip()
                                        )
                                    )
                                )
                                needs_bubble_cache = render_needs_bubble_cache or (
                                    (
                                        bool(getattr(config.ocr, 'limit_mask_dilation_to_bubble_mask', False))
                                        or bool(getattr(config.ocr, 'use_model_bubble_repair_intersection', False))
                                    )
                                    and mask_refinement_will_run
                                )
                                if needs_bubble_cache:
                                    self._prime_bubble_detection_cache(config, ctx)

                            # 处理 mask
                            if editor_export_kind == 'source':
                                ctx.mask = np.zeros_like(ctx.img_rgb[:, :, 0])
                            elif loaded_mask is not None:
                                if mask_is_refined:
                                    ctx.mask = loaded_mask
                                else:
                                    ctx.mask_raw = loaded_mask
                            else:
                                if import_yolo_labels:
                                    try:
                                        mask_ctx = Context()
                                        # load_text uses the original image already; share its
                                        # array so the bubble mask stays with the same context.
                                        mask_ctx.img_rgb = ctx.img_rgb
                                        mask_ctx.bubble_mask = ctx.bubble_mask
                                        mask_ctx.bubble_seams = getattr(ctx, 'bubble_seams', None)
                                        mask_ctx.image_name = image_name
                                        _, generated_mask_raw, generated_mask = await self._run_detection(config, mask_ctx)
                                        ctx.bubble_mask = mask_ctx.bubble_mask
                                        ctx.bubble_seams = getattr(mask_ctx, 'bubble_seams', None)
                                        if generated_mask_raw is not None:
                                            ctx.mask_raw = generated_mask_raw
                                        if generated_mask is not None:
                                            ctx.mask = generated_mask
                                        if ctx.mask_raw is not None or ctx.mask is not None:
                                            logger.info("Load text mode: generated mask from detection because JSON has no mask")
                                    except Exception as e:
                                        logger.warning(f"Load text mode: detection-based mask generation failed, fallback to region mask ({e})")

                                if ctx.mask_raw is None and ctx.mask is None:
                                    mask = np.zeros_like(ctx.img_rgb[:, :, 0])
                                    polygons = [
                                        np.round(p).astype(np.int32).reshape((-1, 1, 2))
                                        for r in ctx.text_regions
                                        for p in r.lines
                                    ]
                                    if polygons:
                                        cv2.fillPoly(mask, polygons, 255)
                                    ctx.mask_raw = mask
                            
                            # load_text 模式下：无论是否超分，都强制对齐 mask 到当前图像尺寸，
                            # 避免 ONNX inpainting 因 image/mask 维度不一致而报错。
                            target_h, target_w = ctx.img_rgb.shape[:2]
                            for mask_attr in ('mask_raw', 'mask'):
                                mask_val = getattr(ctx, mask_attr, None)
                                if mask_val is None:
                                    continue

                                mask_arr = np.asarray(mask_val)
                                if mask_arr.ndim == 3:
                                    mask_arr = mask_arr[:, :, 0]
                                elif mask_arr.ndim != 2:
                                    squeezed = np.squeeze(mask_arr)
                                    if squeezed.ndim == 2:
                                        mask_arr = squeezed
                                    else:
                                        logger.warning(
                                            f"[load_text] {mask_attr} shape invalid ({mask_arr.shape}), fallback to zero mask {target_h}x{target_w}"
                                        )
                                        mask_arr = np.zeros((target_h, target_w), dtype=np.uint8)

                                if mask_arr.shape[0] != target_h or mask_arr.shape[1] != target_w:
                                    logger.warning(
                                        f"[load_text] Resizing {mask_attr} from {mask_arr.shape[:2]} to {(target_h, target_w)}"
                                    )
                                    mask_arr = cv2.resize(mask_arr, (target_w, target_h), interpolation=cv2.INTER_NEAREST)

                                if mask_arr.dtype != np.uint8:
                                    mask_arr = mask_arr.astype(np.uint8, copy=False)

                                setattr(ctx, mask_attr, mask_arr)

                            # 编辑器修复图对齐到工作图尺寸，供后续分支直接复用
                            preloaded_inpainted = self._align_preloaded_inpainted(preloaded_inpainted_raw, ctx.img_rgb)

                            # load_text 支持“仅修复”模式：即使没有文字区域，只要 JSON 里有可用蒙版，也执行修复。
                            if not ctx.text_regions:
                                mask_for_inpainting = ctx.mask if ctx.mask is not None else ctx.mask_raw
                                has_mask_for_inpainting = False
                                if mask_for_inpainting is not None:
                                    try:
                                        has_mask_for_inpainting = np.count_nonzero(mask_for_inpainting) > 0
                                    except Exception as mask_count_err:
                                        logger.warning(
                                            f"Load text mode: failed to inspect imported mask for {os.path.basename(image_name)} "
                                            f"({mask_count_err}), falling back to original image"
                                        )

                                if has_mask_for_inpainting:
                                    logger.info(
                                        f"No text regions found in JSON for {os.path.basename(image_name)}, "
                                        "using imported mask for inpaint-only output"
                                    )
                                    mask_injected_from_raw = ctx.mask is None
                                    if ctx.mask is None:
                                        ctx.mask = np.asarray(mask_for_inpainting, dtype=np.uint8)

                                    generated_inpainted_in_load_text = False
                                    if preloaded_inpainted is not None:
                                        ctx.img_inpainted = preloaded_inpainted
                                        logger.info("Load text mode: using editor-provided paired inpainted image for mask-only import.")
                                    elif editor_export_kind == 'paired':
                                        raise RuntimeError("Paired export is missing its in-memory inpainted image")
                                    elif existing_inpainted_path and loaded_mask is not None:
                                        try:
                                            existing_inpainted_image = open_pil_image(existing_inpainted_path, eager=False)
                                            existing_inpainted_rgb, _ = load_image(existing_inpainted_image)
                                            ctx.img_inpainted = existing_inpainted_rgb
                                            logger.info("Load text mode: Using existing inpainted image for mask-only import.")
                                        except Exception as existing_inpaint_err:
                                            logger.warning(
                                                f"Load text mode: failed to load existing inpainted image for mask-only import, "
                                                f"rerunning inpainting ({existing_inpaint_err})"
                                            )
                                            await self._report_progress('inpainting')
                                            ctx.img_inpainted = await self._run_inpainting(config, ctx)
                                            generated_inpainted_in_load_text = True
                                    else:
                                        await self._report_progress('inpainting')
                                        ctx.img_inpainted = await self._run_inpainting(config, ctx)
                                        generated_inpainted_in_load_text = True

                                    if ctx.img_inpainted is None:
                                        raise RuntimeError("Inpainting completed without an image")
                                    if editor_export_kind == 'backend_inpaint':
                                        if not generated_inpainted_in_load_text:
                                            raise RuntimeError("Backend inpaint export did not run inpainting")
                                        ctx.editor_export_generated_inpainted = np.array(
                                            ctx.img_inpainted, dtype=np.uint8, copy=True
                                        )
                                    ctx.inpainted_regenerated = generated_inpainted_in_load_text
                                    if (
                                        generated_inpainted_in_load_text
                                        and image_name
                                        and ctx.img_inpainted is not None
                                        and self.save_text
                                    ):
                                        self._save_inpainted_image(
                                            image_name,
                                            ctx.img_inpainted,
                                            mask=ctx.mask,
                                        )

                                    # 画笔/印章层合成（放在保存 inpainted 之后，避免涂层被烤进修复图文件）
                                    self._compose_render_overlays_on_inpainted(ctx)

                                    await self._report_progress('finished', True)
                                    ctx.result = dump_image(ctx.input, ctx.img_inpainted, ctx.img_alpha, mask=ctx.mask)
                                    if mask_injected_from_raw:
                                        ctx.mask = None
                                    ctx = await self._revert_upscale(config, ctx)
                                else:
                                    logger.info(
                                        f"No text regions or usable mask found in JSON for {os.path.basename(image_name)}, "
                                        "returning original image"
                                    )
                                    # 页面可能只有贴片/画笔层：先合成再返回，避免贴片被丢弃
                                    self._compose_render_overlays_on_inpainted(ctx)
                                    await self._report_progress('finished', True)
                                    ctx.result = ctx.upscaled  # 返回上采样后的原图
                                    ctx = await self._revert_upscale(config, ctx)
                            else:
                                # Mask refinement
                                if ctx.mask is None:
                                    await self._report_progress('mask-generation')
                                    ctx.mask = await self._run_mask_refinement(config, ctx)
                                
                                # Inpainting
                                generated_inpainted_in_load_text = False
                                if editor_export_kind == 'source':
                                    ctx.img_inpainted = ctx.img_rgb
                                elif preloaded_inpainted is not None:
                                    ctx.img_inpainted = preloaded_inpainted
                                    logger.info("Load text mode: using editor-provided paired inpainted image, skipping inpainting.")
                                elif editor_export_kind == 'paired':
                                    raise RuntimeError("Paired export is missing its in-memory inpainted image")
                                elif editor_export_kind == 'backend_inpaint':
                                    await self._report_progress('inpainting')
                                    ctx.img_inpainted = await self._run_inpainting(config, ctx)
                                    generated_inpainted_in_load_text = True
                                elif self._should_skip_inpainting_for_ai_renderer(config):
                                    logger.info("AI renderer selected: skipping inpainting outside strict editor export.")
                                    ctx.img_inpainted = ctx.img_rgb
                                elif existing_inpainted_path and loaded_mask is not None:
                                    try:
                                        existing_inpainted_image = open_pil_image(existing_inpainted_path, eager=False)
                                        existing_inpainted_rgb, _ = load_image(existing_inpainted_image)
                                        ctx.img_inpainted = existing_inpainted_rgb
                                        logger.info("Load text mode: Using existing inpainted image, skipping inpainting.")
                                    except Exception as existing_inpaint_err:
                                        logger.warning(
                                            f"Load text mode: failed to load existing inpainted image, rerunning inpainting ({existing_inpaint_err})"
                                        )
                                        await self._report_progress('inpainting')
                                        ctx.img_inpainted = await self._run_inpainting(config, ctx)
                                        generated_inpainted_in_load_text = True
                                else:
                                    await self._report_progress('inpainting')
                                    ctx.img_inpainted = await self._run_inpainting(config, ctx)
                                    generated_inpainted_in_load_text = True

                                if ctx.img_inpainted is None:
                                    raise RuntimeError("Inpainting completed without an image")
                                if editor_export_kind == 'backend_inpaint':
                                    if not generated_inpainted_in_load_text:
                                        raise RuntimeError("Backend inpaint export did not run inpainting")
                                    ctx.editor_export_generated_inpainted = np.array(
                                        ctx.img_inpainted, dtype=np.uint8, copy=True
                                    )

                                ctx.inpainted_regenerated = generated_inpainted_in_load_text
                                if (
                                    generated_inpainted_in_load_text
                                    and image_name
                                    and ctx.img_inpainted is not None
                                    and self.save_text
                                ):
                                    self._save_inpainted_image(
                                        image_name,
                                        ctx.img_inpainted,
                                        mask=ctx.mask,
                                    )

                                # 画笔/印章层合成（放在保存 inpainted 之后，避免涂层被烤进修复图文件）
                                self._compose_render_overlays_on_inpainted(ctx)

                                # Rendering - load_text按JSON中的skip_font_scaling控制：True=跳过字体缩放，False=执行字体缩放
                                await self._report_progress('rendering')
                                ctx.img_rendered = await self._run_text_rendering(
                                    config,
                                    ctx,
                                    skip_font_scaling=skip_font_scaling,
                                    skip_text_replacements=skip_text_replacements,
                                )
                                
                                await self._report_progress('finished', True)
                                ctx.result = dump_image(
                                    ctx.input,
                                    ctx.img_rendered,
                                    ctx.img_alpha,
                                    mask=ctx.mask,
                                    render_alpha=getattr(ctx, 'img_render_alpha', None),
                                )
                                ctx = await self._revert_upscale(config, ctx)

                            # load_text 的结果有时会复用输入图片（例如无文本区域时
                            # ctx.result = ctx.upscaled），或仍持有输入文件的惰性句柄。
                            # 后续内存清理会关闭输入图片，因此必须先生成完全独立的结果，
                            # 否则调用方在 translate() 返回后 copy/save 会报：
                            # ValueError: Operation on closed image
                            self._detach_context_result(ctx)

                            if save_info and ctx.result is not None:
                                try:
                                    self._save_and_cleanup_context(ctx, save_info, config, "LOAD_TEXT")
                                except Exception as save_err:
                                    logger.error(f"Error saving load_text result for {os.path.basename(ctx.image_name)}: {save_err}")

                            # load_text模式：渲染并保存输出图后回写JSON
                            # - 编辑器导出（editor_export=True）已自行持久化工程 JSON，跳过回写
                            # - skip_font_scaling=True 的定稿 JSON 只更新顶层元数据，避免有损覆写编辑器白框/透视字段
                            if (
                                hasattr(ctx, 'text_regions') and ctx.text_regions is not None
                                and hasattr(ctx, 'image_name') and ctx.image_name
                                and not getattr(ctx, 'editor_export', False)
                            ):
                                parse_failures = getattr(ctx, 'load_text_parse_failures', 0)
                                if parse_failures:
                                    # 保险丝：有区域解析失败时跳过覆盖回写，否则这些区域会
                                    # 连同原文、坐标从工程 JSON 中永久消失（无备份）。
                                    logger.error(
                                        f"{parse_failures} region(s) failed to parse for "
                                        f"{os.path.basename(ctx.image_name)}; skipped JSON write-back to protect the project file"
                                    )
                                elif getattr(ctx, 'skip_font_scaling', False) and not self.text_output_file:
                                    try:
                                        self._update_existing_json_metadata_after_load_text(ctx.image_name, ctx)
                                    except Exception as save_json_err:
                                        logger.error(f"Error updating JSON metadata in load_text mode for {os.path.basename(ctx.image_name)}: {save_json_err}")
                                else:
                                    try:
                                        self._save_text_to_file(ctx.image_name, ctx, config)
                                    except Exception as save_json_err:
                                        logger.error(f"Error updating JSON in load_text mode for {os.path.basename(ctx.image_name)}: {save_json_err}")

                            preprocessed_contexts.append((ctx, config))

                            # ✅ 每处理完一张图片后立即清理内存（保留result）
                            self._cleanup_context_memory(ctx, keep_result=True)
                            
                        except Exception as e:
                            logger.error(f"Error loading text for image {i+1} in batch: {e}")
                            ctx = Context()
                            ctx.input = image
                            ctx.text_regions = []
                            if hasattr(image, 'name'):
                                ctx.image_name = image.name
                            ctx.translation_error = str(e)
                            fallback_result = None
                            try:
                                fallback_result = image.copy()
                            except Exception as copy_error:
                                logger.warning(f"Failed to copy fallback image for load_text error: {copy_error}")
                                image_name = getattr(image, 'name', None)
                                if image_name:
                                    try:
                                        reopened_image = open_pil_image(image_name, eager=True)
                                        fallback_result = reopened_image.copy()
                                        reopened_image.close()
                                    except Exception as reopen_error:
                                        logger.warning(f"Failed to reopen fallback image for load_text error: {reopen_error}")
                            ctx.result = fallback_result
                            preprocessed_contexts.append((ctx, config))
                    
                    # load_text模式下已经完成了所有处理（包括渲染），直接保存并返回
                    for ctx, config in preprocessed_contexts:
                        if save_info and ctx.result:
                            try:
                                # 使用统一的保存和清理方法（包含PSD导出）
                                self._save_and_cleanup_context(ctx, save_info, config, "LOAD_TEXT")
                            except Exception as save_err:
                                logger.error(f"Error saving load_text result for {os.path.basename(ctx.image_name)}: {save_err}")
                        
                        results.append(ctx)
                        await report_completed_image_progress()
                    
                    # ✅ load_text模式：批次完成后清理批次数据（图片已在循环内清理）
                    # 注意：不能关闭仍被 ctx.result 引用的 image 对象
                    if current_batch_images:
                        # 收集所有仍被 result 引用的 image 对象
                        result_ids = {id(ctx.result) for ctx, _ in preprocessed_contexts if ctx.result is not None}
                        for i, (image, _) in enumerate(current_batch_images):
                            if id(image) in result_ids:
                                continue  # 该 image 仍被 ctx.result 引用，不能关闭
                            if hasattr(image, 'close'):
                                try:
                                    image.close()
                                except Exception:
                                    pass
                    
                    # 清空列表，防止 finally 中的 _cleanup_batch_memory 再次关闭这些 image
                    current_batch_images.clear()
                    preprocessed_contexts.clear()
                    
                    # load_text模式处理完成，继续下一批
                    continue

                if self.translate_json_only:
                    logger.info("Translate JSON only mode: Loading original text from JSON and skipping detection/OCR/rendering")
                    for i, (image, config) in enumerate(current_batch_images):
                        await asyncio.sleep(0)
                        self._check_cancelled()
                        try:
                            self._set_image_context(config, image)
                            image_name = image.name if hasattr(image, 'name') else None

                            ctx = Context()
                            ctx.input = image
                            ctx.image_name = image_name
                            ctx.verbose = self.verbose
                            ctx.save_quality = self.save_quality
                            ctx.config = config
                            ctx.from_lang = 'auto'

                            loaded_regions, loaded_mask, mask_is_refined, skip_font_scaling, _skip_text_replacements, region_parse_failures = self._load_text_and_regions_from_file(image_name, config)
                            if loaded_regions is None:
                                json_path = find_json_path(image_name) if image_name else None
                                if not json_path and image_name:
                                    json_path = get_json_path(image_name, create_dir=False)
                                raise FileNotFoundError(f"JSON translation data not found or invalid: {json_path}")

                            self._prepare_loaded_regions(loaded_regions, use_text_as_translation=False)
                            ctx.text_regions = loaded_regions
                            ctx.skip_font_scaling = skip_font_scaling
                            # 有区域解析失败时禁止回写 JSON，避免把丢失的区域覆盖进工程文件
                            ctx.load_text_parse_failures = region_parse_failures

                            if loaded_mask is not None:
                                if mask_is_refined:
                                    ctx.mask = loaded_mask
                                else:
                                    ctx.mask_raw = loaded_mask

                            self._apply_pre_dictionary_to_regions(ctx)
                            preprocessed_contexts.append((ctx, config))
                        except Exception as e:
                            logger.error(f"Error loading JSON translation data for image {i+1} in batch: {e}")
                            ctx = Context()
                            ctx.input = image
                            ctx.text_regions = []
                            if hasattr(image, 'name'):
                                ctx.image_name = image.name
                            ctx.translation_error = str(e)
                            preprocessed_contexts.append((ctx, config))

                    logger.info("[Stage] Original text loaded from JSON; starting translation")
                    try:
                        translated_contexts = await self._batch_translate_contexts(preprocessed_contexts, batch_size)
                    except Exception as e:
                        logger.error(f"Error during JSON-only batch translation stage: {e}")
                        raise

                    for ctx, config in translated_contexts:
                        if getattr(ctx, 'translation_error', None):
                            results.append(ctx)
                            await report_completed_image_progress()
                            continue

                        try:
                            parse_failures = getattr(ctx, 'load_text_parse_failures', 0)
                            if parse_failures:
                                # 保险丝：回写会以当前 regions 全量重建 JSON，解析失败的
                                # 区域会被永久删除，这里改为显式失败并保留原文件。
                                raise IOError(
                                    f"{parse_failures} region(s) failed to parse from JSON; "
                                    "skipped saving to protect the project file"
                                )
                            save_success = self._save_text_to_file(ctx.image_name, ctx, config)
                            if not save_success:
                                raise IOError(f"Failed to save JSON for {os.path.basename(ctx.image_name)}")
                            self._delete_original_txt_after_json_translation(ctx.image_name)
                            ctx.success = True
                            ctx.output_path = get_json_path(ctx.image_name, create_dir=False)
                        except Exception as save_err:
                            logger.error(f"Error saving translated JSON for {os.path.basename(ctx.image_name)}: {save_err}")
                            ctx = self._mark_context_failure(ctx, save_err, stage='saving')

                        results.append(ctx)
                        await report_completed_image_progress()
                        self._cleanup_context_memory(ctx, keep_result=True)

                    if current_batch_images:
                        for image, _ in current_batch_images:
                            if hasattr(image, 'close'):
                                try:
                                    image.close()
                                except Exception:
                                    pass

                    continue

                # 标准模式：执行检测、OCR等预处理
                logger.info("[Stage] Starting preprocessing (detection, OCR)")
                for i, (image, config) in enumerate(current_batch_images):
                    # 检查是否被取消
                    await asyncio.sleep(0)
                    self._check_cancelled()  # 检查取消标志
                    try:
                        self._set_image_context(config, image)
                        # ✅ 保存context以便渲染阶段复用，避免生成两个文件夹
                        from .utils.generic import get_image_md5
                        image_md5 = get_image_md5(image)
                        self._save_current_image_context(image_md5)
                        ctx = await self._translate_until_translation(image, config)
                        if hasattr(image, 'name'):
                            ctx.image_name = image.name
                        preprocessed_contexts.append((ctx, config))
                    except Exception as e:
                        logger.error(f"Error pre-processing image {i+1} in batch: {e}", exc_info=True)
                        ctx = self._build_stage_error_context(image, e, config, stage='preprocessing')
                        preprocessed_contexts.append((ctx, config))

                # --- 阶段2: 翻译 ---
                logger.info("[Stage] Preprocessing completed; starting translation")
                if workflow.skip_translation_and_render:
                    # 特殊情况：仅上色/仅超分/仅修复/仅检测模式，跳过翻译
                    logger.info(f"{workflow.spec.label_key} mode: Skipping translation and rendering stages.")
                    translated_contexts = preprocessed_contexts
                elif is_template_save_mode:
                    # 特殊情况：导出原文模式，跳过翻译
                    logger.info("Template+SaveText mode: Skipping translation, will export original text only.")
                    translated_contexts = preprocessed_contexts
                else:
                    # 标准翻译流程
                    try:
                        translated_contexts = await self._batch_translate_contexts(preprocessed_contexts, batch_size)
                    except Exception as e:
                        logger.error(f"Error during batch translation stage: {e}")
                        raise

                # --- 阶段3: 渲染和保存 ---
                # 特殊情况：仅检测模式（跳过修补/渲染，只保存检测框与掩码缓存到 JSON）
                if self.detect_only:
                    logger.info("Detect Only mode: Skipping rendering, saving detected boxes to JSON.")
                    for ctx, config in translated_contexts:
                        if getattr(ctx, 'translation_error', None):
                            results.append(ctx)
                            await report_completed_image_progress()
                            continue
                        try:
                            image_name = getattr(ctx, 'image_name', None)
                            if not image_name:
                                raise IOError("Missing image path for detect-only JSON save")
                            save_ok = self._save_text_to_file(image_name, ctx, config)
                            if not save_ok:
                                raise IOError(f"Failed to save detection JSON for {os.path.basename(image_name)}")
                            ctx.success = True
                            # 返回原图路径以便任务完成后直接在编辑器中打开进行人工修框
                            ctx.output_path = image_name
                        except Exception as save_err:
                            logger.error(
                                f"Error saving detection JSON for {os.path.basename(getattr(ctx, 'image_name', '') or '')}: {save_err}"
                            )
                            ctx = self._mark_context_failure(ctx, save_err, stage='saving')
                        results.append(ctx)
                        await report_completed_image_progress()
                        self._cleanup_context_memory(ctx, keep_result=False)

                    if current_batch_images:
                        for image, _ in current_batch_images:
                            if hasattr(image, 'close'):
                                try:
                                    image.close()
                                except Exception:
                                    pass

                    continue

                # 特殊情况：导出原文模式（跳过渲染，只保存JSON和导出原文）
                if is_template_save_mode:
                    logger.info("Template+SaveText mode: Skipping rendering, exporting original text only.")
                    for ctx, config in translated_contexts:
                        if getattr(ctx, 'translation_error', None):
                            results.append(ctx)
                            await report_completed_image_progress()
                            continue
                        await self._handle_template_and_save_text(ctx, config)
                        # ✅ 标记成功（导出原文完成）
                        ctx.success = True
                        results.append(ctx)
                        await report_completed_image_progress()
                        
                        # ✅ 每处理完一张图片后立即清理内存（保留result）
                        self._cleanup_context_memory(ctx, keep_result=True)
                    
                    # ✅ 批次完成后清理批次数据（图片已在循环内清理）
                    if current_batch_images:
                        for i, (image, _) in enumerate(current_batch_images):
                            if hasattr(image, 'close'):
                                try:
                                    image.close()
                                except Exception:
                                    pass
                    
                    continue  # 跳过渲染，继续下一批次
                
                # 特殊情况：生成并导出模式（跳过渲染）
                if self.generate_and_export:
                    logger.info("'Generate and Export' mode enabled. Skipping rendering.")
                    for ctx, config in translated_contexts:
                        if getattr(ctx, 'translation_error', None):
                            results.append(ctx)
                            await report_completed_image_progress()
                            continue
                        await self._handle_generate_and_export(ctx, config)
                        # ✅ 标记成功（导出翻译完成）
                        ctx.success = True
                        results.append(ctx)
                        await report_completed_image_progress()
                        
                        # ✅ 每处理完一张图片后立即清理内存（保留result）
                        self._cleanup_context_memory(ctx, keep_result=True)
                    
                    # ✅ 批次完成后清理批次数据（图片已在循环内清理）
                    if current_batch_images:
                        for i, (image, _) in enumerate(current_batch_images):
                            if hasattr(image, 'close'):
                                try:
                                    image.close()
                                except Exception:
                                    pass
                    
                    continue  # 跳过渲染，继续下一批次

                # 标准流程：渲染并保存
                logger.info("[Stage] Translation completed; starting rendering")
                for idx, (ctx, config) in enumerate(translated_contexts):
                    await asyncio.sleep(0)  # 检查是否被取消
                    self._check_cancelled()  # 检查取消标志
                    if getattr(ctx, 'translation_error', None):
                        results.append(ctx)
                        await report_completed_image_progress()
                        continue
                    try:
                        if hasattr(ctx, 'input'):
                            from .utils.generic import get_image_md5
                            image_md5 = get_image_md5(ctx.input)
                            if not self._restore_image_context(image_md5):
                                self._set_image_context(config, ctx.input)
                        
                        # Colorize/Upscale/Inpaint Only Mode: Skip rendering pipeline
                        if workflow.has_stage(PipelineStage.RENDER):
                            ctx = await self._complete_translation_pipeline(ctx, config)
                        if save_info and ctx.result:
                            try:
                                # 使用统一的保存和清理方法（包含PSD导出）
                                self._save_and_cleanup_context(ctx, save_info, config, "BATCH")
                            except Exception as save_err:
                                logger.error(f"Error saving standard batch result for {os.path.basename(ctx.image_name)}: {save_err}")

                        # 只在save_text或text_output_file启用、或从 detect_only/translate_from_boxes 续翻完成时保存JSON
                        if (
                            not getattr(ctx, 'skipped', False)
                            and (
                                self.save_text
                                or self.text_output_file
                                or getattr(ctx, '_from_detect_only_json', False)
                                or self.translate_from_boxes
                            )
                            and hasattr(ctx, 'text_regions')
                            and ctx.text_regions is not None
                            and hasattr(ctx, 'image_name')
                            and ctx.image_name
                        ):
                            # 使用循环变量中的config，而不是从ctx中获取
                            self._save_text_to_file(ctx.image_name, ctx, config)

                        results.append(ctx)
                        await report_completed_image_progress()

                        # ✅ 渲染完一张立即清理这张图片的中间数据（不等整个批次完成）
                        # （内部 gc 已按时间限流，无需再周期性强制回收）
                        self._cleanup_context_memory(ctx, keep_result=True)

                    except Exception as e:
                        logger.error(f"Error rendering image in batch: {e}", exc_info=True)
                        ctx = self._mark_context_failure(ctx, e, stage='rendering')
                        results.append(ctx)
                        await report_completed_image_progress()
            
            finally:
                # ✅ 批次完成后（无论成功还是失败）立即清理内存
                logger.debug(f"[Stage] Batch {batch_start//batch_size + 1} completed; cleaning up memory")
                self._cleanup_batch_memory(
                    current_batch_images=current_batch_images,
                    preprocessed_contexts=preprocessed_contexts,
                    translated_contexts=translated_contexts,
                    keep_results=True
                )
                logger.debug(f'[MEMORY] Batch {batch_start//batch_size + 1} cleanup completed')

        logger.info(f"Batch translation completed: processed {len(results)} images")
        return plan.merge_results(results)

    async def _translate_until_translation(self, image: Image.Image, config: Config) -> Context:
        """
        执行翻译之前的所有步骤（彩色化、上采样、检测、OCR、文本行合并）
        """
        
        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()
        
        ctx = Context()
        ctx.input = image
        if hasattr(image, 'name') and image.name:
            ctx.image_name = image.name
        ctx.result = None
        
        # 保存原始输入图片用于调试
        if self.verbose:
            try:
                input_img = np.array(image)
                if len(input_img.shape) == 3:  # 彩色图片，转换BGR顺序
                    input_img = cv2.cvtColor(input_img, cv2.COLOR_RGB2BGR)
                result_path = self._result_path('input.png')
                imwrite_unicode(result_path, input_img, logger)
            except Exception as e:
                logger.error(f"Error saving input.png debug image: {e}")
                logger.debug(f"Exception details: {traceback.format_exc()}")

        workflow = self.workflow_plan
        # preload and download models (not strictly necessary, remove to lazy load)
        if self.models_ttl == 0 and not self._models_loaded:
            logger.info('Loading models')
            
            # ✅ 检查停止标志
            await asyncio.sleep(0)
            self._check_cancelled()
            
            if config.upscale.upscale_ratio and workflow.has_stage(PipelineStage.UPSCALE):
                # 传递超分配置参数
                upscaler_kwargs = {}
                if config.upscale.upscaler == 'realcugan':
                    if config.upscale.realcugan_model:
                        upscaler_kwargs['model_name'] = config.upscale.realcugan_model
                    if config.upscale.tile_size is not None:
                        upscaler_kwargs['tile_size'] = config.upscale.tile_size
                elif config.upscale.upscaler == 'mangajanai':
                    # mangajanai 的 upscale_ratio 可以是字符串 (x2, x4, DAT2 x4) 或数字
                    ratio = config.upscale.upscale_ratio
                    if isinstance(ratio, str):
                        upscaler_kwargs['model_name'] = ratio
                    elif ratio == 2:
                        upscaler_kwargs['model_name'] = 'x2'
                    else:
                        upscaler_kwargs['model_name'] = 'x4'
                    if config.upscale.tile_size is not None:
                        upscaler_kwargs['tile_size'] = config.upscale.tile_size
                await prepare_upscaling(config.upscale.upscaler, **upscaler_kwargs)
            
            if workflow.has_stage(PipelineStage.DETECT):
                await prepare_detection(config.detector.detector)

            if workflow.has_stage(PipelineStage.OCR):
                await prepare_ocr(config.ocr.ocr, self.device)
            if workflow.has_stage(PipelineStage.TEXT_COLOR) and self._needs_standalone_48px_text_color(config):
                await prepare_text_color(TextColorMode.ocr48px, self.device)

            if workflow.has_stage(PipelineStage.INPAINT):
                await prepare_inpainting(config.inpainter.inpainter, self.device)

            if workflow.has_stage(PipelineStage.TRANSLATE):
                await prepare_translation(config.translator.translator_gen)
            
            if config.colorizer.colorizer != Colorizer.none and workflow.has_stage(PipelineStage.COLORIZE):
                await prepare_colorization(config.colorizer.colorizer)
            
            self._models_loaded = True  # 标记模型已加载

        # Start the background cleanup job once if not already started.
        if self._detector_cleanup_task is None:
            self._detector_cleanup_task = asyncio.create_task(self._detector_cleanup_job())

        # ✅ 检查停止标志
        await asyncio.sleep(0)
        self._check_cancelled()

        # -- Colorization
        if config.colorizer.colorizer != Colorizer.none:
            await self._report_progress('colorizing')
            try:
                ctx.img_colorized = await self._run_colorizer(config, ctx)
            except Exception as e:
                logger.error(f"Error during colorizing:\n{traceback.format_exc()}")  
                if not self.ignore_errors:  
                    raise  
                raise FileTranslationFailure("colorizing", e) from e
        else:
            ctx.img_colorized = ctx.input

        # --- Colorize Only Mode Check (for batch processing) ---
        if self.colorize_only:
            logger.info("Colorize Only mode (batch): Running colorization only, skipping detection, OCR, translation and rendering.")
            ctx.result = ctx.img_colorized
            ctx.text_regions = []  # Empty text regions
            self._save_editor_base_if_needed(ctx, config, ctx.img_colorized)
            await self._report_progress('colorize-only-complete', True)
            # 不在这里清理，让调用方在保存JSON后统一清理
            return ctx

        # -- Upscaling
        if config.upscale.upscale_ratio:
            # ✅ 检查停止标志
            await asyncio.sleep(0)
            self._check_cancelled()
            
            await self._report_progress('upscaling')
            try:
                ctx.upscaled = await self._run_upscaling(config, ctx)
            except Exception as e:
                logger.error(f"Error during upscaling:\n{traceback.format_exc()}")  
                if not self.ignore_errors:  
                    raise  
                raise FileTranslationFailure("upscaling", e) from e
        else:
            ctx.upscaled = ctx.img_colorized

        if (
            hasattr(ctx.input, 'name') and ctx.input.name and
            (config.colorizer.colorizer != Colorizer.none or config.upscale.upscale_ratio)
        ):
            self._save_editor_base_if_needed(ctx, config)

        # --- Upscale Only Mode Check (for batch processing) ---
        if self.upscale_only:
            logger.info("Upscale Only mode (batch): Running upscaling only, skipping detection, OCR, translation and rendering.")
            ctx.result = ctx.upscaled
            ctx.text_regions = []  # Empty text regions
            await self._report_progress('upscale-only-complete', True)
            # 不在这里清理，让调用方在保存JSON后统一清理
            return ctx

        # --- Detect Only Mode Check (for batch processing) ---
        if self.detect_only:
            return await self._run_detect_only_preprocess(config, ctx)

        # --- Translate from Existing Boxes Mode Check ---
        if self.translate_from_boxes:
            return await self._run_translate_from_boxes_preprocess(config, ctx)

        # --- Inpaint Only Mode Check (for batch processing) ---
        if self.inpaint_only:
            logger.info("=== Inpaint Only Mode ===")
            logger.info("Pipeline: Detection → Fill Text → Textline Merge → Mask Refinement → Inpainting")
            
            ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
            ctx.bubble_mask = None
            ctx.bubble_seams = None
            
            # 验证加载的图片
            if ctx.img_rgb is None or ctx.img_rgb.size == 0:
                logger.error("[Batch] Failed to load image: img_rgb is empty or invalid")
                raise Exception("Failed to load image: img_rgb is empty or invalid")
            
            if len(ctx.img_rgb.shape) < 2 or ctx.img_rgb.shape[0] == 0 or ctx.img_rgb.shape[1] == 0:
                logger.error(f"[Batch] Invalid loaded image dimensions: {ctx.img_rgb.shape}")
                raise Exception(f"Invalid loaded image dimensions: {ctx.img_rgb.shape}")
            
            # Step 1: 检测 - 获取textlines（检测框）和mask_raw（原始蒙版）
            await self._report_progress('detection')
            try:
                ctx.textlines, ctx.mask_raw, ctx.mask = await self._run_detection(config, ctx)
                logger.info(f"✓ Step 1 - Detection: Found {len(ctx.textlines) if ctx.textlines else 0} textlines")
                logger.info(f"  - mask_raw: {ctx.mask_raw.shape if ctx.mask_raw is not None else 'None'}")
                if ctx.mask_raw is not None:
                    logger.info(f"  - mask_raw non-zero pixels: {np.count_nonzero(ctx.mask_raw)}")
            except Exception as e:
                logger.error(f"Error during detection:\n{traceback.format_exc()}")
                if not self.ignore_errors:
                    raise
                raise FileTranslationFailure("detection", e) from e
            
            if not ctx.textlines or ctx.mask_raw is None:
                logger.warning("No textlines or mask_raw detected, skipping inpainting.")
                ctx.img_inpainted = ctx.img_rgb
                ctx.result = ctx.img_inpainted
                ctx.text_regions = []
                await self._report_progress('inpaint-only-complete', True)
                # 不在这里清理，让调用方在保存JSON后统一清理
                return ctx
            
            # Step 2: 填充文本 - 跳过OCR，为每个textline填充占位文本
            for textline in ctx.textlines:
                textline.text = "TEXT"
            logger.info(f"✓ Step 2 - Fill Text: Filled {len(ctx.textlines)} textlines with placeholder 'TEXT'")
            
            # Step 3: Textline Merge - 将textlines合并成text_regions（大框）
            try:
                ctx.text_regions = await dispatch_textline_merge(
                    ctx.textlines,
                    ctx.img_rgb.shape[1],
                    ctx.img_rgb.shape[0],
                    config,
                    verbose=self.verbose,
                    model_assisted_other_textlines=(
                        getattr(ctx, 'model_assisted_other_textlines', None)
                        if bool(getattr(config.ocr, 'merge_special_require_full_wrap', True))
                        else None
                    )
                )
                logger.info(f"✓ Step 3 - Textline Merge: Merged {len(ctx.textlines)} textlines into {len(ctx.text_regions)} text_regions")
            except Exception:
                logger.error(f"Error during textline merge:\n{traceback.format_exc()}")
                # 降级：为每个textline创建一个简单的TextBlock
                logger.warning("Falling back to simple text_regions (1 textline = 1 region)")
                ctx.text_regions = []
                fallback_line_spacing = 1.0
                fallback_letter_spacing = 1.0
                if hasattr(config, 'render'):
                    line_spacing_val = getattr(config.render, 'line_spacing', None)
                    if line_spacing_val is not None:
                        fallback_line_spacing = float(line_spacing_val)
                    letter_spacing_val = getattr(config.render, 'letter_spacing', None)
                    if letter_spacing_val is not None:
                        fallback_letter_spacing = float(letter_spacing_val)

                for textline in ctx.textlines:
                    region = TextBlock(
                        lines=[textline.pts],
                        texts=["TEXT"],
                        font_size=int(textline.font_size) if hasattr(textline, 'font_size') else 20,
                        angle=0,
                        prob=textline.prob if hasattr(textline, 'prob') else 1.0,
                        fg_color=(0, 0, 0),
                        bg_color=(255, 255, 255),
                        line_spacing=fallback_line_spacing,
                        letter_spacing=fallback_letter_spacing
                    )
                    ctx.text_regions.append(region)
                logger.info(f"Created {len(ctx.text_regions)} simple text_regions")
            
            if not ctx.text_regions:
                logger.warning("No text_regions created, skipping mask refinement and inpainting.")
                ctx.img_inpainted = ctx.img_rgb
                ctx.result = ctx.img_inpainted
                await self._report_progress('inpaint-only-complete', True)
                # 不在这里清理，让调用方在保存JSON后统一清理
                return ctx
            
            # Step 4: Mask Refinement - 使用text_regions和mask_raw优化蒙版
            skip_mask_refinement_for_imported_export = (
                getattr(ctx, 'used_imported_yolo_labels', False) and
                ((self.template and self.save_text) or self.generate_and_export)
            )
            if skip_mask_refinement_for_imported_export:
                logger.info("Import YOLO labels enabled in export mode: skipping mask refinement stage")
                ctx.mask = None
            else:
                await self._report_progress('mask-generation')
                try:
                    ctx.mask = await self._run_mask_refinement(config, ctx)
                    mask_pixels = np.count_nonzero(ctx.mask) if ctx.mask is not None else 0
                    logger.info(f"✓ Step 4 - Mask Refinement: Generated mask with {mask_pixels} non-zero pixels")
                except Exception:
                    logger.error(f"Error during mask refinement:\n{traceback.format_exc()}")
                    # 降级到简单膨胀
                    logger.warning("Falling back to simple mask dilation")
                    ctx.mask = self._fallback_simple_mask_dilation(config, ctx)
                    mask_pixels = np.count_nonzero(ctx.mask) if ctx.mask is not None else 0
                    logger.info(f"Simple dilated mask has {mask_pixels} non-zero pixels")
            
            # Step 5: Inpainting - 使用优化后的mask进行修复
            if self._should_skip_inpainting_for_ai_renderer(config):
                logger.info("AI renderer selected: skipping inpainting and using original work image as render base.")
                ctx.img_inpainted = ctx.img_rgb
            elif ctx.mask is None or np.count_nonzero(ctx.mask) == 0:
                logger.warning("Mask is empty! Skipping inpainting.")
                ctx.img_inpainted = ctx.img_rgb
            else:
                await self._report_progress('inpainting')
                try:
                    ctx.img_inpainted = await self._run_inpainting(config, ctx)
                    logger.info("✓ Step 5 - Inpainting: Completed successfully")
                except Exception as e:
                    logger.error(f"Error during inpainting:\n{traceback.format_exc()}")
                    if not self.ignore_errors:
                        raise
                    raise FileTranslationFailure("inpainting", e) from e
            
            # 设置结果 - 转换为PIL Image（保存函数需要PIL格式）
            from PIL import Image
            if isinstance(ctx.img_inpainted, np.ndarray):
                ctx.result = Image.fromarray(ctx.img_inpainted)
            else:
                ctx.result = ctx.img_inpainted
            
            ctx.text_regions = []

            # 设置标志，告诉_complete_translation_pipeline跳过处理
            ctx.inpaint_only_complete = True

            logger.info("=== Inpaint Only Mode Complete ===")
            await self._report_progress('inpaint-only-complete', True)
            # 不在这里清理，让调用方在保存JSON后统一清理
            return ctx

        ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
        ctx.bubble_mask = None
        ctx.bubble_mask_failed = False
        ctx.bubble_seams = None
        
        # 验证加载的图片
        if ctx.img_rgb is None or ctx.img_rgb.size == 0:
            logger.error("Failed to load image: img_rgb is empty or invalid")
            if not self.ignore_errors:
                raise Exception("Failed to load image: img_rgb is empty or invalid")
            raise FileTranslationFailure("preprocessing", RuntimeError("Failed to load image: img_rgb is empty or invalid"))
        
        if len(ctx.img_rgb.shape) < 2 or ctx.img_rgb.shape[0] == 0 or ctx.img_rgb.shape[1] == 0:
            logger.error(f"Invalid loaded image dimensions: {ctx.img_rgb.shape}")
            if not self.ignore_errors:
                raise Exception(f"Invalid loaded image dimensions: {ctx.img_rgb.shape}")
            raise FileTranslationFailure("preprocessing", RuntimeError(f"Invalid loaded image dimensions: {ctx.img_rgb.shape}"))

        # -- Detection
        await self._report_progress('detection')
        try:
            ctx.textlines, ctx.mask_raw, ctx.mask = await self._run_detection(config, ctx)
        except Exception as e:
            logger.error(f"Error during detection:\n{traceback.format_exc()}")  
            if not self.ignore_errors:  
                raise 
            raise FileTranslationFailure("detection", e) from e

        if self.verbose and ctx.mask_raw is not None:
            # 生成带置信度颜色映射和颜色条的热力图
            logger.info(f"Generating confidence heatmap for mask_raw (shape: {ctx.mask_raw.shape}, dtype: {ctx.mask_raw.dtype})")
            heatmap = self._create_confidence_heatmap(ctx.mask_raw, equalize=False)
            logger.info(f"Heatmap generated (shape: {heatmap.shape}), saving to mask_raw.png")
            imwrite_unicode(self._result_path('mask_raw.png'), heatmap, logger)

        if not ctx.textlines:
            await self._report_progress('skip-no-regions', True)
            ctx.result = ctx.upscaled
            ctx.text_regions = []  # 设置为空列表，以便保存空的JSON
            return await self._revert_upscale(config, ctx)

        if self.verbose:
            img_bbox_raw = np.copy(ctx.img_rgb)
            for txtln in ctx.textlines:
                det_label = getattr(txtln, 'det_label', None) or getattr(txtln, 'yolo_label', None)
                if isinstance(det_label, str) and det_label.strip().lower() == 'other':
                    continue
                cv2.polylines(img_bbox_raw, [txtln.pts], True, color=(255, 0, 0), thickness=2)
            imwrite_unicode(self._result_path('bboxes_unfiltered.png'), cv2.cvtColor(img_bbox_raw, cv2.COLOR_RGB2BGR), logger)
            # 仅在开启模型辅助合并时输出标签调试图，避免开关关闭时仍生成该文件。
            # 调试图优先使用检测原始全集（含 other），用于排查标签分流逻辑。
            if bool(getattr(config.ocr, 'merge_special_require_full_wrap', True)):
                labeled_debug_textlines = getattr(ctx, 'all_detected_textlines', None) or ctx.textlines
                self._save_labeled_textline_debug_image(
                    ctx.img_rgb,
                    labeled_debug_textlines,
                    'bboxes_unfiltered_labeled.png'
                )

        # -- OCR
        await self._report_progress('ocr')
        try:
            ctx.textlines = await self._run_ocr(config, ctx)
        except Exception as e:
            logger.error(f"Error during ocr:\n{traceback.format_exc()}")  
            if not self.ignore_errors:  
                raise 
            raise FileTranslationFailure("ocr", e) from e

        if not ctx.textlines:
            await self._report_progress('skip-no-text', True)
            ctx.result = ctx.upscaled
            ctx.text_regions = []  # 设置为空列表，以便保存空的JSON
            return await self._revert_upscale(config, ctx)

        # -- Text Color
        try:
            ctx.textlines = await self._run_text_color(config, ctx)
        except Exception as e:
            logger.error(f"Error during text_color:\n{traceback.format_exc()}")
            if not self.ignore_errors:
                raise
            raise FileTranslationFailure("text_color", e) from e

        # -- Textline merge
        await self._report_progress('textline_merge')
        try:
            ctx.text_regions = await self._run_textline_merge(config, ctx)
        except Exception as e:
            logger.error(f"Error during textline_merge:\n{traceback.format_exc()}")  
            if not self.ignore_errors:  
                raise 
            raise FileTranslationFailure("textline_merge", e) from e

        if self.verbose and ctx.text_regions:
            show_panels = not config.force_simple_sort  # 当不使用简单排序时显示panel
            bboxes = visualize_textblocks(
                cv2.cvtColor(ctx.img_rgb, cv2.COLOR_BGR2RGB),
                ctx.text_regions,
                show_panels=show_panels,
                img_rgb=ctx.img_rgb,
                right_to_left=config.render.rtl,
                panels=getattr(ctx, 'detected_panels', None),
            )
            imwrite_unicode(self._result_path('bboxes.png'), bboxes, logger)

        # Apply pre-dictionary after textline merge
        self._apply_pre_dictionary_to_regions(ctx)

        # 保存当前图片上下文到ctx中，用于并发翻译时的路径管理
        if self._current_image_context:
            ctx.image_context = self._current_image_context.copy()

        return ctx

    async def _batch_translate_contexts(self, contexts_with_configs: List[tuple], batch_size: int) -> List[tuple]:
        """
        批量处理翻译步骤，防止内存溢出
        """
        results = []
        total_contexts = len(contexts_with_configs)
        
        # 按批次处理，防止内存溢出
        for i in range(0, total_contexts, batch_size):
            await asyncio.sleep(0)  # 检查是否被取消
            self._check_cancelled()  # 检查取消标志
            batch = contexts_with_configs[i:i + batch_size]
            logger.info(f'Processing translation batch {i//batch_size + 1}/{(total_contexts + batch_size - 1)//batch_size}')
            
            # 收集当前批次的所有待翻译文本（已有手动预设译文的框直接保留，跳过重翻）
            all_texts = []
            batch_text_mapping = []  # 记录每个待翻译文本属于哪个 (ctx_idx, region_idx)
            pending_regions_by_ctx: List[List[Any]] = []
            
            for ctx_idx, (ctx, config) in enumerate(batch):
                pending_regions = []
                if ctx.text_regions:
                    for region_idx, region in enumerate(ctx.text_regions):
                        if self._is_preset_translated_region(region):
                            if not getattr(region, 'target_lang', None):
                                region.target_lang = config.translator.target_lang
                            continue
                        # 跳过 None 值，避免后续处理时出错
                        if region.text is not None:
                            all_texts.append(region.text)
                            batch_text_mapping.append((ctx_idx, region_idx))
                            pending_regions.append(region)
                pending_regions_by_ctx.append(pending_regions)
                
            if not all_texts:
                # 当前批次没有需要翻译的文本（如全部框均已手动预翻），仍记录上下文供后续页复用
                for ctx, _ in batch:
                    if ctx.text_regions:
                        page_entries = self._build_page_context_entries(ctx)
                        if page_entries:
                            self.all_page_translations.append(page_entries)
                self._prune_context_history()
                results.extend(batch)
                continue
                
            # 批量翻译
            merged_ctx = None
            try:
                await self._report_progress('translating')
                # 使用第一个配置进行翻译（假设批次内配置相同）
                sample_config = batch[0][1] if batch else None
                if sample_config:
                    # ✅ 合并当前批次所有图片的待翻译 text_regions（用于AI断句，与 all_texts 一一对应）
                    # 创建临时ctx，避免影响原始ctx
                    merged_ctx = Context()
                    merged_ctx.config = sample_config  # 复制配置
                    
                    all_regions = []
                    for pending_regions in pending_regions_by_ctx:
                        if pending_regions:
                            all_regions.extend(pending_regions)
                    merged_ctx.text_regions = all_regions
                    
                    # 复制第一个ctx的其他必要属性
                    first_ctx = batch[0][0]
                    if hasattr(first_ctx, 'from_lang'):
                        merged_ctx.from_lang = first_ctx.from_lang
                    
                    # ✅ 加载AI断句prompt和自定义HQ prompt
                    merged_ctx = await self._load_and_prepare_prompts(sample_config, merged_ctx)
                    
                    logger.debug(f"[Batch] Merged {len(all_regions)} text regions from {len(batch)} images for AI line breaking")
                    
                    # 支持批量翻译 - 传递合并后的上下文（仅用于AI断句）
                    batch_contexts = [ctx for ctx, config in batch]
                    
                    # History already contains every completed non-empty page before this batch.
                    page_index = len(self.all_page_translations)
                    
                    # 准备batch_original_texts（用于并发模式的上下文）
                    batch_original_texts = []
                    for pending_regions in pending_regions_by_ctx:
                        if pending_regions:
                            image_data = {
                                'original_texts': [region.text for region in pending_regions]
                            }
                            batch_original_texts.append(image_data)
                    
                    # ✅ 为HQ翻译器准备high_quality_batch_data（仅包含待翻译的 text_regions）
                    # 这是HQ翻译器进入高质量批量模式的必要条件，也是AI断句检查能正常工作的前提
                    if sample_config.translator.translator in [Translator.openai_hq, Translator.gemini_hq]:
                        hq_batch_data = []
                        global_text_index = 1  # 全局文本编号从1开始（与提示词中的编号一致）
                        for (ctx, _), pending_regions in zip(batch, pending_regions_by_ctx):
                            if pending_regions:
                                num_regions = len(pending_regions)
                                # 为当前图片生成全局连续的文本编号
                                text_order = list(range(global_text_index, global_text_index + num_regions))
                                global_text_index += num_regions
                                
                                upscaled_size = None
                                # 使用超分后的图片尺寸（如果有超分），否则使用上色后的图片尺寸
                                # 注意：需要处理 PIL Image 和 numpy array 两种情况
                                from PIL import Image as PILImage
                                if hasattr(ctx, 'upscaled') and ctx.upscaled is not None:
                                    if isinstance(ctx.upscaled, PILImage.Image):
                                        w, h = ctx.upscaled.size
                                        upscaled_size = (h, w)  # 转换为 (height, width)
                                    else:
                                        upscaled_size = ctx.upscaled.shape[:2]  # numpy: (height, width)
                                elif hasattr(ctx, 'img_colorized') and ctx.img_colorized is not None:
                                    if isinstance(ctx.img_colorized, PILImage.Image):
                                        w, h = ctx.img_colorized.size
                                        upscaled_size = (h, w)
                                    else:
                                        upscaled_size = ctx.img_colorized.shape[:2]
                                elif hasattr(ctx, 'img_rgb') and ctx.img_rgb is not None:
                                    if isinstance(ctx.img_rgb, PILImage.Image):
                                        w, h = ctx.img_rgb.size
                                        upscaled_size = (h, w)
                                    else:
                                        upscaled_size = ctx.img_rgb.shape[:2]
                                
                                img_data = {
                                    'image': ctx.input if hasattr(ctx, 'input') else None,
                                    'text_regions': pending_regions,
                                    'original_texts': [region.text for region in pending_regions],
                                    'text_order': text_order,
                                    'upscaled_size': upscaled_size
                                }
                                hq_batch_data.append(img_data)
                        
                        if hq_batch_data:
                            merged_ctx.high_quality_batch_data = hq_batch_data
                            logger.debug(f"[Batch] Prepared high_quality_batch_data for {len(hq_batch_data)} images")
                    
                    translated_texts = await self._batch_translate_texts(
                        all_texts, 
                        sample_config, 
                        merged_ctx, 
                        batch_contexts,
                        page_index=page_index,
                        batch_index=0,  # 批量处理时第一张图的批次索引为0
                        batch_original_texts=batch_original_texts
                    )
                else:
                    translated_texts = all_texts  # 无法翻译时保持原文
                    
                # 将翻译结果按映射精确写回对应待翻译 region（不动已预翻框）
                for text_idx, (ctx_idx, region_idx) in enumerate(batch_text_mapping):
                    if text_idx < len(translated_texts):
                        ctx, config = batch[ctx_idx]
                        if ctx.text_regions and region_idx < len(ctx.text_regions):
                            region = ctx.text_regions[region_idx]
                            region.translation = translated_texts[text_idx]
                            region.target_lang = config.translator.target_lang
                            region._alignment = config.render.alignment
                            region._direction = config.render.direction
                        
                # 应用后处理逻辑（括号修正、过滤等）
                for ctx, config in batch:
                    if ctx.text_regions:
                        ctx.text_regions = await self._apply_post_translation_processing(ctx, config)
                
                # ✅ 立即保存当前批次的翻译结果到all_page_translations，供下一个批次使用上下文
                for ctx, config in batch:
                    if ctx.text_regions:
                        page_entries = self._build_page_context_entries(ctx)
                        self.all_page_translations.append(page_entries)
                        logger.debug(f"[Batch Context] Saved {len(page_entries)} translations for next batch context")
                        
                # Prune history to prevent memory leak
                self._prune_context_history()
                        
                # 批次级别的目标语言检查（仅检查本次自动翻译的区域，不动手动预设译文）
                if batch and batch[0][1].translator.enable_post_translation_check:
                    # 收集批次内所有页面的待检 regions
                    all_batch_regions = []
                    for ctx, config in batch:
                        if ctx.text_regions:
                            all_batch_regions.extend(
                                r for r in ctx.text_regions
                                if not self._is_preset_translated_region(r)
                            )
                    
                    # 进行批次级别的目标语言检查
                    batch_lang_check_result = True
                    if all_batch_regions and len(all_batch_regions) > 10:
                        sample_config = batch[0][1]
                        logger.info(f"Starting batch-level target language check with {len(all_batch_regions)} regions...")
                        batch_lang_check_result = await self._check_target_language_ratio(
                            all_batch_regions,
                            sample_config.translator.target_lang,
                            min_ratio=0.5
                        )
                        
                        if not batch_lang_check_result:
                            logger.warning("Batch-level target language ratio check failed")
                            
                            # 批次重新翻译逻辑
                            max_batch_retry = sample_config.translator.post_check_max_retry_attempts
                            batch_retry_count = 0
                            
                            while batch_retry_count < max_batch_retry and not batch_lang_check_result:
                                batch_retry_count += 1
                                logger.warning(f"Starting batch retry {batch_retry_count}/{max_batch_retry}")
                                
                                # 重新翻译批次内所有区域
                                all_original_texts = []
                                region_mapping = []  # 记录每个text属于哪个ctx
                                
                                for ctx_idx, (ctx, config) in enumerate(batch):
                                    if ctx.text_regions:
                                        for region in ctx.text_regions:
                                            if self._is_preset_translated_region(region):
                                                continue
                                            if hasattr(region, 'text') and region.text:
                                                all_original_texts.append(region.text)
                                                region_mapping.append((ctx_idx, region))
                                
                                if all_original_texts:
                                    try:
                                        # 构建与 region_mapping 严格对齐的重试上下文，避免预翻框导致下标错位
                                        retry_ctx = Context()
                                        retry_ctx.config = sample_config
                                        retry_ctx.text_regions = [r for _, r in region_mapping]
                                        if merged_ctx is not None:
                                            for attr in (
                                                'from_lang',
                                                'ai_line_break_prompt',
                                                'high_quality_prompt',
                                                'custom_prompt',
                                            ):
                                                if hasattr(merged_ctx, attr):
                                                    setattr(retry_ctx, attr, getattr(merged_ctx, attr))
                                        if sample_config.translator.translator in [Translator.openai_hq, Translator.gemini_hq]:
                                            retry_hq_data = []
                                            retry_order_idx = 1
                                            for r_ctx_idx, (r_ctx, _) in enumerate(batch):
                                                r_regions = [r for ci, r in region_mapping if ci == r_ctx_idx]
                                                if not r_regions:
                                                    continue
                                                r_order = list(range(retry_order_idx, retry_order_idx + len(r_regions)))
                                                retry_order_idx += len(r_regions)
                                                r_upscaled_size = None
                                                if hasattr(r_ctx, 'img_rgb') and r_ctx.img_rgb is not None:
                                                    r_upscaled_size = r_ctx.img_rgb.shape[:2]
                                                retry_hq_data.append({
                                                    'image': r_ctx.input if hasattr(r_ctx, 'input') else None,
                                                    'text_regions': r_regions,
                                                    'original_texts': [r.text for r in r_regions],
                                                    'text_order': r_order,
                                                    'upscaled_size': r_upscaled_size,
                                                })
                                            if retry_hq_data:
                                                retry_ctx.high_quality_batch_data = retry_hq_data

                                        # 重新批量翻译
                                        logger.info(f"Retrying translation for {len(all_original_texts)} regions...")
                                        new_translations = await self._batch_translate_texts(all_original_texts, sample_config, retry_ctx)
                                        
                                        # 更新翻译结果到各个region
                                        for i, (ctx_idx, region) in enumerate(region_mapping):
                                            if i < len(new_translations) and new_translations[i]:
                                                old_translation = region.translation
                                                region.translation = new_translations[i]
                                                logger.debug(f"Region {i+1} translation updated: '{old_translation}' -> '{new_translations[i]}'")
                                        
                                        # 重新收集所有非预翻 regions 并检查目标语言比例
                                        all_batch_regions = []
                                        for ctx, config in batch:
                                            if ctx.text_regions:
                                                all_batch_regions.extend(
                                                    r for r in ctx.text_regions
                                                    if not self._is_preset_translated_region(r)
                                                )
                                        
                                        logger.info(f"Re-checking batch-level target language ratio after batch retry {batch_retry_count}...")
                                        batch_lang_check_result = await self._check_target_language_ratio(
                                            all_batch_regions,
                                            sample_config.translator.target_lang,
                                            min_ratio=0.5
                                        )
                                        
                                        if batch_lang_check_result:
                                            logger.info("Batch-level target language check passed")
                                            break
                                        else:
                                            logger.warning("Batch-level target language check still failed")
                                            
                                    except Exception as e:
                                        logger.error(f"Error during batch retry {batch_retry_count}: {e}")
                                        break
                                else:
                                    logger.warning("No text found for batch retry")
                                    break
                            
                            if not batch_lang_check_result:
                                logger.error(f"Batch-level target language check failed after all {max_batch_retry} batch retries")
                    else:
                        logger.info(f"Skipping batch-level target language check: only {len(all_batch_regions)} regions (threshold: 10)")
                    
                    # 统一的成功信息
                    if batch_lang_check_result:
                        logger.info("All translation regions passed post-translation check.")
                    else:
                        logger.warning("Some translation regions failed post-translation check.")
                        
                # 过滤逻辑（简化版本，保留主要过滤条件）
                for ctx, config in batch:
                    if ctx.text_regions:
                        new_text_regions = []
                        for region in ctx.text_regions:
                            if self._is_preset_translated_region(region):
                                new_text_regions.append(region)
                                continue
                            should_filter = False
                            filter_reason = ""
                            translation_text = _translation_plain_text(region.translation)

                            if not translation_text.strip():
                                should_filter = True
                                filter_reason = "Translation contain blank areas"
                            elif config.translator.translator != Translator.none:
                                if translation_text.isnumeric():
                                    should_filter = True
                                    filter_reason = "Numeric translation"
                                elif not config.translator.translator == Translator.original:
                                    if self._should_filter_identical_translation(config, region):
                                        should_filter = True
                                        filter_reason = "Translation identical to original"

                            if should_filter:
                                if translation_text.strip():
                                    logger.info(f'Filtered out: {translation_text}')
                                    logger.info(f'Reason: {filter_reason}')
                            else:
                                new_text_regions.append(region)
                        ctx.text_regions = new_text_regions
                        
                results.extend(batch)
                
            except Exception as e:
                # 安全地获取异常信息
                try:
                    error_msg = str(e)
                except Exception:
                    error_msg = f"Unable to retrieve exception details (exception type: {type(e).__name__})"
                
                logger.error(f"Error in batch translation: {error_msg}")
                logger.error(traceback.format_exc())
                if not self.ignore_errors:
                    raise
                # 错误时标记当前批次文件失败，不再回退原文
                for ctx, config in batch:
                    self._mark_context_failure(ctx, FileTranslationFailure("translation", e), stage='translation')
                    ctx.text_regions = []
                results.extend(batch)
            finally:
                # 翻译批次完成后清理内存
                # 清理merged_ctx和batch中的临时数据
                if merged_ctx:
                    merged_ctx.text_regions = None
                    merged_ctx = None
                batch = None
                self._cleanup_gpu_memory(aggressive=True)

        return results

    async def _batch_translate_texts(self, texts: List[str], config: Config, ctx: Context, batch_contexts: List[Context] = None, page_index: int = None, batch_index: int = None, batch_original_texts: List[dict] = None) -> List[str]:
        """
        批量翻译文本列表，使用现有的翻译器接口

        Args:
            texts: 要翻译的文本列表
            config: 配置对象
            ctx: 上下文对象
            batch_contexts: 批处理上下文列表
            page_index: 当前页面索引，用于并发模式下的上下文计算
            batch_index: 当前页面在批次中的索引
            batch_original_texts: 当前批次的原文数据
        """
        if config.translator.translator == Translator.none:
            return ["" for _ in texts]



        # 如果是OpenAI翻译器、Gemini翻译器或高质量翻译器，需要处理上下文
        if config.translator.translator in [Translator.openai, Translator.gemini, Translator.openai_hq, Translator.gemini_hq]:
            if config.translator.translator == Translator.openai:
                from .translators.openai import OpenAITranslator
                translator = OpenAITranslator()
            elif config.translator.translator == Translator.gemini:
                from .translators.gemini import GeminiTranslator
                translator = GeminiTranslator()
            elif config.translator.translator == Translator.openai_hq:
                from .translators.openai_hq import OpenAIHighQualityTranslator
                translator = OpenAIHighQualityTranslator()
            elif config.translator.translator == Translator.gemini_hq:
                from .translators.gemini_hq import GeminiHighQualityTranslator
                translator = GeminiHighQualityTranslator()

            translator.parse_args(config)
            # 注意：-1 表示无限重试，也是有效值
            # 重试次数统一从 cli.attempts 解析
            
            # 传递取消检查回调给翻译器
            if self._cancel_check_callback:
                translator.set_cancel_check_callback(self._cancel_check_callback)

            # 为所有翻译器构建和设置文本上下文（包括HQ翻译器）
            done_pages = self.all_page_translations
            if self.context_size > 0 and done_pages:
                pages_expected = min(self.context_size, len(done_pages))
                non_empty_pages = [
                    page for page in done_pages
                    if self._page_has_context_entries(page)
                ]
                pages_used = min(self.context_size, len(non_empty_pages))
                skipped = pages_expected - pages_used
            else:
                pages_used = skipped = 0

            if self.context_size > 0:
                logger.info(f"Context-aware translation enabled with {self.context_size} pages of history")

            # 构建上下文（简化版，不使用批次内上下文）
            include_new_terms = bool(getattr(ctx, "custom_prompt_json", None)) and bool(
                getattr(config.translator, "extract_glossary", False)
            )
            prev_ctx = self._build_prev_context(
                use_original_text=False,  # 始终使用翻译结果作为上下文
                current_page_index=page_index,
                batch_index=None,  # 不使用批次内上下文
                batch_original_texts=None,
                include_new_terms=include_new_terms,
            )
            translator.set_prev_context(prev_ctx)

            if pages_used > 0:
                context_count = prev_ctx.count('"translation"')
                logger.info(f"Carrying {pages_used} pages of context, {context_count} sentences as translation reference")
            if skipped > 0:
                logger.warning(f"Skipped {skipped} pages with no sentences")


            # 将config附加到ctx，供翻译器使用（例如AI断句功能）
            ctx.config = config
            
            # openai_hq、gemini_hq 等需要传递ctx参数
            if config.translator.translator in [Translator.openai_hq, Translator.gemini_hq]:
                # 所有需要上下文的翻译器都在这里传递ctx
                return await translator._translate(
                    ctx.from_lang,
                    config.translator.target_lang,
                    texts,
                    ctx
                )
            else:
                # 普通OpenAI和Gemini需要ctx参数（用于AI断句）
                return await translator._translate(
                    ctx.from_lang,
                    config.translator.target_lang,
                    texts,
                    ctx
                )

        else:
            # 使用通用翻译调度器
            return await dispatch_translation(
                config.translator.translator_gen,
                texts,
                config,
                False,  # use_mtpe removed
                ctx,
                'cpu' if self._gpu_limited_memory else self.device
            )
    
    def _should_filter_identical_translation(self, config: Config, region) -> bool:
        """Keep identical text when no_text_lang_skip is enabled."""
        if getattr(config.translator, 'no_text_lang_skip', False):
            return False
        return str(region.text or '').lower().strip() == _translation_plain_text(region.translation).lower().strip()
            
    async def _apply_post_translation_processing(self, ctx: Context, config: Config) -> List:
        """
        应用翻译后处理逻辑（括号修正、过滤等）
        """
        # 检查text_regions是否为None或空
        if not ctx.text_regions:
            return []
            
        check_items = [
            # 圆括号处理
            ["(", "（", "「", "【"],
            ["（", "(", "「", "【"],
            [")", "）", "」", "】"],
            ["）", ")", "」", "】"],
            
            # 方括号处理
            ["[", "［", "【", "「"],
            ["［", "[", "【", "「"],
            ["]", "］", "】", "」"],
            ["］", "]", "】", "」"],
            
            # 引号处理
            ["「", "“", "‘", "『", "【"],
            ["」", "”", "’", "』", "】"],
            ["『", "“", "‘", "「", "【"],
            ["』", "”", "’", "」", "】"],
            
            # 新增【】处理
            ["【", "(", "（", "「", "『", "["],
            ["】", ")", "）", "」", "』", "]"],
        ]

        # 统一渲染：不在翻译后阶段强制替换引号/括号，交由渲染层处理。

        for region in ctx.text_regions:
            if self._is_preset_translated_region(region):
                continue
            # translation property 恒返 str，无需 isinstance 防御
            if region.text and region.translation:
                # 引号处理逻辑
                if '『' in region.text and '』' in region.text:
                    quote_type = '『』'
                elif '「' in region.text and '」' in region.text:
                    quote_type = '「」'
                elif '【' in region.text and '】' in region.text: 
                    quote_type = '【】'
                else:
                    quote_type = None
                
                if quote_type:
                    src_quote_count = region.text.count(quote_type[0])
                    dst_dquote_count = region.translation.count('"')
                    dst_fwquote_count = region.translation.count('＂')
                    
                    if (src_quote_count > 0 and
                        (src_quote_count == dst_dquote_count or src_quote_count == dst_fwquote_count) and
                        not region.translation.isascii()):
                        
                        if quote_type == '「」':
                            region.translation = re.sub(r'"([^"]*)"', r'「\1」', region.translation)
                        elif quote_type == '『』':
                            region.translation = re.sub(r'"([^"]*)"', r'『\1』', region.translation)
                        elif quote_type == '【】':  
                            region.translation = re.sub(r'"([^"]*)"', r'【\1】', region.translation)

                # 括号修正逻辑
                for v in check_items:
                    num_src_std = region.text.count(v[0])
                    num_src_var = sum(region.text.count(t) for t in v[1:])
                    num_dst_std = region.translation.count(v[0])
                    num_dst_var = sum(region.translation.count(t) for t in v[1:])
                    
                    if (num_src_std > 0 and
                        num_src_std != num_src_var and
                        num_src_std == num_dst_std + num_dst_var):
                        for t in v[1:]:
                            region.translation = region.translation.replace(t, v[0])

                # 统一渲染：这里不做强制替换。

        # 注意：翻译结果的保存移动到了translate方法的最后，确保保存的是最终结果

        # 简繁体转换（OpenCC）
        if config.translator.convert_to_traditional or config.translator.convert_to_simplified:
            try:
                import opencc
                if config.translator.convert_to_traditional:
                    _opencc_converter = opencc.OpenCC('s2twp')
                    logger.info("Applying OpenCC: Simplified → Traditional (s2twp)")
                else:
                    _opencc_converter = opencc.OpenCC('t2s')
                    logger.info("Applying OpenCC: Traditional → Simplified (t2s)")
                for region in ctx.text_regions:
                    if self._is_preset_translated_region(region):
                        continue
                    if region.translation:
                        original = region.translation
                        region.translation = _opencc_converter.convert(region.translation)
                        if original != region.translation:
                            logger.debug(f"OpenCC: {original} => {region.translation}")
            except ImportError:
                logger.warning("opencc-python-reimplemented not installed, skipping Chinese conversion")

        # 应用后字典
        post_dict = load_dictionary(self.post_dict)
        post_replacements = []  
        for region in ctx.text_regions:
            if self._is_preset_translated_region(region):
                continue
            original = region.translation
            region.translation = apply_dictionary(region.translation, post_dict)
            if original != region.translation:  
                post_replacements.append(f"{original} => {region.translation}")  

        if post_replacements:
            logger.info("Post-translation replacements:")
            for replacement in post_replacements:
                logger.info(replacement)
        else:
            logger.info("No post-translation replacements made.")

        # 注:文本替换规则(text_replacements.yaml) 已挪到 rendering 函数 dispatch() 内执行。

        # 单个region幻觉检测
        failed_regions = []
        if config.translator.enable_post_translation_check:
            logger.info("Starting post-translation check...")
            
            # 单个region级别的幻觉检测
            for region in ctx.text_regions:
                if self._is_preset_translated_region(region):
                    continue
                if _has_translation_text(region.translation):
                    # 只检查重复内容幻觉
                    if await self._check_repetition_hallucination(
                        _translation_plain_text(region.translation),
                        config.translator.post_check_repetition_threshold,
                        silent=False
                    ):
                        failed_regions.append(region)
            
            # 对失败的区域进行重试
            if failed_regions:
                logger.warning(f"Found {len(failed_regions)} regions that failed repetition check, starting retry...")
                for region in failed_regions:
                    try:
                        logger.info(f"Retrying translation for region with text: '{region.text}'")
                        new_translation = await self._retry_translation_with_validation(region, config, ctx)
                        if new_translation:
                            old_translation = region.translation
                            region.translation = new_translation
                            logger.info(f"Region retry successful: '{old_translation}' -> '{new_translation}'")
                        else:
                            logger.warning(f"Region retry failed, keeping original translation: '{region.translation}'")
                            break
                    except Exception as e:
                        logger.error(f"Error during region retry: {e}")
                        break

        for region in ctx.text_regions:
            if self._is_preset_translated_region(region):
                continue
            if region.translation:
                region.translation = remove_trailing_period_if_needed(
                    region.text,
                    region.translation,
                    bool(getattr(config.translator, 'remove_trailing_period', False)),
                )
        
        return ctx.text_regions

    async def _complete_translation_pipeline(self, ctx: Context, config: Config) -> Context:
        """
        完成翻译后的处理步骤（掩码细化、修复、渲染）
        """
        await self._report_progress('after-translating')

        # Inpaint Only Mode: Skip pipeline, ctx.result already set
        if hasattr(ctx, 'inpaint_only_complete') and ctx.inpaint_only_complete:
            logger.info("Skipping _complete_translation_pipeline (inpaint only mode already complete)")
            return ctx

        # Colorize Only Mode: Skip validation, ctx.result should already be set
        if self.colorize_only:
            return ctx

        if not ctx.text_regions:
            await self._report_progress('error-translating', True)
            ctx.result = ctx.upscaled
            return await self._revert_upscale(config, ctx)
        elif ctx.text_regions == 'cancel':
            await self._report_progress('cancelled', True)
            ctx.result = ctx.upscaled
            return await self._revert_upscale(config, ctx)

        # -- Mask refinement
        if ctx.mask is None:
            await self._report_progress('mask-generation')
            try:
                ctx.mask = await self._run_mask_refinement(config, ctx)
            except Exception as e:
                logger.error(f"Error during mask-generation:\n{traceback.format_exc()}")  
                if not self.ignore_errors:  
                    raise 
                raise FileTranslationFailure("mask-generation", e) from e

        if self.verbose and ctx.mask is not None:
            try:
                inpaint_input_img = await dispatch_inpainting(Inpainter.none, ctx.img_rgb, ctx.mask, config.inpainter,config.inpainter.inpainting_size,
                                                              self.device, self.verbose)
                
                # 保存inpaint_input.png
                inpaint_input_path = self._result_path('inpaint_input.png')
                imwrite_unicode(inpaint_input_path, cv2.cvtColor(inpaint_input_img, cv2.COLOR_RGB2BGR), logger)
                
                # 保存mask_final.png
                mask_final_path = self._result_path('mask_final.png')
                imwrite_unicode(mask_final_path, ctx.mask, logger)
            except Exception as e:
                logger.error(f"Error saving debug images (inpaint_input.png, mask_final.png): {e}")
                logger.debug(f"Exception details: {traceback.format_exc()}")

        # -- Inpainting
        generated_inpainted_for_save = False
        if self._should_skip_inpainting_for_ai_renderer(config):
            logger.info("AI renderer selected: skipping inpainting and using original work image as render base.")
            ctx.img_inpainted = ctx.img_rgb
        else:
            await self._report_progress('inpainting')
            try:
                ctx.img_inpainted = await self._run_inpainting(config, ctx)
                generated_inpainted_for_save = True
                
                # ✅ Inpainting完成后强制GC和GPU清理
                self._cleanup_gpu_memory()

            except Exception as e:
                logger.error(f"Error during inpainting:\n{traceback.format_exc()}")
                if not self.ignore_errors:
                    raise
                raise FileTranslationFailure("inpainting", e) from e

        if self.verbose:
            try:
                inpainted_path = self._result_path('inpainted.png')
                imwrite_unicode(inpainted_path, cv2.cvtColor(ctx.img_inpainted, cv2.COLOR_RGB2BGR), logger)
            except Exception as e:
                logger.error(f"Error saving inpainted.png debug image: {e}")
                logger.debug(f"Exception details: {traceback.format_exc()}")
        # 保存inpainted图片到新目录结构（用于可编辑图片功能）
        # 仅在开启“图片可编辑”时保存
        if (
            generated_inpainted_for_save
            and self.save_text
            and hasattr(ctx, 'image_name')
            and ctx.image_name
            and ctx.img_inpainted is not None
        ):
            self._save_inpainted_image(
                ctx.image_name,
                ctx.img_inpainted,
                mask=ctx.mask,
            )

        # -- Rendering
        await self._report_progress('rendering')

        # 在rendering状态后立即发送文件夹信息，用于前端精确检查final.png
        if hasattr(self, '_progress_hooks') and self._current_image_context:
            folder_name = self._current_image_context['subfolder']
            # 发送特殊格式的消息，前端可以解析
            await self._report_progress(f'rendering_folder:{folder_name}')

        try:
            ctx.img_rendered = await self._run_text_rendering(config, ctx)
        except Exception as e:
            logger.error(f"Error during rendering:\n{traceback.format_exc()}")
            if not self.ignore_errors:
                raise
            raise FileTranslationFailure("rendering", e) from e

        await self._report_progress('finished', True)
        ctx.result = dump_image(
            ctx.input,
            ctx.img_rendered,
            ctx.img_alpha,
            mask=ctx.mask,
            render_alpha=getattr(ctx, 'img_render_alpha', None),
        )
        
        # 保存debug文件夹信息到Context中（用于Web模式的缓存访问）
        if self.verbose:
            ctx.debug_folder = self._get_image_subfolder()

        return await self._revert_upscale(config, ctx)
    
    async def _check_repetition_hallucination(self, text: str, threshold: int = 5, silent: bool = False) -> bool:
        """
        检查文本是否包含重复内容（模型幻觉）
        Check if the text contains repetitive content (model hallucination)
        """
        if not text or len(text.strip()) < threshold:
            return False
            
        # 检查字符级重复
        consecutive_count = 1
        prev_char = None
        
        for char in text:
            if char == prev_char:
                consecutive_count += 1
                if consecutive_count >= threshold:
                    if not silent:
                        logger.warning(f'Detected character repetition hallucination: "{text}" - repeated character: "{char}", consecutive count: {consecutive_count}')
                    return True
            else:
                consecutive_count = 1
            prev_char = char
        
        # 检查词语级重复（按字符分割中文，按空格分割其他语言）
        segments = re.findall(r'[\u4e00-\u9fff]|\S+', text)
        
        if len(segments) >= threshold:
            consecutive_segments = 1
            prev_segment = None
            
            for segment in segments:
                if segment == prev_segment:
                    consecutive_segments += 1
                    if consecutive_segments >= threshold:
                        if not silent:
                            logger.warning(f'Detected word repetition hallucination: "{text}" - repeated segment: "{segment}", consecutive count: {consecutive_segments}')
                        return True
                else:
                    consecutive_segments = 1
                prev_segment = segment
        
        # 检查短语级重复
        words = text.split()
        if len(words) >= threshold * 2:
            for i in range(len(words) - threshold + 1):
                phrase = ' '.join(words[i:i + threshold//2])
                remaining_text = ' '.join(words[i + threshold//2:])
                if phrase in remaining_text:
                    phrase_count = text.count(phrase)
                    if phrase_count >= 3:  # 降低短语重复检测阈值
                        if not silent:
                            logger.warning(f'Detected phrase repetition hallucination: "{text}" - repeated phrase: "{phrase}", occurrence count: {phrase_count}')
                        return True
                        
        return False

    async def _check_target_language_ratio(self, text_regions: List, target_lang: str, min_ratio: float = 0.5) -> bool:
        """
        检查翻译结果中目标语言的占比是否达到要求
        使用py3langid进行语言检测
        Check if the target language ratio meets the requirement by detecting the merged translation text
        
        Args:
            text_regions: 文本区域列表
            target_lang: 目标语言代码
            min_ratio: 最小目标语言占比（此参数在新逻辑中不使用，保留为兼容性）
            
        Returns:
            bool: True表示通过检查，False表示未通过
        """
        if not text_regions or len(text_regions) <= 10:
            # 如果区域数量不超过10个，跳过此检查
            return True
            
        # 合并所有翻译文本
        all_translations = []
        for region in text_regions:
            translation = _translation_plain_text(getattr(region, 'translation', ''))
            if translation.strip():
                all_translations.append(translation.strip())
        
        if not all_translations:
            logger.debug('No valid translation texts for language ratio check')
            return True
            
        # 将所有翻译合并为一个文本进行检测
        merged_text = ' '.join(all_translations)
        langid_text = clean_text_for_langid(merged_text) or merged_text
        
        # logger.info(f'Target language check - Merged text preview (first 200 chars): "{merged_text[:200]}"')
        # logger.info(f'Target language check - Total merged text length: {len(merged_text)} characters')
        # logger.info(f'Target language check - Number of regions: {len(all_translations)}')
        
        # 使用py3langid进行语言检测
        try:
            detected_lang, confidence = langid.classify(langid_text)
            detected_language = ISO_639_1_TO_VALID_LANGUAGES.get(detected_lang, 'UNKNOWN')
            if detected_language != 'UNKNOWN':
                detected_language = detected_language.upper()
            
            # logger.info(f'Target language check - py3langid result: "{detected_lang}" -> "{detected_language}" (confidence: {confidence:.3f})')
        except Exception as e:
            logger.debug(f'py3langid failed for merged text: {e}')
            detected_language = 'UNKNOWN'
        
        # 检查检测出的语言是否为目标语言
        is_target_lang = (detected_language == target_lang.upper())
        
        # logger.info(f'Target language check: Detected language "{detected_language}" using py3langid (confidence: {confidence:.3f})')
        # logger.info(f'Target language check: Target is "{target_lang.upper()}"')
        # logger.info(f'Target language check result: {"PASSED" if is_target_lang else "FAILED"}')
        
        return is_target_lang

    async def _validate_translation(self, original_text: str, translation: str, target_lang: str, config, ctx: Context = None, silent: bool = False, page_lang_check_result: bool = None) -> bool:
        """
        验证翻译质量（包含目标语言比例检查和幻觉检测）
        Validate translation quality (includes target language ratio check and hallucination detection)
        
        Args:
            page_lang_check_result: 页面级目标语言检查结果，如果为None则进行检查，如果已有结果则直接使用
        """
        if not config.translator.enable_post_translation_check:
            return True
            
        translation = _translation_plain_text(translation)
        if not translation.strip():
            return True
        
        # 1. 目标语言比例检查（页面级别）
        if page_lang_check_result is None and ctx and ctx.text_regions and len(ctx.text_regions) > 10:
            # 进行页面级目标语言检查
            page_lang_check_result = await self._check_target_language_ratio(
                ctx.text_regions,
                target_lang,
                min_ratio=0.5
            )
            
        # 如果页面级检查失败，直接返回失败
        if page_lang_check_result is False:
            if not silent:
                logger.debug("Target language ratio check failed for this region")
            return False
        
        # 2. 检查重复内容幻觉（region级别）
        if await self._check_repetition_hallucination(
            translation, 
            config.translator.post_check_repetition_threshold,
            silent
        ):
            return False
                
        return True

    async def _retry_translation_with_validation(self, region, config: Config, ctx: Context) -> str:
        """
        带验证的重试翻译
        Retry translation with validation
        """
        original_translation = region.translation
        max_attempts = config.translator.post_check_max_retry_attempts
        
        for attempt in range(max_attempts):
            # 验证当前翻译 - 在重试过程中只检查单个region（幻觉检测），不进行页面级检查
            is_valid = await self._validate_translation(
                region.text, 
                region.translation, 
                config.translator.target_lang,
                config,
                ctx=None,  # 不传ctx避免页面级检查
                silent=True,  # 重试过程中禁用日志输出
                page_lang_check_result=True  # 传入True跳过页面级检查，只做region级检查
            )
            
            if is_valid:
                if attempt > 0:
                    logger.info(f'Post-translation check passed (Attempt {attempt + 1}/{max_attempts}): "{region.translation}"')
                return region.translation
            
            # 如果不是最后一次尝试，进行重新翻译
            if attempt < max_attempts - 1:
                logger.warning(f'Post-translation check failed (Attempt {attempt + 1}/{max_attempts}), re-translating: "{region.text}"')
                
                try:
                    # 单独重新翻译这个文本区域
                    if config.translator.translator != Translator.none:
                        from .translators import dispatch
                        retranslated = await dispatch(
                            config.translator.translator_gen,
                            [region.text],
                            config.translator,
                            False,  # use_mtpe removed
                            ctx,
                            'cpu' if self._gpu_limited_memory else self.device
                        )
                        if retranslated:
                            region.translation = retranslated[0]
                            
                            # 应用格式化处理
                            if config.render.uppercase:
                                region.translation = region.translation.upper()
                            elif config.render.lowercase:
                                region.translation = region.translation.lower()
                                
                            logger.info(f'Re-translation finished: "{region.text}" -> "{region.translation}"')
                        else:
                            logger.warning(f'Re-translation failed, keeping original translation: "{original_translation}"')
                            region.translation = original_translation
                            break
                    else:
                        logger.warning('Translator is none, cannot re-translate.')
                        break
                        
                except Exception as e:
                    logger.error(f'Error during re-translation: {e}')
                    region.translation = original_translation
                    break
            else:
                logger.warning(f'Post-translation check failed, maximum retry attempts ({max_attempts}) reached, keeping original translation: "{original_translation}"')
                region.translation = original_translation
        
        return region.translation

    def _update_translation_map(self, source_path: str, translated_path: str):
        """在输出目录创建或更新 translation_map.json"""
        try:
            output_dir = os.path.dirname(translated_path)
            map_path = os.path.join(output_dir, 'translation_map.json')
            
            # 规范化路径以确保一致性
            source_path_norm = os.path.normpath(source_path)
            translated_path_norm = os.path.normpath(translated_path)

            translation_map = {}
            if os.path.exists(map_path):
                with open(map_path, 'r', encoding='utf-8') as f:
                    try:
                        translation_map = json.load(f)
                    except json.JSONDecodeError:
                        logger.warning(f"Could not decode {map_path}, creating a new one.")
            
            # 使用翻译后的路径作为键，确保唯一性
            translation_map[translated_path_norm] = source_path_norm
            
            with open(map_path, 'w', encoding='utf-8') as f:
                json.dump(translation_map, f, ensure_ascii=False, indent=4)

        except Exception as e:
            logger.error(f"Failed to update translation map: {e}")

    async def _translate_batch_replace_translation(self, images_with_configs: List[tuple], save_info: dict = None, global_offset: int = 0, global_total: int = None) -> List[Context]:
        """
        替换翻译模式：从翻译图提取OCR结果并应用到生肉图
        
        流程：
        1. 对生肉图执行检测+OCR，过滤低置信度区域
        2. 查找对应的翻译图，执行检测+OCR
        3. 区域匹配（考虑尺寸缩放）
        4. 使用匹配的区域执行修复和渲染
        
        Args:
            images_with_configs: List of (image, config) tuples
            save_info: 保存配置
            global_offset: 全局偏移量
            global_total: 全局总图片数
        """
        from .utils.replace_translation import translate_batch_replace_translation
        return await translate_batch_replace_translation(self, images_with_configs, save_info, global_offset, global_total)

    async def _translate_batch_high_quality(
        self,
        images_with_configs: List[tuple],
        save_info: dict = None,
        global_offset: int = 0,
        global_total: int = None,
        batch_size: int = None,
        skipped_count: int = 0,
    ) -> List[Context]:
        """
        高质量翻译模式：按批次滚动处理，每批独立完成预处理、翻译、渲染全流程。
        如果提供了save_info，则在每批处理后直接保存。
        
        Args:
            images_with_configs: List of (image, config) tuples
            save_info: 保存配置
            global_offset: 全局偏移量，用于显示正确的图片编号
            global_total: 全局总图片数，用于显示正确的总批次数
            batch_size: 批量大小
        """
        # batch_size=1 is a valid request to translate HQ pages one at a time.
        resolved_batch_size = max(1, batch_size if batch_size is not None else self.batch_size)
        logger.info(f"Starting high quality translation in rolling batch mode with batch size: {resolved_batch_size}")
        results = []
        
        # 如果提供了全局总数，使用它来计算总批次数；否则使用当前批次的图片数
        display_total = global_total if global_total is not None else len(images_with_configs)
        

        async def report_completed_image_progress():
            if results:
                self._notify_file_completed(results[-1])
            if display_total <= 0:
                return
            completed = min(global_offset + len(results), display_total)
            failed_count = sum(1 for ctx in results if getattr(ctx, 'translation_error', None))
            current_skipped = skipped_count + sum(1 for ctx in results if getattr(ctx, 'skipped', False))
            await self._report_progress(
                f"batch:{completed}:{completed}:{display_total}:{failed_count}:{current_skipped}"
            )

        batch_slices = slice_batch_indices(
            images_with_configs,
            resolved_batch_size,
            self._resume_context_pages,
            self._resume_context_order,
        )
        total_batches = len(batch_slices)

        for batch_num, (batch_start, batch_end) in enumerate(batch_slices, start=1):
            # 检查是否被取消
            await asyncio.sleep(0)
            self._check_cancelled()  # 检查取消标志

            current_batch_items = images_with_configs[batch_start:batch_end]
            if current_batch_items:
                self._append_resume_context_before(input_path(current_batch_items[0]))

            # 计算全局图片编号（考虑前端分批加载的偏移量）
            global_batch_start = global_offset + batch_start + 1
            global_batch_end = global_offset + batch_end
            progress_state = f"batch:{global_batch_start}:{global_batch_end}:{display_total}:0:{skipped_count}"
            
            logger.info(f"Processing rolling batch {batch_num}/{total_batches} (images {global_batch_start}-{global_batch_end})")

            current_batch_images, load_error_contexts = self._materialize_batch_inputs(current_batch_items)
            if load_error_contexts:
                results.extend(load_error_contexts)
                await report_completed_image_progress()
            if not current_batch_images:
                await self._report_progress(progress_state)
                continue

            # 阶段一：预处理当前批次
            preprocessed_contexts = []
            for i, (image, config) in enumerate(current_batch_images):
                # 检查是否被取消
                await asyncio.sleep(0)
                self._check_cancelled()  # 检查取消标志
                try:
                    self._set_image_context(config, image)
                    # ✅ 保存context以便渲染阶段复用，避免生成两个文件夹
                    from .utils.generic import get_image_md5
                    image_md5 = get_image_md5(image)
                    self._save_current_image_context(image_md5)
                    ctx = await self._translate_until_translation(image, config)
                    if hasattr(image, 'name'):
                        ctx.image_name = image.name
                    preprocessed_contexts.append((ctx, config))
                except Exception as e:
                    logger.error(f"Error pre-processing image {i+1} in batch: {e}", exc_info=True)
                    ctx = self._build_stage_error_context(image, e, config, stage='preprocessing')
                    preprocessed_contexts.append((ctx, config))

            # 阶段二：翻译当前批次（仅收集无手动预设译文的区域，保持 HQ 编号与写回严格对齐）
            batch_data = []
            text_mapping = []  # (ctx_idx in preprocessed_contexts, region_idx in ctx.text_regions)
            all_pending_regions = []
            global_text_index = 1  # 全局文本编号从1开始（与提示词中的编号一致）
            for ctx_idx, (ctx, config) in enumerate(preprocessed_contexts):
                pending_pairs = []
                for region_idx, region in enumerate(ctx.text_regions or []):
                    if self._is_preset_translated_region(region):
                        if not getattr(region, 'target_lang', None):
                            region.target_lang = config.translator.target_lang
                        continue
                    if region.text is not None:
                        pending_pairs.append((region_idx, region))

                if not pending_pairs:
                    continue

                pending_regions = [region for _, region in pending_pairs]
                num_regions = len(pending_regions)
                # 为当前图片待翻框生成全局连续的文本编号
                text_order = list(range(global_text_index, global_text_index + num_regions))
                global_text_index += num_regions
                all_pending_regions.extend(pending_regions)
                for region_idx, _ in pending_pairs:
                    text_mapping.append((ctx_idx, region_idx))

                # 获取超分后的尺寸（用于坐标转换）
                upscaled_size = None
                if hasattr(ctx, 'img_rgb') and ctx.img_rgb is not None:
                    upscaled_size = ctx.img_rgb.shape[:2]  # (height, width)

                image_data = {
                    'image': ctx.input,
                    'text_regions': pending_regions,
                    'original_texts': [region.text for region in pending_regions],
                    'text_order': text_order,
                    'upscaled_size': upscaled_size
                }
                batch_data.append(image_data)

            if any(data['original_texts'] for data in batch_data):
                try:
                    sample_config = preprocessed_contexts[0][1] if preprocessed_contexts else None
                    if sample_config:
                        # ✅ 创建新的Context用于enhanced_ctx，避免污染第一张图片的context
                        enhanced_ctx = Context()
                        # 复制第一张图片的必要属性
                        if preprocessed_contexts:
                            first_ctx = preprocessed_contexts[0][0]
                            if hasattr(first_ctx, 'input'):
                                enhanced_ctx.input = first_ctx.input
                            if hasattr(first_ctx, 'img_rgb'):
                                enhanced_ctx.img_rgb = first_ctx.img_rgb
                        
                        enhanced_ctx.high_quality_batch_data = batch_data

                        # ✅ 合并所有页面的待翻 text_regions 到 enhanced_ctx（用于AI断句，与 all_texts 一一对应）
                        enhanced_ctx.text_regions = all_pending_regions
                        logger.debug(f"[HQ Batch] Merged {len(all_pending_regions)} text regions from {len(batch_data)} images")

                        # Centralized prompt loading logic
                        enhanced_ctx = await self._load_and_prepare_prompts(sample_config, enhanced_ctx)
                        
                        all_texts = [text for data in batch_data for text in data['original_texts']]
                        
                        logger.info(f"Sending batch data with {len(batch_data)} images, {len(all_texts)} text regions to high quality translator")
                        
                        # History already contains every completed non-empty page before this batch.
                        page_index = len(self.all_page_translations)
                        
                        # 高质量翻译模式：批量翻译
                        translated_texts = await self._batch_translate_texts(
                            all_texts, 
                            sample_config, 
                            enhanced_ctx,
                            page_index=page_index,
                            batch_index=None,  # 不使用批次内上下文
                            batch_original_texts=None
                        )
                        
                        for text_idx, (ctx_idx, region_idx) in enumerate(text_mapping):
                            if text_idx < len(translated_texts):
                                ctx, config = preprocessed_contexts[ctx_idx]
                                if ctx.text_regions and region_idx < len(ctx.text_regions):
                                    region = ctx.text_regions[region_idx]
                                    region.translation = translated_texts[text_idx]
                                    region.target_lang = config.translator.target_lang
                                    region._alignment = config.render.alignment
                                    region._direction = config.render.direction
                        
                        for ctx, config in preprocessed_contexts:
                            if ctx.text_regions:
                                ctx.text_regions = await self._apply_post_translation_processing(ctx, config)
                        
                        # ✅ 立即保存当前批次的翻译结果到all_page_translations，供下一个批次使用上下文
                        for ctx, config in preprocessed_contexts:
                            if ctx.text_regions:
                                # 保存译文和原始区域数量，供历史上下文与 AI 断句复用
                                page_entries = self._build_page_context_entries(ctx)
                                self.all_page_translations.append(page_entries)
                                logger.debug(f"[HQ Batch Context] Saved {len(page_entries)} translations for next batch context")
                                
                                # 保存原文（用于并发模式的上下文）
                                page_original_texts = {i: (r.text_raw if hasattr(r, "text_raw") else r.text)
                                                      for i, r in enumerate(ctx.text_regions)}
                                self._original_page_texts.append(page_original_texts)
                                logger.debug(f"[HQ Batch Context] Saved {len(page_original_texts)} original texts for next batch context")
                                
                                # Prune history to prevent memory leak
                                self._prune_context_history()
                                
                except Exception as e:
                    logger.error(f"Error in high quality batch translation: {e}")
                    if not self.ignore_errors:
                        raise
                    for ctx, config in preprocessed_contexts:
                        self._mark_context_failure(ctx, FileTranslationFailure("translation", e), stage='translation')
                        ctx.text_regions = []
            else:
                for ctx, _ in preprocessed_contexts:
                    if ctx.text_regions:
                        page_entries = self._build_page_context_entries(ctx)
                        self.all_page_translations.append(page_entries)
                        page_original_texts = {
                            i: (r.text_raw if hasattr(r, "text_raw") else r.text)
                            for i, r in enumerate(ctx.text_regions)
                        }
                        self._original_page_texts.append(page_original_texts)
                        self._prune_context_history()
            # --- NEW: Handle Generate and Export for High-Quality Mode ---
            if self.generate_and_export:
                logger.info("'Generate and Export' mode enabled. Skipping rendering.")
                for ctx, config in preprocessed_contexts:
                    if getattr(ctx, 'translation_error', None):
                        results.append(ctx)
                        await report_completed_image_progress()
                        continue
                    await self._handle_generate_and_export(ctx, config)

                    # ✅ 标记成功（导出翻译完成）
                    ctx.success = True
                    results.append(ctx)
                    await report_completed_image_progress()
                
                # ✅ 批次完成后立即清理内存
                self._cleanup_batch_memory(
                    current_batch_images=current_batch_images,
                    preprocessed_contexts=preprocessed_contexts,
                    keep_results=True
                )
                await self._report_progress(progress_state)
                
                continue # BUG FIX: Continue to the next batch instead of returning

            # 阶段三：渲染并保存当前批次
            for ctx, config in preprocessed_contexts:
                # 检查是否被取消
                await asyncio.sleep(0)
                self._check_cancelled()  # 检查取消标志
                if getattr(ctx, 'translation_error', None):
                    results.append(ctx)
                    await report_completed_image_progress()
                    continue
                try:
                    if hasattr(ctx, 'input'):
                        from .utils.generic import get_image_md5
                        image_md5 = get_image_md5(ctx.input)
                        if not self._restore_image_context(image_md5):
                            self._set_image_context(config, ctx.input)
                    
                    # Colorize/Upscale/Inpaint Only Mode: Skip rendering pipeline
                    if self.workflow_plan.has_stage(PipelineStage.RENDER):
                        ctx = await self._complete_translation_pipeline(ctx, config)
                    
                    # --- BEGIN SAVE LOGIC ---
                    if save_info and ctx.result:
                        try:
                            self._save_and_cleanup_context(ctx, save_info, config, "HQ")
                        except Exception as save_err:
                            logger.error(f"Error saving high-quality result for {os.path.basename(ctx.image_name)}: {save_err}")
                            import traceback
                            logger.error(traceback.format_exc())
                    # --- END SAVE LOGIC ---

                    # 只在save_text或text_output_file启用、或从 detect_only/translate_from_boxes 续翻完成时保存JSON
                    if (
                        not getattr(ctx, 'skipped', False)
                        and (
                            self.save_text
                            or self.text_output_file
                            or getattr(ctx, '_from_detect_only_json', False)
                            or self.translate_from_boxes
                        )
                        and hasattr(ctx, 'text_regions')
                        and ctx.text_regions is not None
                        and hasattr(ctx, 'image_name')
                        and ctx.image_name
                    ):
                        # 使用循环变量中的config，而不是从ctx中获取
                        self._save_text_to_file(ctx.image_name, ctx, config)

                    # ✅ 标记成功
                    if not save_info:
                        ctx.success = True
                    # ✅ 清理中间处理图像（保留text_regions等元数据）
                    self._cleanup_context_memory(ctx, keep_result=True)

                    results.append(ctx)
                    await report_completed_image_progress()
                except Exception as e:
                    logger.error(f"Error rendering image: {e}")
                    if not self.ignore_errors:
                        raise RuntimeError(f"Rendering failed for {os.path.basename(ctx.image_name) if hasattr(ctx, 'image_name') else 'Unknown'}: {e}") from e
                    ctx = self._mark_context_failure(ctx, e, stage='rendering')
                    results.append(ctx)
                    await report_completed_image_progress()
            
            # ✅ 批次完成后立即清理内存（但保留翻译历史供下一批次使用）
#             import gc
            # 1. 清理batch_data中的图像引用
            for data in batch_data:
                if 'image' in data:
                    data['image'] = None
            batch_data.clear()
            
            # 2. 使用统一清理方法
            self._cleanup_batch_memory(
                preprocessed_contexts=preprocessed_contexts,
                keep_results=True
            )
            
            logger.debug(f'[MEMORY] Batch {batch_num} cleanup completed (kept translation history for context)')
            await self._report_progress(progress_state)

        logger.info(f"High quality translation completed: processed {len(results)} images")
        return results

    def _prepare_resume_context(self, plan: BatchInputPlan) -> None:
        """Install one complete backend batch plan's ordered resume history."""
        self._resume_context_pages = list(plan.resume_pages)
        self._resume_context_cursor = 0
        self._resume_context_order = dict(plan.resume_order)

    def _append_resume_context_before(self, image_path: str) -> None:
        """Append skipped pages that occur before the current source page."""
        if not self._resume_context_pages or not image_path:
            return
        current_path = os.path.abspath(os.path.normpath(str(image_path)))
        current_order = self._resume_context_order.get(current_path)
        if current_order is None:
            return

        while self._resume_context_cursor < len(self._resume_context_pages):
            order, _source_path, entries = self._resume_context_pages[self._resume_context_cursor]
            if order >= current_order:
                break
            self.all_page_translations.append(entries)
            self._resume_context_cursor += 1
        self._prune_context_history()
