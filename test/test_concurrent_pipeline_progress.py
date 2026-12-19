import _bootstrap  # noqa: F401, I001

import asyncio
import time
from types import SimpleNamespace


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
