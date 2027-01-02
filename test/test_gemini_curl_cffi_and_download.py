import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from manga_translator.api_request_params import apply_gemini_sdk_generation_params
from manga_translator.translators import common
from manga_translator.utils import inference as inference_mod


def test_gemini_curl_cffi_stream_endpoint_safety_and_custom_params(monkeypatch):
    captured = {}

    class _FakeStreamCtx:
        def __init__(self, method, url, **kwargs):
            captured["method"] = method
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            self.status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            chunk1 = json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": "internal thought", "thought": True}]},
                }]
            })
            chunk2 = json.dumps({
                "candidates": [{
                    "content": {"parts": [{"text": "hello "}, {"text": "world"}]},
                    "finishReason": "STOP",
                }]
            })
            yield f"data: {chunk1}"
            yield f"data: {chunk2}"

    session = SimpleNamespace(
        stream=lambda method, url, **kwargs: _FakeStreamCtx(method, url, **kwargs)
    )
    parent = SimpleNamespace(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com",
        default_headers={},
        timeout=30,
        stream_timeout=30,
        session=session,
    )
    monkeypatch.setattr(common, "system_proxy_request_kwargs", lambda _url: {})

    safety = [
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            threshold=types.HarmBlockThreshold.OFF,
        )
    ]
    gc = types.GenerateContentConfig(top_p=0.95, top_k=64, safety_settings=safety)
    gc.system_instruction = "Translate."
    apply_gemini_sdk_generation_params(
        gc,
        {
            "thinking_config": {"thinking_level": "LOW"},
            "seed": 42,
            "presence_penalty": 0.2,
            "response_mime_type": "application/json",
            "response_schema": {
                "type": "OBJECT",
                "properties": {"my_snake_key": {"type": "STRING"}},
            },
        },
    )

    async def _run():
        stream = await common.AsyncGeminiCurlCffi.Models(parent).generate_content_stream(
            model="gemini-3-flash-preview",
            contents="hi",
            config=gc,
        )
        chunks = [chunk.text async for chunk in stream]
        return chunks

    chunks = asyncio.run(_run())

    assert chunks == ["", "hello world"]
    assert captured["method"] == "POST"
    assert captured["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-3-flash-preview:streamGenerateContent?alt=sse"
    )
    payload = captured["json"]
    assert payload["safetySettings"] == [
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "OFF"}
    ]
    assert payload["systemInstruction"] == {"parts": [{"text": "Translate."}]}
    gen_cfg = payload["generationConfig"]
    assert "temperature" not in gen_cfg
    assert "maxOutputTokens" not in gen_cfg
    assert gen_cfg["topP"] == 0.95
    assert gen_cfg["topK"] == 64.0
    assert gen_cfg["seed"] == 42
    assert gen_cfg["presencePenalty"] == 0.2
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert "my_snake_key" in gen_cfg["responseSchema"]["properties"]


def test_gemini_curl_cffi_non_stream_accepts_config_and_omits_safety_when_none(monkeypatch):
    captured = {}

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [
                        {"text": "hidden reasoning", "thought": True},
                        {"text": "final answer"},
                    ]
                },
                "finishReason": "STOP",
            }]
        })

        def json(self):
            return json.loads(self.text)

    async def _fake_post(url, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        return _FakeResp()

    parent = SimpleNamespace(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com",
        default_headers={},
        timeout=30,
        stream_timeout=30,
        session=SimpleNamespace(post=_fake_post),
    )
    monkeypatch.setattr(common, "system_proxy_request_kwargs", lambda _url: {})

    gc = types.GenerateContentConfig(top_p=0.9, safety_settings=None)
    apply_gemini_sdk_generation_params(gc, {"thinking_budget": 0})

    resp = asyncio.run(
        common.AsyncGeminiCurlCffi.Models(parent).generate_content(
            model="gemini-2.5-flash",
            contents="hi",
            config=gc,
        )
    )

    assert resp.text == "final answer"
    assert captured["url"].endswith(":generateContent")
    assert "safetySettings" not in captured["json"]
    assert captured["json"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_model_download_hash_mismatch_cleans_part_and_falls_back(monkeypatch, tmp_path):
    good_bytes = b"valid model payload"
    good_hash = hashlib.sha256(good_bytes).hexdigest()
    calls = []

    class _DummyModel(inference_mod.ModelWrapper):
        _MODEL_DIR = str(tmp_path)
        _MODEL_SUB_DIR = "dummy"
        _MODEL_MAPPING = {
            "weights": {
                "url": ["https://mirror1.example/model.bin", "https://mirror2.example/model.bin"],
                "hash": good_hash,
                "file": "model.bin",
            }
        }

        async def _load(self, *args, **kwargs):
            pass

        async def _unload(self):
            pass

        async def _infer(self, *args, **kwargs):
            pass

    def _fake_download(url, path):
        calls.append((url, os.path.exists(path)))
        with open(path, "wb") as f:
            f.write(b"corrupted" if "mirror1" in url else good_bytes)

    monkeypatch.setattr(inference_mod, "download_url_with_progressbar", _fake_download)

    model = _DummyModel()
    asyncio.run(model.download())

    assert len(calls) == 2
    assert calls[0] == ("https://mirror1.example/model.bin", False)
    # Corrupted .part must have been deleted before trying mirror2
    assert calls[1] == ("https://mirror2.example/model.bin", False)
    assert (tmp_path / "dummy" / "model.bin").read_bytes() == good_bytes
    assert not (tmp_path / "dummy" / "model.bin.part").exists()


def test_model_download_hash_mismatch_never_blocks_on_non_interactive_stdin(monkeypatch, tmp_path):
    good_hash = hashlib.sha256(b"expected").hexdigest()

    class _DummyModel(inference_mod.ModelWrapper):
        _MODEL_DIR = str(tmp_path)
        _MODEL_SUB_DIR = "dummy2"
        _MODEL_MAPPING = {
            "weights": {
                "url": ["https://mirror1.example/model.bin"],
                "hash": good_hash,
                "file": "model.bin",
            }
        }

        async def _load(self, *args, **kwargs):
            pass

        async def _unload(self):
            pass

        async def _infer(self, *args, **kwargs):
            pass

    def _fake_download(url, path):
        with open(path, "wb") as f:
            f.write(b"wrong bytes")

    def _forbid_prompt(*args, **kwargs):
        raise AssertionError("prompt_yes_no must not be called in non-interactive mode")

    monkeypatch.setattr(inference_mod, "download_url_with_progressbar", _fake_download)
    monkeypatch.setattr(inference_mod, "prompt_yes_no", _forbid_prompt)
    monkeypatch.setattr(inference_mod.ModelWrapper, "_is_interactive_stdin", staticmethod(lambda: False))

    model = _DummyModel()
    with pytest.raises(inference_mod.ModelVerificationException):
        asyncio.run(model.download())

    assert not (tmp_path / "dummy2" / "model.bin.part").exists()


def test_model_manga_ocr_import_does_not_disable_global_ssl():
    code = (
        "import os, ssl, sys; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "before_ctx = ssl._create_default_https_context; "
        "before_req = os.environ.get('REQUESTS_CA_BUNDLE'); "
        "before_curl = os.environ.get('CURL_CA_BUNDLE'); "
        "import manga_translator.ocr.model_manga_ocr; "
        "assert ssl._create_default_https_context is before_ctx; "
        "assert os.environ.get('REQUESTS_CA_BUNDLE') == before_req; "
        "assert os.environ.get('CURL_CA_BUNDLE') == before_curl; "
        "assert os.environ.get('HF_HUB_DISABLE_SSL_VERIFY') != '1'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
