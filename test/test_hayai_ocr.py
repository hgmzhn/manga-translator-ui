import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import _bootstrap  # noqa: F401
import numpy as np
from PIL import Image
import torch
import transformers

from desktop_qt_ui.core.config_models import AppSettings
from manga_translator.config import Ocr, OcrConfig
from manga_translator.ocr import dispatch, get_ocr, ocr_cache, prepare, unload
from manga_translator.ocr.common import OfflineOCR
from manga_translator.ocr.model_hayai import ModelHayaiOCR
from manga_translator.utils import Quadrilateral


def test_hayai_model_is_registered_and_uses_local_model_tree():
    assert Ocr.hayai_ocr.value == "hayai_ocr"
    assert Ocr.hayai_ocr_v2 is Ocr.hayai_ocr
    assert Ocr("hayai_ocr_v2") is Ocr.hayai_ocr

    option_values = [member.value for member in Ocr]
    assert option_values.count("hayai_ocr") == 1
    assert "hayai_ocr_v2" not in option_values

    assert ModelHayaiOCR.MODEL_DIR_NAME == "hayai-ocr-v2.7-supernova"
    for key, filename in (
        ("readme", "README.md"),
        ("config", "config.json"),
        ("configuration", "configuration_hayai.py"),
        ("model", "model.safetensors"),
        ("modeling", "modeling_hayai.py"),
        ("preprocessor_config", "preprocessor_config.json"),
        ("processing", "processing_hayai.py"),
        ("processor_config", "processor_config.json"),
        ("tokenizer", "tokenizer.json"),
        ("tokenizer_config", "tokenizer_config.json"),
    ):
        mapping = ModelHayaiOCR._MODEL_MAPPING[key]
        assert mapping["file"] == str(Path("hayai-ocr-v2.7-supernova") / filename)
        assert len(mapping["url"]) == 3
        assert mapping["url"][0].startswith(
            "https://www.modelscope.cn/models/hgmzhn/manga-translator-ui/resolve/master/hayai-ocr-v2.7-supernova/"
        )
        assert mapping["url"][1].startswith(
            "https://hf-mirror.com/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/"
        )
        assert mapping["url"][2].startswith(
            "https://huggingface.co/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/"
        )
        assert "/resolve/main/" not in mapping["url"][1]
        assert "/resolve/main/" not in mapping["url"][2]

    assert "color_model" in ModelHayaiOCR._MODEL_MAPPING
    assert "color_dict" in ModelHayaiOCR._MODEL_MAPPING
    assert ModelHayaiOCR._MODEL_MAPPING["color_model"]["url"][0].endswith(
        "ocr_ar_48px.ckpt"
    )
    assert ModelHayaiOCR._MODEL_MAPPING["color_dict"]["url"][0].endswith(
        "alphabet-all-v7.txt"
    )


def test_hayai_legacy_config_name_migrates_cleanly():
    backend_cfg = OcrConfig.model_validate(
        {"ocr": "hayai_ocr_v2", "secondary_ocr": "hayai_ocr_v2"}
    )
    assert backend_cfg.ocr is Ocr.hayai_ocr
    assert backend_cfg.secondary_ocr is Ocr.hayai_ocr

    desktop_cfg = AppSettings.model_validate(
        {
            "ocr": {"ocr": "hayai_ocr_v2", "secondary_ocr": "hayai_ocr_v2"},
            "app": {"editor_ocr": "hayai_ocr_v2"},
        }
    )
    assert desktop_cfg.ocr.ocr == "hayai_ocr"
    assert desktop_cfg.ocr.secondary_ocr == "hayai_ocr"
    assert desktop_cfg.app.editor_ocr == "hayai_ocr"

    ocr_cache.clear()
    try:
        assert get_ocr("hayai_ocr_v2") is get_ocr(Ocr.hayai_ocr)
    finally:
        ocr_cache.clear()


