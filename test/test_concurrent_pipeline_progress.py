import _bootstrap  # noqa: F401, I001

import asyncio
import threading
import time
from pathlib import Path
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


@pytest.mark.parametrize("text_interval", [0, 5])
def test_slow_output_bounds_no_text_pages_without_starving_partial_batches(tmp_path, text_interval):
    from PIL import Image

    from manga_translator.config import Colorizer
    from manga_translator.manga_translator import MangaTranslator

    files = [str(tmp_path / f"{i}.png") for i in range(24)]
    for path in files:
        Image.new("RGB", (16, 16)).save(path)
    # Exercise the real context cleanup without loading a user profile, models or GPU settings.
    translator = MangaTranslator.__new__(MangaTranslator)
    translator.verbose = translator.save_text = translator.ignore_errors = False
    translator.save_quality = 95
    translator.text_output_file = None
    translator._progress_hooks = []
    translator._resume_context_pages = {}
    translator._resume_context_order = []
    translator._append_resume_context_before = lambda *_: None
    translator._save_editor_base_if_needed = lambda *_: None
    out = tmp_path / "out"
    out.mkdir()
    translator._current_save_info = {"output_folder": str(out)}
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
        return [object()] if text_interval and int(Path(ctx.image_name).stem) % text_interval == 0 else []

    async def merge(_config, ctx):
        return ctx.textlines

    async def translate(batch, _size):
        return batch

    async def mask(_config, ctx):
        return None

    async def pixels(_config, ctx):
        return ctx.img_rgb

    def save(ctx, *_):
        if not saved:
            all_loaded.wait(0.5)
        outstanding.append(len(detected) - len(saved))
        ctx.result.save(out / Path(ctx.image_name).name)
        saved.append(ctx.image_name)
        ctx.result = None
        ctx.success = True
        return True

    translator._run_detection = detect
    translator._run_ocr = ocr
    translator._run_textline_merge = merge
    translator._batch_translate_contexts = translate
    translator._run_mask_refinement = mask
    translator._run_inpainting = translator._run_text_rendering = pixels
    translator._save_and_cleanup_context = save
    translator._cleanup_gpu_memory = lambda: None
    pipeline = ConcurrentPipeline(translator, batch_size=3)
    results = asyncio.run(pipeline.process_batch(files, [config] * len(files)))
    assert sorted(saved) == sorted(files)
    assert pipeline.stats["translation"] == (5 if text_interval else 0)
    assert not pipeline.base_contexts and not pipeline.translation_done and not pipeline.inpaint_done
    assert len(results) == len(files)
    assert max(outstanding) <= 2 * pipeline.batch_size
    assert all(ctx.input is None and ctx.img_rgb is None for ctx in results)


def test_failed_disk_save_releases_pixels_but_preserves_the_error(tmp_path):
    from PIL import Image

    from manga_translator.manga_translator import MangaTranslator
    from manga_translator.utils import Context

    translator = MangaTranslator.__new__(MangaTranslator)
    blocked = tmp_path / "output"
    blocked.write_bytes(b"occupied")
    ctx = Context(image_name=str(tmp_path / "a.png"), result=Image.new("RGB", (8, 8)))
    assert not translator._save_and_cleanup_context(ctx, {"output_folder": str(blocked)})
    assert ctx.translation_error and ctx.success is False
    assert ctx.result is None and blocked.read_bytes() == b"occupied"


@pytest.mark.parametrize("disk_output", [False, True])
def test_concurrent_render_keeps_pixels_only_for_in_memory_output(tmp_path, disk_output):
    import numpy as np
    from PIL import Image

    from manga_translator.manga_translator import MangaTranslator
    from manga_translator.utils import Context

    translator = MangaTranslator.__new__(MangaTranslator)
    translator.verbose = translator.ignore_errors = False
    translator.save_text = True
    translator.set_cancel_check_callback(None)
    translator._cleanup_gpu_memory = lambda: None
    translator._current_save_info = {"output_folder": str(tmp_path / "out")} if disk_output else None
    translator._save_inpainted_image = lambda *_args: None
    path = str(tmp_path / "page.png")
    image = Image.new("RGB", (8, 8), "red")
    rgb = np.asarray(image)
    ctx = Context(
        image_name=path, input=image, img_rgb=rgb, text_regions=[],
        img_inpainted=rgb, mask=np.ones((8, 8), dtype=np.uint8),
    )
    pipeline = ConcurrentPipeline(translator, batch_size=1)
    pipeline.total_images = 1
    pipeline.base_contexts[path] = ctx
    pipeline.render_queue.put((ctx, None))
    asyncio.run(pipeline._render_async())
    assert len(pipeline._results) == 1 and pipeline._results[0] is ctx
    assert not pipeline.base_contexts and ctx.input is None and ctx.img_rgb is None
    if disk_output:
        assert "inpainted" in ctx.translation_error.lower()
        assert ctx.result is None and pipeline.failed_images == {path}
    else:
        assert ctx.success and ctx.result.getpixel((0, 0)) == (255, 0, 0)
        ctx.result.close()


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
    raise SystemExit(pytest.main([__file__, "-q"]))
