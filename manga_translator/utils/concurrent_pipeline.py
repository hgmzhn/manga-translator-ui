"""
并发流水线处理模块 - 真正的并行架构
实现流水线并发：检测+OCR、翻译、修复、渲染 四个步骤在独立线程中运行
每个线程拥有独立的事件循环，互不阻塞
"""
import asyncio
import contextlib
import logging
import os
import queue
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import List

import numpy as np

from . import Context, load_image, open_pil_image
from .batch_skip import slice_batch_indices

# 使用 manga_translator 的主 logger，确保日志能被UI捕获
logger = logging.getLogger('manga_translator')


class PipelineAbortError(asyncio.CancelledError):
    """内部停止信号：用于中止其他工作线程，但不应被当作用户取消。"""



class ConcurrentPipeline:
    """
    流水线并发处理器 - 真正的并行架构
    
    4个独立线程，每个拥有自己的事件循环，互不阻塞：
    1. 检测+OCR线程 → 完成后放入翻译队列和修复队列
    2. 翻译线程 → 批量处理翻译队列（HTTP 请求不会被 GPU 操作阻塞）
    3. 修复线程 → 处理修复队列（GPU 推理不会阻塞翻译）
    4. 渲染线程 → 翻译+修复完成后渲染出图
    
    batch_size 控制翻译批量大小（一次翻译多少张图片），
    同时也限制等待翻译的队列长度，避免 API 太慢时检测/OCR 无限堆积。
    
    使用 queue.Queue 和 threading.Lock 进行线程间通信和同步。
    """
    
    def __init__(self, translator_instance, batch_size: int = 3, max_workers: int = 4):
        """
        初始化并发流水线
        
        Args:
            translator_instance: MangaTranslator实例
            batch_size: 批量大小（一次翻译多少张图片）
            max_workers: 每个步骤的线程池大小
        """
        self.translator = translator_instance
        self.batch_size = batch_size
        
        # ✅ 为每个步骤创建独立的线程池，实现真正的并行处理
        # 每个线程拥有独立的事件循环，互不阻塞
        self._detection_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='DetectionThread')
        self._translation_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='TranslationThread')
        self._inpaint_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='InpaintThread')
        self._render_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='RenderThread')
        
        # 线程安全的队列
        self.translation_queue = queue.Queue(maxsize=max(1, batch_size))  # 翻译队列（带背压）
        self.inpaint_queue = queue.Queue()      # 修复队列
        self.render_queue = queue.Queue()       # 渲染队列
        
        # 结果存储 {image_name: ctx}
        # 使用线程锁保护共享数据
        self._lock = threading.Lock()
        self.translation_done = {}  # 翻译完成的ctx（包含翻译后的text_regions）
        self.inpaint_done = {}      # 修复完成的ctx（包含img_inpainted）
        self.pending_redo = set()   # 翻译过滤后需要重做修复的图片名（用于协调入渲染队列的时机）
        
        # 存储基础ctx（检测+OCR的结果），供翻译和修复使用
        self.base_contexts = {}     # {image_name: ctx}
        
        # 控制标志
        self.stop_workers = False
        self.detection_ocr_done = False  # 检测+OCR是否全部完成
        self.translation_thread_done = False  # 翻译线程是否已结束（不会再投递 redo 修复任务）
        self.has_critical_error = False  # 是否发生严重错误
        self.critical_error_msg = None   # 严重错误信息
        self.critical_error_exception = None  # 原始异常对象
        
        # 统计信息
        self.start_time = None
        self.total_images = 0
        self.stats = {
            'detection_ocr': 0,
            'translation': 0,
            'inpaint': 0,
            'rendering': 0
        }
        
        # 结果列表（线程安全）
        self._results = []
        self._published_skips = self._published_failures = 0
        self._results_lock = threading.Lock()
        
        # ✅ 线程安全的状态消息队列（用于向主线程报告关键日志）
        self._status_queue = queue.Queue()
        self.failed_images = set()
    
    def _emit_status(self, message: str):
        """向主线程发送状态消息（线程安全）"""
        self._status_queue.put(message)
    
    def _flush_status_to_logger(self):
        """将队列中的状态消息输出到 logger（在主线程调用）"""
        while not self._status_queue.empty():
            try:
                msg = self._status_queue.get_nowait()
                logger.info(msg)
            except queue.Empty:
                break

    def _record_failed_image(self, image_name: str | None):
        """记录已失败文件数，避免同一文件在多个阶段重复计数。"""
        normalized_name = str(image_name or "").strip()
        if not normalized_name:
            return
        with self._lock:
            self.failed_images.add(normalized_name)
    def _get_failed_count(self) -> int:
        with self._lock:
            return len(self.failed_images)

    def _publish_result(self, ctx):
        """Commit a terminal result and all progress counters in a single critical section."""
        with self._results_lock:
            self._results.append(ctx)
            self.stats["rendering"] = len(self._results)
            self._published_skips += int(bool(getattr(ctx, "skipped", False)))
            self._published_failures += int(bool(getattr(ctx, "translation_error", None)))

    def _progress_snapshot(self) -> tuple[int, int, int]:
        with self._results_lock:
            return self.stats["rendering"], self._published_failures, self._published_skips

    def _pop_translation_task(self, timeout: float):
        """从翻译队列取一个任务。"""
        image_name, config = self.translation_queue.get(timeout=timeout)
        with self._lock:
            ctx = self.base_contexts.get(image_name)
        if not ctx:
            logger.error(f"[Translation] Base context not found for {image_name}")
            return None
        return ctx, config

    def _should_translate_batch(self, batch: List[tuple]):
        """根据图片数判断当前批次是否应该立刻翻译。"""
        if not batch:
            return False, ""

        if len(batch) >= self.batch_size:
            return True, f'Batch is full ({len(batch)}/{self.batch_size} images)'

        if self.detection_ocr_done:
            return True, f'OCR completed, translating the remaining {len(batch)} images'

        return False, ""

    def _enqueue_translation_task(self, image_name: str, config):
        """
        向翻译队列提交任务。
        当翻译 API 过慢时，这里会形成背压，阻止检测/OCR 无限领先。
        """
        waited = False
        while not self.stop_workers:
            try:
                self.translation_queue.put((image_name, config), timeout=0.1)
                if waited:
                    logger.info(
                        f"[Detection+OCR] Translation queue has capacity again, resuming processing: {image_name} (queue: {self.translation_queue.qsize()}/{self.translation_queue.maxsize})"
                    )
                return
            except queue.Full:
                if not waited:
                    waited = True
                    logger.info(
                        f"[Detection+OCR] Translation queue is full, waiting for the translation thread to consume tasks ({self.translation_queue.qsize()}/{self.translation_queue.maxsize})"
                    )
                self._check_cancelled_or_raise('Detection+OCR', f'Waiting for translation queue capacity: {os.path.basename(image_name)}')

        raise RuntimeError('Concurrent pipeline has stopped; cannot enqueue translation tasks')

    def _check_cancelled_or_raise(self, stage: str, detail: str = ""):
        """统一取消检查：区分用户取消与内部停机。"""
        if self.has_critical_error:
            raise PipelineAbortError(self.critical_error_msg or 'Critical error in concurrent pipeline')

        try:
            self.translator._check_cancelled()
        except PipelineAbortError:
            self.stop_workers = True
            raise
        except asyncio.CancelledError:
            self.stop_workers = True
            message = f'[{stage}] Cancelled by user'
            if detail:
                message = f'{message}, {detail}'
            logger.warning(message)
            raise
    
    def _run_async_in_thread(self, coro):
        """在当前线程中创建事件循环并运行协程"""
        loop = self._create_worker_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(coro)
        finally:
            # 关闭事件循环前，先取消并回收所有挂起任务，避免 "Task was destroyed but it is pending!"
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            if pending:
                for task in pending:
                    task.cancel()
                with contextlib.suppress(Exception):
                    loop.run_until_complete(asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=1.0
                    ))

            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())

            if hasattr(loop, "shutdown_default_executor"):
                with contextlib.suppress(Exception):
                    loop.run_until_complete(loop.shutdown_default_executor())

            asyncio.set_event_loop(None)
            loop.close()

    def _create_worker_event_loop(self):
        """
        为工作线程创建事件循环。
        在 Windows 下优先使用 SelectorEventLoop，避免 Proactor 在线程场景下的兼容性问题。
        """
        if os.name == 'nt' and hasattr(asyncio, 'SelectorEventLoop'):
            try:
                return asyncio.SelectorEventLoop()
            except Exception as e:
                logger.warning(f"[Concurrent pipeline] Failed to create SelectorEventLoop, falling back to the default event loop: {e}")
        return asyncio.new_event_loop()
    
    def _detection_ocr_thread(self, file_paths: List[str], configs: List):
        """
        检测+OCR工作线程（在独立线程中运行）
        完成后将上下文放入翻译队列和修复队列
        """
        self._emit_status("[Detection+OCR] Thread started")
        try:
            self._run_async_in_thread(self._detection_ocr_async(file_paths, configs))
        finally:
            self._emit_status(f"[Detection+OCR] Thread completed ({self.stats['detection_ocr']}/{self.total_images})")
    
    async def _detection_ocr_async(self, file_paths: List[str], configs: List):
        """检测+OCR的异步实现"""
        self._check_cancelled_or_raise('Detection+OCR')
        
        logger.info(f"[Detection+OCR thread] Processing {len(file_paths)} images (loading in batches)")
        
        try:
            for idx, (file_path, config) in enumerate(zip(file_paths, configs)):
                self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')
                
                # 检查是否需要停止（其他线程出错）
                if self.stop_workers:
                    logger.warning(f"[Detection+OCR] Stop signal received, processed {idx}/{len(file_paths)} images")
                    break
                
                image = None
                ctx = None
                current_stage = 'preprocessing'
                try:
                    # 分批加载：只在需要时加载图片
                    current_stage = 'preprocessing'
                    logger.debug(f"[Detection+OCR] Loading image: {file_path}")
                    with open(file_path, 'rb') as f:
                        image = open_pil_image(f, eager=True)
                    image.name = file_path
                    
                    # 创建上下文
                    ctx = Context()
                    ctx.input = image
                    ctx.image_name = file_path
                    ctx.verbose = self.translator.verbose
                    ctx.save_quality = self.translator.save_quality
                    ctx.config = config
                    
                    logger.info(f"[Detection+OCR] Processing {idx+1}/{self.total_images}: {ctx.image_name}")
                    
                    # 检查取消
                    self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')
                    
                    # 预处理：上色、超分
                    if config.colorizer.colorizer.value != 'none':
                        current_stage = 'colorizing'
                        ctx.img_colorized = await self.translator._run_colorizer(config, ctx)
                    else:
                        ctx.img_colorized = ctx.input

                    # 检查取消
                    self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')

                    if config.upscale.upscale_ratio:
                        current_stage = 'upscaling'
                        ctx.upscaled = await self.translator._run_upscaling(config, ctx)
                    else:
                        ctx.upscaled = ctx.img_colorized

                    current_stage = 'preprocessing'
                    self.translator._save_editor_base_if_needed(ctx, config)

                    # 统一转换为 numpy
                    ctx.img_rgb, ctx.img_alpha = load_image(ctx.upscaled)
                    ctx.bubble_mask = None
                    
                    # 检查取消
                    self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')
                    
                    # 检测
                    current_stage = 'detection'
                    ctx.textlines, ctx.mask_raw, ctx.mask = await self.translator._run_detection(config, ctx)
                    
                    # 检查取消
                    self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')
                    
                    # OCR
                    current_stage = 'ocr'
                    ctx.textlines = await self.translator._run_ocr(config, ctx)
                    
                    # 检查取消
                    self._check_cancelled_or_raise('Detection+OCR', f'Processed {idx}/{len(file_paths)} images')
                    
                    # 文本行合并
                    if ctx.textlines:
                        current_stage = 'textline_merge'
                        ctx.text_regions = await self.translator._run_textline_merge(config, ctx)
                    
                    self.stats['detection_ocr'] += 1
                    # ✅ 发送状态日志（每完成一张图）
                    text_count = len(ctx.text_regions) if ctx.text_regions else 0
                    self._emit_status(f"[Detection+OCR] Completed {idx+1}/{self.total_images}: {os.path.basename(file_path)} ({text_count} text blocks)")
                    
                    # 保存图片尺寸
                    if hasattr(image, 'size'):
                        ctx.original_size = image.size
                    
                    ctx.input = image
                    
                    # 保存基础ctx
                    with self._lock:
                        self.base_contexts[ctx.image_name] = ctx
                    
                    # 放入翻译队列和修复队列
                    if ctx.text_regions:
                        # 保存原始 regions 引用集合,供翻译过滤后做差异检测
                        ctx._initial_region_ids = {id(r) for r in ctx.text_regions}
                        self._enqueue_translation_task(ctx.image_name, config)
                        self.inpaint_queue.put((ctx.image_name, config, False))
                        logger.info(f"[Detection+OCR] Queued {ctx.image_name} for translation and inpainting (translation queue size: {self.translation_queue.qsize()})")
                    else:
                        # 无文本，直接标记完成并放入渲染队列
                        with self._lock:
                            self.translation_done[ctx.image_name] = []
                            self.inpaint_done[ctx.image_name] = True
                        ctx.text_regions = []
                        self.render_queue.put((ctx, config))
                        logger.debug(f"[Detection+OCR] No text in {ctx.image_name}, queuing directly for rendering")
                    
                except Exception as e:
                    try:
                        error_msg = str(e)
                    except Exception:
                        error_msg = f'Unable to retrieve exception details (exception type: {type(e).__name__})'
                    
                    logger.error(f"[Detection+OCR] Failed: {error_msg}")
                    logger.error(traceback.format_exc())
                    if not self.translator.ignore_errors:
                        self.has_critical_error = True
                        self.critical_error_msg = f'Detection+OCR failed: {error_msg}'
                        self.critical_error_exception = e
                        self.stop_workers = True
                        break

                    failed_ctx = ctx or Context()
                    if image is not None and getattr(failed_ctx, 'input', None) is None:
                        failed_ctx.input = image
                    failed_ctx.image_name = getattr(failed_ctx, 'image_name', None) or file_path
                    failed_ctx.config = config
                    failed_ctx.text_regions = []
                    failed_ctx = self.translator._mark_context_failure(failed_ctx, e, stage=current_stage)
                    self._record_failed_image(failed_ctx.image_name)

                    with self._lock:
                        self.base_contexts[failed_ctx.image_name] = failed_ctx
                        self.translation_done[failed_ctx.image_name] = []
                        self.inpaint_done[failed_ctx.image_name] = True

                    self.stats['detection_ocr'] += 1
                    self._emit_status(f"[Detection+OCR] Skipping failed file {idx+1}/{self.total_images}: {os.path.basename(file_path)}")
                    self.render_queue.put((failed_ctx, config))
                    continue
                except PipelineAbortError:
                    logger.info(f"[Detection+OCR] Stopped due to an internal stop signal: {os.path.basename(file_path)}")
                    break
        except PipelineAbortError:
            self.stop_workers = True
        except asyncio.CancelledError:
            self.stop_workers = True
            raise
        finally:
            # 标记检测+OCR全部完成
            self.detection_ocr_done = True
            logger.info("[Detection+OCR thread] Processing completed")
    
    def _translation_thread(self):
        """翻译工作线程（在独立线程中运行）"""
        self._emit_status("[Translation] Thread started")
        try:
            self._run_async_in_thread(self._translation_async())
        finally:
            logger.info(f"[Translation thread] Thread completed ({self.stats['translation']}/{self.total_images})")
            self._emit_status(f"[Translation] Thread completed ({self.stats['translation']}/{self.total_images})")
    
    async def _translation_async(self):
        """翻译的异步实现"""
        batch = []
        try:
            self._check_cancelled_or_raise('Translation')
            logger.info(f"[Translation thread] Started, batch size: {self.batch_size}")
            
            while not self.stop_workers:
                try:
                    self._check_cancelled_or_raise('Translation', f"Completed {self.stats['translation']}/{self.total_images}")

                    if self.has_critical_error:
                        logger.warning(f"[Translation] Critical error detected, stopping translation (completed {self.stats['translation']}/{self.total_images})")
                        break
                    
                    # 从队列获取任务（非阻塞）
                    try:
                        task = self._pop_translation_task(timeout=0.1)
                        if task:
                            ctx, config = task
                            batch.append((ctx, config))
                    except queue.Empty:
                        if not batch:
                            if self.detection_ocr_done and self.translation_queue.empty():
                                break
                            if self.has_critical_error:
                                logger.warning("[Translation] Critical error detected, stopping wait")
                                break
                            continue
                    
                    # 收集更多图片直到达到 batch_size
                    while len(batch) < self.batch_size:
                        try:
                            task = self._pop_translation_task(timeout=0.05)
                            if task:
                                ctx, config = task
                                batch.append((ctx, config))
                        except queue.Empty:
                            break
                    
                    # 判断是否应该翻译当前批次
                    should_translate, reason = self._should_translate_batch(batch)

                    if should_translate:
                        logger.info(f"[Translation] {reason}, starting translation ({len(batch)} images)")
                        await self._process_translation_batch(batch)
                        batch = []
                    
                except PipelineAbortError:
                    logger.info("[Translation] Stopped due to an internal stop signal")
                    break
                except asyncio.CancelledError:
                    self.stop_workers = True
                    raise
                except Exception as e:
                    try:
                        error_msg = str(e)
                    except Exception:
                        error_msg = f'Unable to retrieve exception details (exception type: {type(e).__name__})'
                    
                    logger.error(f"[Translation thread] Error: {error_msg}")
                    logger.error(traceback.format_exc())
                    self.has_critical_error = True
                    self.critical_error_msg = f'Translation thread error: {error_msg}'
                    self.critical_error_exception = e
                    self.stop_workers = True
                    break
            
            # 处理剩余批次
            if batch and not self.stop_workers:
                logger.info(f"[Translation] Translating the remaining {len(batch)} images")
                await self._process_translation_batch(batch)
            
            if self.stats['translation'] >= self.total_images:
                logger.info(f"[Translation thread] All images translated ({self.stats['translation']}/{self.total_images})")
        except PipelineAbortError:
            self.stop_workers = True
        finally:
            self.translation_thread_done = True
            logger.info("[Translation thread] Stopped")
    
    async def _process_translation_batch(self, batch: List[tuple]):
        """处理一个翻译批次"""
        if not batch:
            return
        if len(batch) == 1:
            return await self._translate_segment(batch)
        for start, end in slice_batch_indices(
            [(ctx.image_name, config) for ctx, config in batch],
            len(batch),
            self.translator._resume_context_pages,
            self.translator._resume_context_order,
            source_order=getattr(self.translator, "_plan_source_order", None),
        ):
            await self._translate_segment(batch[start:end])

    async def _translate_segment(self, batch: List[tuple]):
        self.translator._append_resume_context_before(batch[0][0].image_name)
        
        logger.info(f"[Translation] Translating a batch of {len(batch)} images")
        
        try:
            self._check_cancelled_or_raise('Translation', f'Translating a batch of {len(batch)} images')
            # 直接调用翻译（已经在独立线程的事件循环中）
            translated_batch = await self.translator._batch_translate_contexts(batch, len(batch))
            self._check_cancelled_or_raise('Translation', f'Translating a batch of {len(batch)} images')
            
            self.stats['translation'] += len(batch)
            # ✅ 发送状态日志
            self._emit_status(f"[Translation] Batch completed ({self.stats['translation']}/{self.total_images})")
            
            ready_to_render = 0
            redo_tasks = []  # 锁外推送，避免锁内阻塞 queue.put
            for ctx, config in translated_batch:
                # 计算翻译过滤是否剔除了 region（仅对成功翻译的 ctx 适用）
                has_filtered = False
                filtered_count = 0
                if not getattr(ctx, 'translation_error', None):
                    initial_ids = getattr(ctx, '_initial_region_ids', None)
                    if initial_ids:
                        final_ids = {id(r) for r in (ctx.text_regions or [])}
                        filtered_ids = initial_ids - final_ids
                        has_filtered = bool(filtered_ids)
                        filtered_count = len(filtered_ids)

                with self._lock:
                    self.translation_done[ctx.image_name] = ctx.text_regions
                    if ctx.image_name in self.base_contexts:
                        self.base_contexts[ctx.image_name].text_regions = ctx.text_regions

                    if has_filtered:
                        # 翻译过滤掉了 region，标记待重做。首跑可能还没完成，也可能已完成。
                        # 修复线程首跑分支会因 pending_redo 存在而跳过入渲染，
                        # redo 任务被处理时再入渲染队列。
                        self.pending_redo.add(ctx.image_name)
                        redo_tasks.append((ctx.image_name, config))
                        logger.info(f"[Translation] {ctx.image_name}: filtered out {filtered_count} regions; inpainting will run again")
                    elif ctx.image_name in self.inpaint_done:
                        # 无差异 + 修复首跑已完成 → 立即入渲染队列
                        self.render_queue.put((ctx, config))
                        ready_to_render += 1
                        logger.info(f"[Translation] Translation and inpainting completed for {ctx.image_name}, immediately queuing for rendering")

            # 锁外推送 redo 任务到修复队列
            for image_name, config in redo_tasks:
                self.inpaint_queue.put((image_name, config, True))

            if ready_to_render > 0:
                logger.info(f"[Translation] Immediately queued {ready_to_render}/{len(batch)} images in the batch for rendering")
            if redo_tasks:
                logger.info(f"[Translation] {len(redo_tasks)}/{len(batch)} images in the batch require inpainting again")
            if ready_to_render == 0 and not redo_tasks:
                logger.debug(f"[Translation] Inpainting completed for 0/{len(batch)} images in the batch; waiting for inpainting to finish before queuing for rendering")
            
        except PipelineAbortError:
            self.stop_workers = True
            raise
        except asyncio.CancelledError:
            self.stop_workers = True
            raise
        except Exception as e:
            try:
                error_msg = str(e)
            except Exception as str_error:
                error_msg = f'Unable to retrieve exception details (string conversion error: {type(str_error).__name__})'
                logger.error(f"[Translation] Failed to convert exception to string: {str_error}")
            
            logger.error(f"[Translation] Batch failed: {error_msg}")
            logger.error(f"[Translation] Exception type: {type(e).__name__}")
            logger.error(traceback.format_exc())

            self.stats['translation'] += len(batch)
            self._emit_status(f"[Translation] Skipping failed batch ({self.stats['translation']}/{self.total_images})")

            for ctx, config in batch:
                self.translator._mark_context_failure(ctx, e, stage='translation')
                self._record_failed_image(ctx.image_name)
                with self._lock:
                    self.translation_done[ctx.image_name] = []
                    if ctx.image_name in self.base_contexts:
                        self.base_contexts[ctx.image_name].text_regions = []
                    if self.translator.ignore_errors and ctx.image_name in self.inpaint_done:
                        self.render_queue.put((ctx, config))
                ctx.text_regions = []

            if not self.translator.ignore_errors:
                self.has_critical_error = True
                self.critical_error_msg = f'Translation batch failed: {error_msg}'
                self.critical_error_exception = e
                self.stop_workers = True
    
    def _inpaint_thread(self):
        """修复工作线程（在独立线程中运行）"""
        self._emit_status("[Inpainting] Thread started")
        try:
            self._run_async_in_thread(self._inpaint_async())
        finally:
            self._emit_status(f"[Inpainting] Thread completed ({self.stats['inpaint']}/{self.total_images})")
    
    async def _inpaint_async(self):
        """修复的异步实现"""
        self._check_cancelled_or_raise('Inpainting')
        
        logger.info("[Inpainting thread] Started")
        
        inpaint_count = 0
        
        try:
            while not self.stop_workers:
                current_stage = 'inpainting'
                image_name = None
                config = None
                ctx = None
                is_redo = False
                try:
                    self._check_cancelled_or_raise('Inpainting', f'Completed {inpaint_count}/{self.total_images}')

                    if self.has_critical_error:
                        logger.warning(f"[Inpainting] Critical error detected, stopping inpainting (completed {inpaint_count}/{self.total_images})")
                        break
                    
                    # 检查是否完成所有任务。
                    # 翻译线程可能在首轮修复队列清空后才发现 region 被过滤，
                    # 并投递 redo 修复任务；必须等翻译线程结束后才可退出。
                    if (
                        self.detection_ocr_done
                        and self.translation_thread_done
                        and self.inpaint_queue.empty()
                    ):
                        await asyncio.sleep(0.5)
                        self._check_cancelled_or_raise('Inpainting', f'Completed {inpaint_count}/{self.total_images}')
                        if self.translation_thread_done and self.inpaint_queue.empty():
                            logger.info(f"[Inpainting thread] All tasks completed ({inpaint_count}/{self.total_images})")
                            break
                    
                    # 尝试获取任务
                    try:
                        image_name, config, is_redo = self.inpaint_queue.get(timeout=1.0)
                    except queue.Empty:
                        if self.has_critical_error:
                            logger.warning("[Inpainting] Critical error detected, stopping wait")
                            break
                        continue

                    with self._lock:
                        ctx = self.base_contexts.get(image_name)
                    if not ctx:
                        logger.error(f"[Inpainting] Base context not found for {image_name}")
                        continue

                    if is_redo:
                        logger.info(f"[Inpainting] Running again after filtering: {ctx.image_name} (remaining regions: {len(ctx.text_regions) if ctx.text_regions else 0})")
                        # 清除旧 mask 让 _run_mask_refinement 基于过滤后的 regions 重新生成
                        ctx.mask = None
                    else:
                        logger.info(f"[Inpainting] Processing: {ctx.image_name}")

                    if getattr(ctx, 'translation_error', None):
                        self._record_failed_image(ctx.image_name)
                        with self._lock:
                            self.inpaint_done[ctx.image_name] = True
                            self.pending_redo.discard(ctx.image_name)
                            if ctx.image_name in self.translation_done:
                                self.render_queue.put((ctx, config))
                        if not is_redo:
                            self.stats['inpaint'] += 1
                            inpaint_count += 1
                            self._emit_status(f"[Inpainting] Skipping failed file {inpaint_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")
                        continue

                    # Mask refinement
                    if ctx.mask is None and ctx.text_regions:
                        current_stage = 'mask-generation'
                        self._check_cancelled_or_raise('Inpainting', f'Processing {os.path.basename(ctx.image_name)}')
                        ctx.mask = await self.translator._run_mask_refinement(config, ctx)
                        self._check_cancelled_or_raise('Inpainting', f'Processing {os.path.basename(ctx.image_name)}')

                    # Inpainting
                    if ctx.text_regions:
                        current_stage = 'inpainting'
                        self._check_cancelled_or_raise('Inpainting', f'Processing {os.path.basename(ctx.image_name)}')
                        ctx.img_inpainted = await self.translator._run_inpainting(config, ctx)
                        self._check_cancelled_or_raise('Inpainting', f'Processing {os.path.basename(ctx.image_name)}')

                    if not is_redo:
                        self.stats['inpaint'] += 1
                        inpaint_count += 1
                        self._emit_status(f"[Inpainting] Completed {inpaint_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")
                    else:
                        self._emit_status(f"[Inpainting] Repeat run completed: {os.path.basename(ctx.image_name)}")

                    # 标记修复完成
                    with self._lock:
                        self.inpaint_done[ctx.image_name] = True

                        if is_redo:
                            # 重做后翻译必已完成，且差异已确认。无条件入渲染队列。
                            self.pending_redo.discard(ctx.image_name)
                            render_ctx = self.base_contexts.get(ctx.image_name)
                            if render_ctx:
                                # text_regions 此时已是翻译过滤后的版本（翻译线程已写回）
                                self.render_queue.put((render_ctx, config))
                                logger.info(f"[Inpainting] Repeat run completed for {ctx.image_name}, queuing for rendering")
                            else:
                                logger.error(f"[Inpainting] Base context not found for {ctx.image_name}")
                        elif ctx.image_name in self.pending_redo:
                            # 翻译已确认有过滤，正在等 redo 任务被处理，首跑完成不入队
                            logger.info(f"[Inpainting] First run completed for {ctx.image_name}, waiting to run again")
                        elif ctx.image_name in self.translation_done:
                            # 翻译已完成且无 region 被过滤，加入渲染队列
                            render_ctx = self.base_contexts.get(ctx.image_name)
                            if render_ctx:
                                translated_regions = self.translation_done.get(ctx.image_name)
                                if isinstance(translated_regions, (list, tuple)):
                                    render_ctx.text_regions = translated_regions
                                elif translated_regions:
                                    logger.warning(f"[Inpainting] Unexpected translation result type for {ctx.image_name}: {type(translated_regions)}, using an empty list")
                                    render_ctx.text_regions = []
                                else:
                                    render_ctx.text_regions = []
                                self.render_queue.put((render_ctx, config))
                                logger.info(f"[Inpainting] Translation and inpainting completed for {ctx.image_name}, queuing for rendering")
                            else:
                                logger.error(f"[Inpainting] Base context not found for {ctx.image_name}")
                    
                except Exception as e:
                    try:
                        error_msg = str(e)
                    except Exception:
                        error_msg = f'Unable to retrieve exception details (exception type: {type(e).__name__})'
                    
                    logger.error(f"[Inpainting thread] Error: {error_msg}")
                    logger.error(traceback.format_exc())
                    if not self.translator.ignore_errors:
                        self.has_critical_error = True
                        self.critical_error_msg = f'Inpainting thread error: {error_msg}'
                        self.critical_error_exception = e
                        self.stop_workers = True
                        break

                    if ctx is None:
                        ctx = Context()
                        ctx.image_name = image_name
                        ctx.config = config
                    ctx = self.translator._mark_context_failure(ctx, e, stage=current_stage)
                    self._record_failed_image(ctx.image_name)
                    ctx.text_regions = []

                    with self._lock:
                        self.inpaint_done[ctx.image_name] = True
                        if ctx.image_name in self.base_contexts:
                            self.base_contexts[ctx.image_name] = ctx
                        if is_redo:
                            # redo 失败：清除 pending_redo，直接推渲染队列
                            self.pending_redo.discard(ctx.image_name)
                            self.render_queue.put((ctx, config))
                        else:
                            # 首跑失败：若已被翻译标为待重做，则让 redo 任务统一推渲染
                            if (ctx.image_name not in self.pending_redo
                                    and ctx.image_name in self.translation_done):
                                self.render_queue.put((ctx, config))

                    if not is_redo:
                        self.stats['inpaint'] += 1
                        inpaint_count += 1
                        self._emit_status(f"[Inpainting] Skipping failed file {inpaint_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")
                    else:
                        self._emit_status(f"[Inpainting] Repeat run failed: {os.path.basename(ctx.image_name)}")
                    continue
                except PipelineAbortError:
                    logger.info("[Inpainting] Stopped due to an internal stop signal")
                    break
        except PipelineAbortError:
            self.stop_workers = True
        except asyncio.CancelledError:
            self.stop_workers = True
            raise
        finally:
            logger.info("[Inpainting thread] Stopped")
    
    def _render_thread(self):
        """渲染工作线程（在独立线程中运行）"""
        self._emit_status("[Rendering] Thread started")
        try:
            self._run_async_in_thread(self._render_async())
        finally:
            self._emit_status(f"[Rendering] Thread completed ({self.stats['rendering']}/{self.total_images})")
    
    async def _render_async(self):
        """渲染的异步实现"""
        self._check_cancelled_or_raise('Rendering')
        
        logger.info("[Rendering thread] Started")
        
        rendered_count = 0
        
        try:
            while not self.stop_workers or rendered_count < self.total_images:
                ctx = None
                config = None
                try:
                    self._check_cancelled_or_raise('Rendering', f'Completed {rendered_count}/{self.total_images}')

                    if self.has_critical_error:
                        logger.warning(f"[Rendering] Critical error detected, stopping rendering (completed {rendered_count}/{self.total_images})")
                        break
                    
                    # 尝试获取任务
                    try:
                        ctx, config = self.render_queue.get(timeout=1.0)
                    except queue.Empty:
                        # 检查是否应该退出
                        if self.stop_workers:
                            logger.info(f"[Rendering] Stop signal received, rendered {rendered_count}/{self.total_images} images")
                            break
                        if rendered_count >= self.total_images:
                            break
                        if self.has_critical_error:
                            logger.warning("[Rendering] Critical error detected, stopping wait")
                            break
                        continue
                    
                    logger.info(f"[Rendering] Retrieved task from queue: {ctx.image_name} (remaining in queue: {self.render_queue.qsize()})")
                    
                    # 验证ctx
                    with self._lock:
                        verified_ctx = self.base_contexts.get(ctx.image_name)
                    if not verified_ctx:
                        logger.error(f"[Rendering] Base context not found for {ctx.image_name}, skipping")
                        continue
                    
                    ctx = verified_ctx
                    logger.info(f"[Rendering] Processing: {ctx.image_name}")

                    if getattr(ctx, 'translation_error', None):
                        self._record_failed_image(ctx.image_name)
                        self._publish_result(ctx)
                        rendered_count += 1
                        self._emit_status(f"[Rendering] Skipping failed file {rendered_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")

                        if hasattr(self.translator, '_notify_file_failed'):
                            self.translator._notify_file_failed(ctx)
                        self.translator._cleanup_context_memory(ctx, keep_result=True)
                        with self._lock:
                            if ctx.image_name in self.base_contexts:
                                del self.base_contexts[ctx.image_name]
                        continue
                    
                    # 检查渲染所需的数据是否完整
                    if not hasattr(ctx, 'img_rgb') or ctx.img_rgb is None:
                        logger.error("[Rendering] ctx.img_rgb is None, cannot render! Skipping this image")
                        ctx = self.translator._mark_context_failure(ctx, RuntimeError('Missing original image data'), stage='rendering')
                        self._record_failed_image(ctx.image_name)
                        self._publish_result(ctx)
                        rendered_count += 1
                        self._emit_status(f"[Rendering] Skipping failed file {rendered_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")
                        if hasattr(self.translator, '_notify_file_failed'):
                            self.translator._notify_file_failed(ctx)
                        self.translator._cleanup_context_memory(ctx, keep_result=True)
                        with self._lock:
                            if ctx.image_name in self.base_contexts:
                                del self.base_contexts[ctx.image_name]
                        continue
                    
                    # Rendering may release context arrays; retain the generated sidecar image.
                    inpainted_snapshot = None
                    if (
                        (self.translator.save_text or self.translator.text_output_file)
                        and getattr(ctx, 'img_inpainted', None) is not None
                        and getattr(ctx, 'mask', None) is not None
                        and np.any(ctx.mask)
                    ):
                        inpainted_snapshot = np.copy(ctx.img_inpainted)
                        logger.debug("[Rendering] Backed up the inpainted image for saving")
                    
                    if not ctx.text_regions:
                        from .generic import dump_image
                        ctx.result = dump_image(ctx.input, ctx.img_rgb, ctx.img_alpha)
                    else:
                        self._check_cancelled_or_raise('Rendering', f'Processing {os.path.basename(ctx.image_name)}')
                        ctx.img_rendered = await self.translator._run_text_rendering(config, ctx)
                        self._check_cancelled_or_raise('Rendering', f'Processing {os.path.basename(ctx.image_name)}')
                        from .generic import dump_image
                        ctx.result = dump_image(
                            ctx.input,
                            ctx.img_rendered,
                            ctx.img_alpha,
                            mask=ctx.mask,
                            render_alpha=getattr(ctx, 'img_render_alpha', None),
                        )
                    
                    # 保存
                    if ctx.result is not None:
                        logger.info(f"[Rendering] ctx.result set, type: {type(ctx.result)}")
                        
                        try:
                            if hasattr(self.translator, '_current_save_info') and self.translator._current_save_info:
                                save_info = self.translator._current_save_info
                                
                                if inpainted_snapshot is not None:
                                    try:
                                        saved_inpainted_path = self.translator._save_inpainted_image(
                                            ctx.image_name,
                                            inpainted_snapshot,
                                        )
                                        if saved_inpainted_path is None:
                                            raise OSError(
                                                f"Failed to write inpainted image: {ctx.image_name}"
                                            )
                                    finally:
                                        inpainted_snapshot = None
                                
                                # 保存翻译结果和导出PSD
                                saved = self.translator._save_and_cleanup_context(ctx, save_info, config, "CONCURRENT")
                                if not saved or getattr(ctx, "translation_error", None):
                                    ctx.success = False
                                    self._record_failed_image(ctx.image_name)
                                elif (not ctx.skipped and (self.translator.save_text or self.translator.text_output_file)
                                      and ctx.text_regions is not None):
                                    if not self.translator._save_text_to_file(ctx.image_name, ctx, config):
                                        raise OSError("Failed to save project JSON")
                            else:
                                ctx.success = True
                        except Exception as save_err:
                            logger.error(f"[Rendering] Failed to save {os.path.basename(ctx.image_name)}: {save_err}")
                            logger.error(traceback.format_exc())
                            ctx = self.translator._mark_context_failure(ctx, save_err, stage='saving')
                            self._record_failed_image(ctx.image_name)
                    else:
                        self.translator._mark_context_failure(ctx, RuntimeError("Empty render result"), stage="rendering")
                        self._record_failed_image(ctx.image_name)
                    
                    # Publish completion after saving, so progress and callbacks agree.
                    self._publish_result(ctx)
                    rendered_count += 1
                    self._emit_status(f"[Rendering] Completed {rendered_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")

                    if hasattr(self.translator, '_notify_file_completed'):
                        self.translator._notify_file_completed(ctx)
                    if hasattr(self.translator, '_notify_file_failed'):
                        self.translator._notify_file_failed(ctx)

                    # 清理内存 - 调用统一清理函数
                    logger.debug(f"[Rendering] Releasing memory: {ctx.image_name}")
                    self.translator._cleanup_context_memory(ctx, keep_result=True)

                    # 清理base_contexts
                    with self._lock:
                        if ctx.image_name in self.base_contexts:
                            del self.base_contexts[ctx.image_name]
                            logger.debug(f"[Rendering] Cleared base context for {ctx.image_name}")
                    
                except Exception as e:
                    try:
                        error_msg = str(e)
                    except Exception:
                        error_msg = f'Unable to retrieve exception details (exception type: {type(e).__name__})'
                    
                    logger.error(f"[Rendering thread] Error: {error_msg}")
                    logger.error(traceback.format_exc())
                    if not self.translator.ignore_errors:
                        self.has_critical_error = True
                        self.critical_error_msg = f'Rendering thread error: {error_msg}'
                        self.critical_error_exception = e
                        self.stop_workers = True
                        break

                    if ctx is not None:
                        ctx = self.translator._mark_context_failure(ctx, e, stage='rendering')
                        self._record_failed_image(ctx.image_name)
                        self._publish_result(ctx)
                        rendered_count += 1
                        self._emit_status(f"[Rendering] Skipping failed file {rendered_count}/{self.total_images}: {os.path.basename(ctx.image_name)}")
                        if hasattr(self.translator, '_notify_file_failed'):
                            self.translator._notify_file_failed(ctx)
                        self.translator._cleanup_context_memory(ctx, keep_result=True)
                        with self._lock:
                            if ctx.image_name in self.base_contexts:
                                del self.base_contexts[ctx.image_name]
                        continue

                    self.has_critical_error = True
                    self.critical_error_msg = f'Rendering thread error: {error_msg}'
                    self.critical_error_exception = e
                    self.stop_workers = True
                    break
                except PipelineAbortError:
                    logger.info("[Rendering] Stopped due to an internal stop signal")
                    break
        except PipelineAbortError:
            self.stop_workers = True
        except asyncio.CancelledError:
            self.stop_workers = True
            raise
        finally:
            logger.info("[Rendering thread] Stopped")
    
    async def process_batch(
        self,
        file_paths: List[str],
        configs: List,
        *,
        progress_offset: int = 0,
        progress_total: int | None = None,
        skipped_count: int = 0,
    ) -> List[Context]:
        """Run the concurrent pipeline for the backend-planned pending inputs."""
        self.total_images = len(file_paths)
        self.start_time = datetime.now(timezone.utc)
        
        logger.info(f"[Concurrent pipeline] Processing {self.total_images} images")
        logger.info("[Concurrent pipeline] Parallel mode: 4 independent threads (detection+OCR / translation / inpainting / rendering)")
        
        # 重置统计
        for key in self.stats:
            self.stats[key] = 0
        self.translation_done.clear()
        self.inpaint_done.clear()
        self.pending_redo.clear()
        self.base_contexts.clear()
        self.failed_images.clear()
        self.detection_ocr_done = False
        self.translation_thread_done = False
        self.stop_workers = False
        self.has_critical_error = False
        self.critical_error_msg = None
        self.critical_error_exception = None
        self._results = []
        self._published_skips = self._published_failures = 0
        
        # 将 stop_workers 纳入统一取消回调，确保 in-flight API 也能尽快响应停止
        original_cancel_callback = getattr(self.translator, "_cancel_check_callback", None)
        if hasattr(self.translator, "set_cancel_check_callback"):
            def _pipeline_cancel_check():
                if self.has_critical_error:
                    raise PipelineAbortError(self.critical_error_msg or 'Critical error in concurrent pipeline')
                if original_cancel_callback:
                    try:
                        if bool(original_cancel_callback()):
                            return True
                    except Exception as e:
                        logger.debug(f"[Concurrent pipeline] External cancellation callback raised an exception (safe to ignore): {e}")
                if self.stop_workers:
                    raise PipelineAbortError('Concurrent pipeline stopped')
                return False
            self.translator.set_cancel_check_callback(_pipeline_cancel_check)
        
        # 提交4个独立线程任务
        futures = [
            self._detection_executor.submit(self._detection_ocr_thread, file_paths, configs),
            self._translation_executor.submit(self._translation_thread),
            self._inpaint_executor.submit(self._inpaint_thread),
            self._render_executor.submit(self._render_thread),
        ]
        
        try:
            # 等待所有线程完成（在外部循环中检查以便响应取消）
            last_rendered = 0
            while True:
                done, not_done = wait(futures, timeout=0.5)
                
                # ✅ 刷新子线程的状态日志到主线程
                self._flush_status_to_logger()
                self._check_cancelled_or_raise('Concurrent pipeline')
                
                # ✅ 报告进度（如果渲染数有变化）
                current_rendered, current_failed, runtime_skipped = self._progress_snapshot()
                if current_rendered > last_rendered:
                    try:
                        runtime_skipped += skipped_count
                        completed = progress_offset + current_rendered
                        total = progress_total if progress_total is not None else progress_offset + self.total_images
                        await self.translator._report_progress(
                            f"batch:1:{completed}:{total}:{current_failed}:{runtime_skipped}"
                        )
                    except Exception:
                        pass
                    last_rendered = current_rendered
                
                if len(not_done) == 0:
                    break
                # 检查是否有异常
                for f in done:
                    if f.exception():
                        raise f.exception()
                # 让出控制权，检查取消
                await asyncio.sleep(0)
                
        except PipelineAbortError as e:
            logger.info(f"[Concurrent pipeline] Stopped waiting due to an internal stop signal: {e}")
            self.stop_workers = True
            done, not_done = wait(futures, timeout=10.0)
            self._flush_status_to_logger()
            if not_done:
                thread_names = []
                for i, future in enumerate(futures):
                    if future in not_done:
                        names = ['Detection+OCR', 'Translation', 'Inpainting', 'Rendering']
                        thread_names.append(names[i])
                logger.warning(f"[Concurrent pipeline] {len(not_done)} threads failed to stop within 10 seconds: {', '.join(thread_names)}")
            else:
                logger.info("[Concurrent pipeline] All threads stopped")
        except asyncio.CancelledError:
            # 用户取消了任务
            logger.info("[Concurrent pipeline] Cancellation signal received")
            self.stop_workers = True
            # 等待所有线程停止（最多等待10秒）
            logger.info("[Concurrent pipeline] Waiting for all threads to stop...")
            done, not_done = wait(futures, timeout=10.0)
            self._flush_status_to_logger()
            if not_done:
                # 显示哪些线程没有停止
                thread_names = []
                for i, future in enumerate(futures):
                    if future in not_done:
                        names = ['Detection+OCR', 'Translation', 'Inpainting', 'Rendering']
                        thread_names.append(names[i])
                logger.warning(f"[Concurrent pipeline] {len(not_done)} threads failed to stop within 10 seconds: {', '.join(thread_names)}")
            else:
                logger.info("[Concurrent pipeline] All threads stopped")
            raise
        except Exception as e:
            logger.error(f"[Concurrent pipeline] Error: {e}")
            logger.error(traceback.format_exc())
            self.stop_workers = True
            raise
        finally:
            self.stop_workers = True
            if hasattr(self.translator, "set_cancel_check_callback"):
                self.translator.set_cancel_check_callback(original_cancel_callback)
            # 关闭所有线程池
            for executor in [self._detection_executor, self._translation_executor, 
                           self._inpaint_executor, self._render_executor]:
                if executor:
                    executor.shutdown(wait=False)
        
        # 检查是否有严重错误
        if self.has_critical_error:
            error_msg = self.critical_error_msg or 'Unknown error'
            logger.error(f"[Concurrent pipeline] Processing failed: {error_msg}")
            if self.critical_error_exception:
                raise self.critical_error_exception
            else:
                raise RuntimeError(f'Concurrent pipeline processing failed: {error_msg}')
        
        # 统计
        elapsed = (datetime.now(timezone.utc) - self.start_time).total_seconds()
        logger.info("[Concurrent pipeline] Completed!")
        logger.info(f"  Total time: {elapsed:.2f}s")
        logger.info(f"  Average time: {elapsed/self.total_images:.2f}s/image")
        logger.info(f"  Processing statistics: detection+OCR={self.stats['detection_ocr']}, translation={self.stats['translation']}, inpainting={self.stats['inpaint']}, rendering={self.stats['rendering']}")
        
        return self._results