def test_hayai_legacy_name_prepare_dispatch_and_unload(monkeypatch):
    events = []

    class FakeHayaiOCR(OfflineOCR):
        _MODEL_MAPPING = {}

        def __init__(self):
            super().__init__()
            self._downloaded = True

        async def download(self, force=False):
            events.append("download")

        async def _load(self, device: str):
            events.append(("load", device))

        async def _unload(self):
            events.append("unload")

        async def _infer(self, image, textlines, config, verbose=False, bubble_mask=None):
            events.append(("infer", len(textlines)))
            return textlines

    monkeypatch.setitem(
        __import__("manga_translator.ocr", fromlist=["OCRS"]).OCRS,
        Ocr.hayai_ocr,
        FakeHayaiOCR,
    )

    async def scenario():
        ocr_cache.clear()
        await prepare("hayai_ocr_v2", device="cpu")
        assert Ocr.hayai_ocr in ocr_cache
        assert ocr_cache[Ocr.hayai_ocr].is_loaded()

        await unload("hayai_ocr_v2")
        assert Ocr.hayai_ocr not in ocr_cache
        assert "unload" in events

        events.clear()
        img = np.zeros((16, 16, 3), dtype=np.uint8)
        result = await dispatch("hayai_ocr_v2", img, [], OcrConfig(ocr="hayai_ocr_v2"), device="cpu")
        assert result == []
        assert Ocr.hayai_ocr in ocr_cache

        await unload("hayai_ocr_v2")
        assert Ocr.hayai_ocr not in ocr_cache
        assert "unload" in events

    try:
        asyncio.run(scenario())
    finally:
        ocr_cache.clear()


def test_hayai_loader_injects_offline_vision_config_and_unloads(monkeypatch, tmp_path):
    calls = {}

    class FakeConfig:
        d_vision = 768
        n_vision_layers = 12
        vision_config = None

    class FakeProcessor:
        def __init__(self):
            self.tokenizer = object()

    class FakeModel:
        def to(self, device):
            calls["to"] = device
            return self

        def drop_ids_head(self):
            calls["drop_ids_head"] = True

        def eval(self):
            calls["eval"] = True
            return self

        def reset_inference_cache(self):
            calls["reset_inference_cache"] = True

    def load_config(path, **kwargs):
        calls["config"] = (Path(path), kwargs)
        return FakeConfig()

    def load_processor(path, **kwargs):
        calls["processor"] = (Path(path), kwargs)
        return FakeProcessor()

    def load_model(path, **kwargs):
        calls["model"] = (Path(path), kwargs)
        return FakeModel()

    monkeypatch.setattr(ModelHayaiOCR, "_MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(
        transformers.AutoConfig,
        "from_pretrained",
        staticmethod(load_config),
    )
    monkeypatch.setattr(
        transformers.AutoProcessor,
        "from_pretrained",
        staticmethod(load_processor),
    )
    monkeypatch.setattr(
        transformers.AutoModel,
        "from_pretrained",
        staticmethod(load_model),
    )

    ocr = ModelHayaiOCR.__new__(ModelHayaiOCR)

    async def load_color_model(device):
        calls["color_device"] = device

    ocr._load_color_model = load_color_model
    asyncio.run(ocr._load("cpu"))

    model_path = tmp_path / "ocr" / "hayai-ocr-v2.7-supernova"
    assert calls["config"] == (
        model_path,
        {"trust_remote_code": True, "local_files_only": True},
    )
    assert calls["processor"] == (
        model_path,
        {"trust_remote_code": True, "local_files_only": True},
    )
    loaded_path, model_kwargs = calls["model"]
    assert loaded_path == model_path
    assert isinstance(model_kwargs["config"].vision_config, transformers.Siglip2VisionConfig)
    assert model_kwargs["config"].vision_config.hidden_size == 768
    assert model_kwargs["config"].vision_config.num_hidden_layers == 12
    assert model_kwargs["config"].vision_config.num_patches == 256
    assert model_kwargs["trust_remote_code"] is True
    assert model_kwargs["local_files_only"] is True
    assert model_kwargs["dtype"] is torch.float32
    assert model_kwargs["device_map"] is None
    assert calls["to"] == "cpu"
    assert calls["drop_ids_head"] is True
    assert calls["eval"] is True
    assert calls["color_device"] == "cpu"
    assert ocr.tokenizer is ocr.processor.tokenizer
    assert ocr.model_dtype is torch.float32

    ocr.color_model = None
    asyncio.run(ocr._unload())
    assert calls["reset_inference_cache"] is True
    assert ocr.model is None
    assert ocr.processor is None
    assert ocr.tokenizer is None
    assert ocr.model_dtype is None


