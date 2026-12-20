import _bootstrap  # noqa: F401

import asyncio
import os
from pathlib import Path
import tomllib

import torch
import transformers
from transformers.models.paddleocr_vl import processing_paddleocr_vl
from transformers.models.paddleocr_vl.configuration_paddleocr_vl import PaddleOCRTextConfig

from manga_translator.ocr.model_hayai import ModelHayaiOCR
from manga_translator.ocr.model_paddleocr_vl import ModelPaddleOCRVL
from manga_translator.utils.inference import (
    ModelWrapper,
    ensure_serial_mps_loading,
    is_mps_device,
)


def test_metal_dependency_group_pins_torch_2_15_without_affecting_other_backends():
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with pyproject_path.open("rb") as f:
        data = tomllib.load(f)

    groups = data["dependency-groups"]
    assert "torch==2.15.0" in groups["metal"]
    assert "torchvision==0.29.2" in groups["metal"]

    for backend in ("cpu", "cuda13.0", "cuda12.6"):
        assert "torch==2.13.0" in groups[backend]
        assert "torchvision==0.28.0" in groups[backend]

    assert any(dep.startswith("torch==2.13.0;") for dep in groups["rocm7.2.1"])


def test_ensure_serial_mps_loading_sets_env_only_for_mps(monkeypatch):
    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)

    assert is_mps_device("cpu") is False
    assert is_mps_device("cuda") is False
    assert is_mps_device("cuda:0") is False
    assert is_mps_device("mps") is True
    assert is_mps_device("mps:0") is True
    assert is_mps_device(torch.device("mps")) is True

    assert ensure_serial_mps_loading("cpu") is False
    assert ensure_serial_mps_loading("cuda") is False
    assert "HF_DEACTIVATE_ASYNC_LOAD" not in os.environ

    assert ensure_serial_mps_loading("mps") is True
    assert os.environ["HF_DEACTIVATE_ASYNC_LOAD"] == "1"

    # Respect an explicit user override rather than clobbering it
    monkeypatch.setenv("HF_DEACTIVATE_ASYNC_LOAD", "0")
    assert ensure_serial_mps_loading("mps") is True
    assert os.environ["HF_DEACTIVATE_ASYNC_LOAD"] == "0"


def test_model_wrapper_load_enables_serial_mps_loading_before_subclass_load(monkeypatch):
    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)
    observed = {}

    class DummyModel(ModelWrapper):
        _MODEL_MAPPING = {}

        async def _load(self, device: str, *args, **kwargs):
            observed["device"] = device
            observed["env"] = os.environ.get("HF_DEACTIVATE_ASYNC_LOAD")

        async def _unload(self):
            pass

        async def _infer(self, *args, **kwargs):
            return None

    m = DummyModel()
    m._loaded = False
    monkeypatch.setattr(m, "is_downloaded", lambda: True)
    asyncio.run(m.load("mps"))

    assert observed == {"device": "mps", "env": "1"}


def test_hayai_load_avoids_mps_device_map_and_moves_single_threaded(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)
    calls = {}

    class FakeConfig:
        vision_config = {"hidden_size": 768, "num_hidden_layers": 12, "num_patches": 256}

    class FakeProcessor:
        tokenizer = object()

    class FakeModel:
        def to(self, device):
            calls["to"] = device
            return self

        def drop_ids_head(self):
            calls["drop_ids_head"] = True

        def eval(self):
            calls["eval"] = True
            return self

    def load_config(path, **kwargs):
        return FakeConfig()

    def load_processor(path, **kwargs):
        return FakeProcessor()

    def load_model(path, **kwargs):
        calls["env_at_load"] = os.environ.get("HF_DEACTIVATE_ASYNC_LOAD")
        calls["device_map"] = kwargs.get("device_map")
        return FakeModel()

    monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(ModelHayaiOCR, "_MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(transformers.AutoConfig, "from_pretrained", staticmethod(load_config))
    monkeypatch.setattr(transformers.AutoProcessor, "from_pretrained", staticmethod(load_processor))
    monkeypatch.setattr(transformers.AutoModel, "from_pretrained", staticmethod(load_model))

    ocr = ModelHayaiOCR.__new__(ModelHayaiOCR)

    async def skip_color_model(_device):
        pass

    ocr._load_color_model = skip_color_model
    asyncio.run(ocr._load("mps"))

    assert calls["env_at_load"] == "1"
    assert calls["device_map"] is None
    assert calls["to"] == "mps"
    assert calls["eval"] is True

    # CUDA still uses direct device_map without setting the MPS env var
    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)
    calls.clear()
    asyncio.run(ocr._load("cuda"))
    assert calls["env_at_load"] is None
    assert calls["device_map"] == "cuda"
    assert "to" not in calls


def test_paddleocr_vl_load_avoids_mps_device_map_and_moves_single_threaded(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)
    calls = {}

    class FakeModel:
        def to(self, device):
            calls["to"] = device
            return self

        def eval(self):
            calls["eval"] = True

    class FakeTokenizer:
        chat_template = "template"

    class FakeProcessor:
        def __init__(self, **kwargs):
            pass

    def load_model(path, **kwargs):
        calls["env_at_load"] = os.environ.get("HF_DEACTIVATE_ASYNC_LOAD")
        calls["device_map"] = kwargs.get("device_map")
        return FakeModel()

    monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(ModelPaddleOCRVL, "_MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(PaddleOCRTextConfig, "ignore_keys_at_rope_validation", set())
    monkeypatch.setattr(transformers.AutoImageProcessor, "from_pretrained", staticmethod(lambda *a, **k: object()))
    monkeypatch.setattr(transformers.AutoTokenizer, "from_pretrained", staticmethod(lambda *a, **k: FakeTokenizer()))
    monkeypatch.setattr(processing_paddleocr_vl, "PaddleOCRVLProcessor", FakeProcessor)
    monkeypatch.setattr(
        transformers.PaddleOCRVLForConditionalGeneration,
        "from_pretrained",
        staticmethod(load_model),
    )

    ocr = ModelPaddleOCRVL.__new__(ModelPaddleOCRVL)

    async def skip_color_model(_device):
        pass

    ocr._load_color_model = skip_color_model
    asyncio.run(ocr._load("mps"))

    assert calls["env_at_load"] == "1"
    assert calls["device_map"] is None
    assert calls["to"] == "mps"
    assert calls["eval"] is True

    monkeypatch.delenv("HF_DEACTIVATE_ASYNC_LOAD", raising=False)
    calls.clear()
    asyncio.run(ocr._load("cuda"))
    assert calls["env_at_load"] is None
    assert calls["device_map"] == "cuda"
    assert "to" not in calls
