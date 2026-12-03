import _bootstrap  # noqa: F401

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from manga_translator.api_key_rotation import (
    APIEndpoint,
    APIRotationExhaustedError,
    clear_api_status,
    get_api_status,
    run_with_api_candidates,
)
from manga_translator.config import CliConfig, Config, Ocr, OcrConfig
from manga_translator.manga_translator import Context, MangaTranslator
from manga_translator.ocr import dispatch as dispatch_ocr
from manga_translator.ocr.model_api_ocr import ModelGeminiOCR, ModelOpenAIOCR
from manga_translator.runtime_api_resolver import RuntimeAPIConfig
from manga_translator.translators.common import _GeminiResponse, _OpenAIResponse
from manga_translator.utils import Quadrilateral
from manga_translator.utils.concurrent_pipeline import PipelineAbortError


def _make_endpoint(provider: str, slot: int, tag: str) -> APIEndpoint:
    return APIEndpoint(
        feature="ocr",
        provider=provider,
        slot=slot,
        api_key=f"sk-{tag}-{slot}",
        base_url=f"https://example.invalid/{tag}/{slot}",
        model_name=f"{provider}-model-{slot}",
        status_key=f"test:ocr:{provider}:{tag}:{slot}",
        label=f"{provider} #{slot}",
    )


def _make_settings(endpoints: list[APIEndpoint], strategy: str = "failover") -> RuntimeAPIConfig:
    first = endpoints[0]
    return RuntimeAPIConfig(
        api_key=first.api_key,
        base_url=first.base_url,
        model_name=first.model_name,
        strategy=strategy,
        candidates=tuple(endpoints),
    )


def _make_quad(x0: int, y0: int, x1: int, y1: int) -> Quadrilateral:
    pts = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.int32)
    return Quadrilateral(pts, "", 1.0)


def _make_image() -> np.ndarray:
    return np.full((128, 256, 3), 255, dtype=np.uint8)


class _FakeOpenAIClient:
    def __init__(self, handler, closed_list=None):
        self._handler = handler
        self._closed_list = closed_list
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create),
        )

    async def _create(self, **kwargs):
        return await self._handler(kwargs)

    async def close(self):
        if self._closed_list is not None:
            self._closed_list.append(self)


class _FakeGeminiClient:
    def __init__(self, handler, closed_list=None):
        self._handler = handler
        self._closed_list = closed_list
        self.models = SimpleNamespace(generate_content=self._generate_content)

    async def _generate_content(self, **kwargs):
        return await self._handler(kwargs)

    async def close(self):
        if self._closed_list is not None:
            self._closed_list.append(self)


def test_openai_ocr_blank_regions_return_empty_without_retry(monkeypatch):
    endpoint = _make_endpoint("openai", 1, "blank-openai")
    clear_api_status(endpoint)
    settings = _make_settings([endpoint])

    responses = iter(
        [
            _OpenAIResponse({"choices": [{"message": {"content": "나중에"}, "finish_reason": "stop"}]}),
            _OpenAIResponse({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}),
            _OpenAIResponse({"choices": [{"message": {"content": "  \n\t ", "refusal": "  "}, "finish_reason": "stop"}]}),
            _OpenAIResponse({"choices": [{"message": {"content": None}, "finish_reason": "stop"}]}),
            _OpenAIResponse({"choices": [{"message": {"content": "```\n```"}, "finish_reason": None}]}),
        ]
    )
    call_count = 0

    async def fake_create(_kwargs):
        nonlocal call_count
        call_count += 1
        return next(responses)

    ocr = ModelOpenAIOCR()
    color_calls = []
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "Return empty string if no text.")
    monkeypatch.setattr(ocr, "_create_client", lambda api_key, base_url: _FakeOpenAIClient(fake_create))
    monkeypatch.setattr(ocr, "_estimate_colors_48px", lambda region, q: color_calls.append(q.text))

    runtime_config = Config(cli=CliConfig(attempts=-1), ocr=OcrConfig(ocr=Ocr.openai_ocr, ai_ocr_concurrency=1))
    quads = [_make_quad(10 + i * 40, 10, 40 + i * 40, 50) for i in range(5)]

    results = asyncio.run(
        ocr.recognize(_make_image(), quads, runtime_config.ocr, runtime_config=runtime_config)
    )

    assert call_count == 5
    assert [q.text for q in results] == ["나중에", "", "", "", ""]
    assert [q.prob for q in results] == [0.9, 0.0, 0.0, 0.0, 0.0]
    assert color_calls == ["나중에"]
    for empty_q in results[1:]:
        assert (empty_q.fg_r, empty_q.fg_g, empty_q.fg_b) == (0, 0, 0)
        assert (empty_q.bg_r, empty_q.bg_g, empty_q.bg_b) == (255, 255, 255)