def test_hayai_recognition_single_and_bucketed_batch_with_fallback():
    calls = []

    class FakeProcessor:
        def plan_batches(self, images, batch_size=16):
            # Reorder indices across two tiers to verify index mapping preservation.
            return [
                (128, [2, 0], [images[2], images[0]]),
                (256, [1], [images[1]]),
            ]

    class FakeModel:
        def ocr(self, images, processor, **kwargs):
            calls.append((images, kwargs))
            if isinstance(images, list):
                if kwargs["max_patches"] == 128:
                    return ["框2", "框0"]
                return ["框1"]
            return "单框识别"

    ocr = ModelHayaiOCR.__new__(ModelHayaiOCR)
    ocr.logger = SimpleNamespace(warning=lambda *a, **k: None)
    ocr.processor = FakeProcessor()
    ocr.model = FakeModel()
    ocr.device = "cpu"
    ocr.model_dtype = torch.float32

    single_text = ocr._recognize_single(np.zeros((24, 36, 3), dtype=np.uint8), "ignored")
    assert single_text == "单框识别"
    single_img, single_kwargs = calls[0]
    assert single_img.size == (36, 24)
    assert single_kwargs["max_patches"] == "auto"
    assert single_kwargs["use_cuda_graph"] is False

    crops = [
        np.zeros((20, 30, 3), dtype=np.uint8),
        np.zeros((40, 60, 3), dtype=np.uint8),
        np.zeros((16, 24, 3), dtype=np.uint8),
    ]
    pil_crops = [Image.fromarray(c) for c in crops]
    texts, errors = ocr._recognize_batch(pil_crops)
    assert texts == ["框0", "框1", "框2"]
    assert errors == [None, None, None]

    # Verify batch failure runs per-crop fallback outside the except block and drops tracebacks.
    fallback_active_exc = []

    class FlakyModel:
        def ocr(self, images, processor, **kwargs):
            if isinstance(images, list):
                raise RuntimeError("boom batch")
            fallback_active_exc.append(sys.exc_info()[1])
            if images.size == (60, 40):
                raise ValueError("bad crop")
            return f"ok-{images.size[0]}"

    ocr.model = FlakyModel()
    texts_fb, errors_fb = ocr._recognize_batch(pil_crops)
    assert texts_fb == ["ok-30", "", "ok-24"]
    assert fallback_active_exc == [None, None, None]
    assert errors_fb[0] is None
    assert isinstance(errors_fb[1], ValueError)
    assert errors_fb[1].__traceback__ is None
    assert errors_fb[2] is None


