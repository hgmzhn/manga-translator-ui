import _bootstrap  # noqa: F401, I001

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from manga_translator.utils.concurrent_pipeline import ConcurrentPipeline


class _ProgressTranslator:
    def __init__(self):
        self._cancel_check_callback = None
        self.progress_events = []

    def _check_cancelled(self):
        return None

    def set_cancel_check_callback(self, callback):
        self._cancel_check_callback = callback

    async def _report_progress(self, state):
        self.progress_events.append(state)


def test_slow_output_cannot_accumulate_an_entire_folder_of_no_text_pages(tmp_path):
    from PIL import Image

    from manga_translator.config import Colorizer
    from manga_translator.manga_translator import MangaTranslator

    files = [str(tmp_path / f"{i}.png") for i in range(24)]
    for path in files:
        Image.new("RGB", (16, 16)).save(path)
    translator = MangaTranslator(params={"translator": "none", "use_gpu": False, "save_text": False})
    translator._current_save_info = {"output_folder": str(tmp_path / "out")}
    config = SimpleNamespace(
        colorizer=SimpleNamespace(colorizer=Colorizer.none),
        upscale=SimpleNamespace(upscale_ratio=None),
    )
    all_loaded = threading.Event()
    detected, saved = [], []
    outstanding = []

    async def detect(_config, ctx):
        detected.append(ctx.image_name)
        if len(detected) == len(files):
            all_loaded.set()
        return [], None, None

    async def ocr(_config, ctx):
        return []

    def save(ctx, *_):
        if not saved:
            all_loaded.wait(0.5)
        outstanding.append(len(detected) - len(saved))
        saved.append(ctx.image_name)
        ctx.result = None
        ctx.success = True
        return True

    translator._run_detection = detect
    translator._run_ocr = ocr
    translator._save_and_cleanup_context = save
    translator._cleanup_gpu_memory = lambda: None
    pipeline = ConcurrentPipeline(translator, batch_size=3)
    results = asyncio.run(pipeline.process_batch(files, [config] * len(files)))
    assert saved == files
    assert len(results) == len(files)
    assert max(outstanding) <= 2 * pipeline.batch_size
    assert all(ctx.input is None and ctx.img_rgb is None for ctx in results)


def test_cancel_wakes_detection_while_waiting_for_a_slow_save():
    translator = _ProgressTranslator()
    pipeline = ConcurrentPipeline(translator, batch_size=2)
    pipeline.base_contexts.update({str(i): object() for i in range(pipeline._context_limit)})

    def cancel():
        raise asyncio.CancelledError

    translator._check_cancelled = cancel
    with pytest.raises(asyncio.CancelledError):
        pipeline._wait_for_capacity()
    assert pipeline.stop_workers


def test_concurrent_pipeline_reports_render_progress():
    translator = _ProgressTranslator()
    pipeline = ConcurrentPipeline(translator, batch_size=1)
    pipeline._detection_ocr_thread = lambda *_args: None
    pipeline._translation_thread = lambda: None
    pipeline._inpaint_thread = lambda: None

    def render_one():
        time.sleep(0.7)
        pipeline._publish_result(SimpleNamespace(skipped=False))
    pipeline._render_thread = render_one
    asyncio.run(pipeline.process_batch(["image.png"], [None]))
    assert translator.progress_events == ["batch:1:1:1:0:0"]



def test_concurrent_pipeline_includes_last_page_race_skip_in_final_progress():
    translator = _ProgressTranslator()
    pipeline = ConcurrentPipeline(translator, batch_size=1)
    pipeline._detection_ocr_thread = lambda *_args: None
    pipeline._translation_thread = lambda: None
    pipeline._inpaint_thread = lambda: None

    def render():
        pipeline._publish_result(SimpleNamespace(translation_error="bad page"))
        pipeline._publish_result(SimpleNamespace(skipped=True))

    pipeline._render_thread = render
    asyncio.run(pipeline.process_batch(["a.png", "b.png"], [None, None]))
    assert translator.progress_events[-1] == "batch:1:2:2:1:1"


if __name__ == "__main__":
    test_concurrent_pipeline_reports_render_progress()
    print("concurrent pipeline progress test passed")