def test_gemini_ocr_blank_regions_return_empty_without_retry(monkeypatch):
    endpoint = _make_endpoint("gemini", 1, "blank-gemini")
    clear_api_status(endpoint)
    settings = _make_settings([endpoint])

    responses = iter(
        [
            _GeminiResponse({"candidates": [{"content": {"parts": [{"text": "テスト"}]}, "finishReason": "STOP"}]}),
            _GeminiResponse({"candidates": [{"content": {"role": "model"}, "finishReason": "STOP"}]}),
            _GeminiResponse({"candidates": [{"finishReason": "STOP"}]}),
            _GeminiResponse({"candidates": [{"content": {"parts": [{"text": "  \n "}]}, "finishReason": "STOP"}]}),
        ]
    )
    call_count = 0

    async def fake_generate(_kwargs):
        nonlocal call_count
        call_count += 1
        return next(responses)

    ocr = ModelGeminiOCR()
    color_calls = []
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "Return empty string if no text.")
    monkeypatch.setattr(ocr, "_create_client", lambda api_key, base_url: _FakeGeminiClient(fake_generate))
    monkeypatch.setattr(ocr, "_estimate_colors_48px", lambda region, q: color_calls.append(q.text))

    runtime_config = Config(cli=CliConfig(attempts=-1), ocr=OcrConfig(ocr=Ocr.gemini_ocr, ai_ocr_concurrency=1))
    quads = [_make_quad(10 + i * 50, 10, 50 + i * 50, 50) for i in range(4)]

    results = asyncio.run(
        ocr.recognize(_make_image(), quads, runtime_config.ocr, runtime_config=runtime_config)
    )

    assert call_count == 4
    assert [q.text for q in results] == ["テスト", "", "", ""]
    assert [q.prob for q in results] == [0.9, 0.0, 0.0, 0.0]
    assert color_calls == ["テスト"]