def test_hayai_infer_batches_ocr_and_48px_color_estimation():
    color_batch_sizes = []

    class FakeColorModel:
        dictionary = ["<S>", "あ", "</S>"]

        def infer_beam_batch_tensor(self, image_tensor, widths, beams_k=5, max_seq_length=255):
            n = image_tensor.shape[0]
            color_batch_sizes.append(n)
            out = []
            for _ in range(n):
                pred_chars = torch.tensor([0, 1, 2])
                fg_pred = torch.tensor([[0.0, 0.0, 0.0], [0.8, 0.1, 0.2], [0.0, 0.0, 0.0]])
                bg_pred = torch.tensor([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0], [0.0, 0.0, 0.0]])
                fg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                bg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                out.append((pred_chars, 0.99, fg_pred, bg_pred, fg_ind, bg_ind))
            return out

    class FakeProcessor:
        def plan_batches(self, images, batch_size=16):
            return [(256, list(range(len(images))), images)]

    class FakeModel:
        def ocr(self, images, processor, **kwargs):
            return [f"text-{i}" for i in range(len(images))]

    ocr = ModelHayaiOCR.__new__(ModelHayaiOCR)
    ocr.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    ocr.processor = FakeProcessor()
    ocr.model = FakeModel()
    ocr.color_model = FakeColorModel()
    ocr.device = "cpu"
    ocr.use_gpu = False
    ocr.model_dtype = torch.float32

    img = np.full((300, 300, 3), 255, dtype=np.uint8)
    # Paint colored strokes inside each test box so the crop is genuinely chromatic
    # and the achromatic grayscale sanitizer preserves the mocked colored fg RGB.
    img[20:40, 20:100] = (204, 25, 51)
    img[90:110, 20:120] = (204, 25, 51)
    img[160:180, 20:140] = (204, 25, 51)
    quads = [
        Quadrilateral(pts=np.array([[10, 10], [110, 10], [110, 50], [10, 50]]), text="", prob=1.0),
        Quadrilateral(pts=np.array([[10, 80], [130, 80], [130, 120], [10, 120]]), text="", prob=1.0),
        Quadrilateral(pts=np.array([[10, 150], [150, 150], [150, 190], [10, 190]]), text="", prob=1.0),
    ]

    result = asyncio.run(ocr._infer(img, quads, OcrConfig(ocr=Ocr.hayai_ocr)))
    assert len(result) == 3
    assert [q.text for q in result] == ["text-0", "text-1", "text-2"]
    assert all(q.prob == 0.9 for q in result)
    assert color_batch_sizes == [3]
    for q in result:
        assert (q.fg_r, q.fg_g, q.fg_b) == (204, 25, 51)
        assert (q.bg_r, q.bg_g, q.bg_b) == (255, 255, 255)

    # Verify failed 48px color batch falls back per region outside the except block.
    fallback_color_calls = []

    class FailingColorModel:
        def infer_beam_batch_tensor(self, *args, **kwargs):
            raise RuntimeError("cuda oom")

    def fake_single_color(image_arg, q_arg, dir_arg):
        fallback_color_calls.append((q_arg, dir_arg, sys.exc_info()[1]))
        q_arg.fg_r = q_arg.fg_g = q_arg.fg_b = 12
        q_arg.bg_r = q_arg.bg_g = q_arg.bg_b = 240

    ocr.color_model = FailingColorModel()
    ocr._estimate_colors_48px = fake_single_color
    ocr._estimate_colors_48px_batch(img, [(q, "h") for q in quads])
    assert len(fallback_color_calls) == 3
    assert all(active_exc is None for _q, _dir, active_exc in fallback_color_calls)
    for q in quads:
        assert (q.fg_r, q.fg_g, q.fg_b) == (12, 12, 12)
        assert (q.bg_r, q.bg_g, q.bg_b) == (240, 240, 240)


def test_hayai_achromatic_crop_desaturates_48px_color_drift():
    class DriftingColorModel:
        dictionary = ["<S>", "あ", "</S>"]

        def infer_beam_batch_tensor(self, image_tensor, widths, beams_k=5, max_seq_length=255):
            n = image_tensor.shape[0]
            out = []
            for _ in range(n):
                pred_chars = torch.tensor([0, 1, 2])
                fg_pred = torch.tensor([[0.0, 0.0, 0.0], [17 / 255, 15 / 255, 22 / 255], [0.0, 0.0, 0.0]])
                bg_pred = torch.tensor([[0.0, 0.0, 0.0], [232 / 255, 240 / 255, 210 / 255], [0.0, 0.0, 0.0]])
                fg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                bg_ind = torch.tensor([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])
                out.append((pred_chars, 0.99, fg_pred, bg_pred, fg_ind, bg_ind))
            return out

    ocr = ModelHayaiOCR.__new__(ModelHayaiOCR)
    ocr.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    ocr.color_model = DriftingColorModel()
    ocr.device = "cpu"
    ocr.use_gpu = False

    gray_img = np.full((120, 200, 3), 240, dtype=np.uint8)
    gray_img[30:70, 30:170] = 20
    q_gray = Quadrilateral(pts=np.array([[20, 20], [180, 20], [180, 80], [20, 80]]), text="あ", prob=0.9)
    ocr._estimate_colors_48px_batch(gray_img, [(q_gray, "h")])

    assert q_gray.fg_r == q_gray.fg_g == q_gray.fg_b
    assert q_gray.bg_r == q_gray.bg_g == q_gray.bg_b
    assert q_gray.bg_r >= 225

    color_img = gray_img.copy()
    color_img[30:70, 30:170] = (232, 40, 120)
    q_color = Quadrilateral(pts=np.array([[20, 20], [180, 20], [180, 80], [20, 80]]), text="あ", prob=0.9)
    ocr._estimate_colors_48px_batch(color_img, [(q_color, "h")])

    assert (q_color.fg_r, q_color.fg_g, q_color.fg_b) == (17, 15, 22)
    assert (q_color.bg_r, q_color.bg_g, q_color.bg_b) == (232, 240, 210)