@pytest.mark.parametrize(
    "bad_response",
    [
        _OpenAIResponse({"choices": []}),
        _OpenAIResponse({"choices": [{"finish_reason": "stop"}]}),
        _OpenAIResponse({"choices": [{"message": None, "finish_reason": "stop"}]}),
        _OpenAIResponse({"choices": [{"message": {}, "finish_reason": "stop"}]}),
        _OpenAIResponse({"choices": [{"message": {"role": "assistant", "refusal": None}, "finish_reason": "stop"}]}),
        _OpenAIResponse({"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}),
        _OpenAIResponse({"choices": [{"message": {"content": None}, "finish_reason": "length"}]}),
        _OpenAIResponse(
            {
                "choices": [
                    {
                        "message": {"content": None, "refusal": "I cannot read this image."},
                        "finish_reason": "stop",
                    }
                ]
            }
        ),
        _OpenAIResponse(
            {
                "choices": [
                    {
                        "message": {"refusal": "Policy refusal without content field."},
                        "finish_reason": "stop",
                    }
                ]
            }
        ),
    ],
)
def test_openai_ocr_abnormal_empty_responses_still_retry_and_failover(monkeypatch, bad_response):
    ep1 = _make_endpoint("openai", 1, f"bad-openai-1-{id(bad_response)}")
    ep2 = _make_endpoint("openai", 2, f"bad-openai-2-{id(bad_response)}")
    clear_api_status(ep1)
    clear_api_status(ep2)
    settings = _make_settings([ep1, ep2])

    good_response = _OpenAIResponse({"choices": [{"message": {"content": "台词"}, "finish_reason": "stop"}]})
    seen_keys = []

    def create_client(api_key, base_url):
        async def handler(_kwargs):
            seen_keys.append(api_key)
            return bad_response if api_key == ep1.api_key else good_response

        return _FakeOpenAIClient(handler)

    ocr = ModelOpenAIOCR()
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "OCR prompt")
    monkeypatch.setattr(ocr, "_create_client", create_client)
    monkeypatch.setattr(ocr, "_estimate_colors_48px", lambda _region, _q: None)

    runtime_config = Config(cli=CliConfig(attempts=0), ocr=OcrConfig(ocr=Ocr.openai_ocr))
    results = asyncio.run(
        ocr.recognize(_make_image(), [_make_quad(10, 10, 60, 50)], runtime_config.ocr, runtime_config=runtime_config)
    )

    assert seen_keys == [ep1.api_key, ep2.api_key]
    assert results[0].text == "台词"
    assert results[0].prob == 0.9


@pytest.mark.parametrize(
    "bad_response",
    [
        _GeminiResponse({"candidates": []}),
        _GeminiResponse({"candidates": [{}]}),
        _GeminiResponse({"candidates": [{"content": {"role": "model"}}]}),
        _GeminiResponse({"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}}),
        _GeminiResponse({"candidates": [{"content": {"role": "model"}, "finishReason": "SAFETY"}]}),
        _GeminiResponse({"candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}]}),
    ],
)
def test_gemini_ocr_blocked_or_truncated_empty_responses_still_retry_and_failover(monkeypatch, bad_response):
    ep1 = _make_endpoint("gemini", 1, f"bad-gemini-1-{id(bad_response)}")
    ep2 = _make_endpoint("gemini", 2, f"bad-gemini-2-{id(bad_response)}")
    clear_api_status(ep1)
    clear_api_status(ep2)
    settings = _make_settings([ep1, ep2])

    good_response = _GeminiResponse(
        {"candidates": [{"content": {"parts": [{"text": "セリフ"}]}, "finishReason": "STOP"}]}
    )
    seen_keys = []

    def create_client(api_key, base_url):
        async def handler(_kwargs):
            seen_keys.append(api_key)
            return bad_response if api_key == ep1.api_key else good_response

        return _FakeGeminiClient(handler)

    ocr = ModelGeminiOCR()
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "OCR prompt")
    monkeypatch.setattr(ocr, "_create_client", create_client)
    monkeypatch.setattr(ocr, "_estimate_colors_48px", lambda _region, _q: None)

    runtime_config = Config(cli=CliConfig(attempts=0), ocr=OcrConfig(ocr=Ocr.gemini_ocr))
    results = asyncio.run(
        ocr.recognize(_make_image(), [_make_quad(10, 10, 60, 50)], runtime_config.ocr, runtime_config=runtime_config)
    )

    assert seen_keys == [ep1.api_key, ep2.api_key]
    assert results[0].text == "セリフ"
    assert results[0].prob == 0.9


def test_run_with_api_candidates_stops_promptly_on_cancel_during_retry_sleep():
    endpoint = _make_endpoint("openai", 1, "cancel-retry-sleep")
    clear_api_status(endpoint)
    cancelled = False
    attempts_seen = 0

    async def failing_op(_ep):
        nonlocal attempts_seen
        attempts_seen += 1
        raise RuntimeError("temporary upstream error")

    async def run():
        nonlocal cancelled

        async def flip_cancel():
            nonlocal cancelled
            await asyncio.sleep(0.15)
            cancelled = True

        trigger = asyncio.create_task(flip_cancel())
        start = time.monotonic()
        try:
            with pytest.raises(asyncio.CancelledError):
                await run_with_api_candidates(
                    endpoints=(endpoint,),
                    strategy="failover",
                    operation=failing_op,
                    provider_name="OpenAI OCR",
                    operation_name="OCR request",
                    logger=logging.getLogger("test.api_rotation"),
                    retry_attempts=-1,
                    cancel_check=lambda: cancelled,
                )
        finally:
            await trigger
        return time.monotonic() - start

    elapsed = asyncio.run(run())
    assert attempts_seen == 1
    assert elapsed < 1.0
    assert get_api_status(endpoint) is None


def test_run_with_api_candidates_propagates_pipeline_abort_and_cancels_inflight_operation():
    endpoint = _make_endpoint("openai", 1, "cancel-inflight")
    clear_api_status(endpoint)
    abort_now = False
    cleaned_up = False

    async def slow_op(_ep):
        nonlocal cleaned_up
        try:
            await asyncio.sleep(30.0)
            return "never"
        finally:
            cleaned_up = True

    def cancel_check():
        if abort_now:
            raise PipelineAbortError("Concurrent pipeline stopped")
        return False

    async def run():
        nonlocal abort_now

        async def trigger_abort():
            nonlocal abort_now
            await asyncio.sleep(0.1)
            abort_now = True

        trigger = asyncio.create_task(trigger_abort())
        start = time.monotonic()
        try:
            with pytest.raises(PipelineAbortError):
                await run_with_api_candidates(
                    endpoints=(endpoint,),
                    strategy="failover",
                    operation=slow_op,
                    provider_name="OpenAI OCR",
                    operation_name="OCR request",
                    logger=logging.getLogger("test.api_rotation"),
                    retry_attempts=-1,
                    cancel_check=cancel_check,
                )
        finally:
            await trigger
        return time.monotonic() - start

    elapsed = asyncio.run(run())
    assert cleaned_up is True
    assert elapsed < 1.0
    assert get_api_status(endpoint) is None


def test_api_ocr_infer_cancellation_aborts_retries_and_closes_clients(monkeypatch):
    endpoint = _make_endpoint("openai", 1, "cancel-infer")
    clear_api_status(endpoint)
    settings = _make_settings([endpoint])

    cancelled = False
    closed_clients = []
    request_count = 0

    async def failing_handler(_kwargs):
        nonlocal request_count
        request_count += 1
        raise RuntimeError("transient 503 error")

    ocr = ModelOpenAIOCR()
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "OCR prompt")
    monkeypatch.setattr(
        ocr,
        "_create_client",
        lambda api_key, base_url: _FakeOpenAIClient(failing_handler, closed_clients),
    )

    runtime_config = Config(cli=CliConfig(attempts=-1), ocr=OcrConfig(ocr=Ocr.openai_ocr, ai_ocr_concurrency=2))
    quads = [_make_quad(10, 10, 60, 50), _make_quad(70, 10, 120, 50), _make_quad(130, 10, 180, 50)]

    async def run():
        nonlocal cancelled

        async def flip_cancel():
            nonlocal cancelled
            await asyncio.sleep(0.15)
            cancelled = True

        trigger = asyncio.create_task(flip_cancel())
        try:
            with pytest.raises(asyncio.CancelledError):
                await ocr.recognize(
                    _make_image(),
                    quads,
                    runtime_config.ocr,
                    runtime_config=runtime_config,
                    cancel_check=lambda: cancelled,
                )
        finally:
            await trigger
        count_at_cancel = request_count
        await asyncio.sleep(0.25)
        return count_at_cancel, request_count

    count_at_cancel, count_after_wait = asyncio.run(run())
    assert count_at_cancel >= 1
    assert count_after_wait == count_at_cancel
    assert len(closed_clients) == count_at_cancel


def test_run_ocr_forwards_cancel_check_and_filters_empty_api_ocr_results(monkeypatch):
    translator = MangaTranslator(params={})
    sentinel_cancel_check = lambda: False
    translator.set_cancel_check_callback(sentinel_cancel_check)

    endpoint = _make_endpoint("openai", 1, "run-ocr-hybrid")
    clear_api_status(endpoint)
    settings = _make_settings([endpoint])

    api_ocr = ModelOpenAIOCR()
    received_cancel_checks = []
    original_recognize = api_ocr.recognize

    async def spy_recognize(*args, **kwargs):
        received_cancel_checks.append(kwargs.get("cancel_check"))
        return await original_recognize(*args, **kwargs)

    responses = iter(
        [
            _OpenAIResponse({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}),
            _OpenAIResponse({"choices": [{"message": {"content": "二次识别成功"}, "finish_reason": "stop"}]}),
        ]
    )

    async def fake_create(_kwargs):
        return next(responses)

    monkeypatch.setattr(api_ocr, "recognize", spy_recognize)
    monkeypatch.setattr(api_ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(api_ocr, "_build_ocr_prompt", lambda _cfg: "OCR prompt")
    monkeypatch.setattr(api_ocr, "_create_client", lambda api_key, base_url: _FakeOpenAIClient(fake_create))
    monkeypatch.setattr(api_ocr, "_estimate_colors_48px", lambda _region, _q: None)
    monkeypatch.setattr(api_ocr, "load", AsyncMock(return_value=None))

    primary_ocr = SimpleNamespace(
        SUPPORTS_RUNTIME_CONFIG=False,
        recognize=AsyncMock(
            side_effect=lambda _img, regions, _cfg, _verbose, bubble_mask=None: [
                Quadrilateral(regions[0].pts, "主识别有效", 0.95),
                Quadrilateral(regions[1].pts, "", 0.0),
                Quadrilateral(regions[2].pts, "", 0.0),
            ]
        ),
    )

    import manga_translator.ocr as ocr_pkg

    monkeypatch.setattr(
        ocr_pkg,
        "get_ocr",
        lambda key: primary_ocr if key == Ocr.ocr48px else api_ocr,
    )

    config = Config(
        cli=CliConfig(attempts=-1),
        ocr=OcrConfig(
            ocr=Ocr.ocr48px,
            use_hybrid_ocr=True,
            secondary_ocr=Ocr.openai_ocr,
            prob=0.1,
            ai_ocr_concurrency=1,
        ),
    )
    ctx = Context()
    ctx.img_rgb = _make_image()
    ctx.bubble_mask = None
    ctx.textlines = [
        _make_quad(10, 10, 60, 50),
        _make_quad(70, 10, 120, 50),
        _make_quad(130, 10, 180, 50),
    ]

    filtered = asyncio.run(translator._run_ocr(config, ctx))

    assert received_cancel_checks == [sentinel_cancel_check]
    assert [tl.text for tl in filtered] == ["主识别有效", "二次识别成功"]


def test_dispatch_ocr_only_passes_cancel_check_when_supported():
    seen_kwargs = {}

    class LegacyRuntimeOCR:
        SUPPORTS_RUNTIME_CONFIG = True

        async def recognize(self, image, regions, config, verbose=False, runtime_config=None, bubble_mask=None):
            seen_kwargs["called"] = True
            return regions

    import manga_translator.ocr as ocr_pkg

    old_get_ocr = ocr_pkg.get_ocr
    ocr_pkg.get_ocr = lambda _key: LegacyRuntimeOCR()
    try:
        quads = [_make_quad(10, 10, 50, 50)]
        res = asyncio.run(
            dispatch_ocr(
                Ocr.openai_ocr,
                _make_image(),
                quads,
                OcrConfig(ocr=Ocr.openai_ocr),
                cancel_check=lambda: False,
            )
        )
    finally:
        ocr_pkg.get_ocr = old_get_ocr

    assert seen_kwargs == {"called": True}
    assert res == quads


def test_api_ocr_exhaustion_raises_and_cancels_sibling_regions(monkeypatch):
    endpoint = _make_endpoint("openai", 1, "exhaust-sibling")
    clear_api_status(endpoint)
    settings = _make_settings([endpoint])

    closed_clients = []
    call_idx = 0

    async def handler(_kwargs):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return _OpenAIResponse({"choices": []})
        await asyncio.sleep(30.0)
        return _OpenAIResponse({"choices": [{"message": {"content": "late"}, "finish_reason": "stop"}]})

    ocr = ModelOpenAIOCR()
    monkeypatch.setattr(ocr, "_read_runtime_config", lambda _rc=None: settings)
    monkeypatch.setattr(ocr, "_build_ocr_prompt", lambda _cfg: "OCR prompt")
    monkeypatch.setattr(
        ocr,
        "_create_client",
        lambda api_key, base_url: _FakeOpenAIClient(handler, closed_clients),
    )

    runtime_config = Config(cli=CliConfig(attempts=0), ocr=OcrConfig(ocr=Ocr.openai_ocr, ai_ocr_concurrency=2))
    quads = [_make_quad(10, 10, 60, 50), _make_quad(70, 10, 120, 50)]

    start = time.monotonic()
    with pytest.raises(APIRotationExhaustedError):
        asyncio.run(
            ocr.recognize(_make_image(), quads, runtime_config.ocr, runtime_config=runtime_config)
        )
    elapsed = time.monotonic() - start

    assert elapsed < 2.0
    assert len(closed_clients) == 2

