import _bootstrap  # noqa: F401

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = ROOT / "desktop_qt_ui"
if str(DESKTOP_ROOT) not in sys.path:
    sys.path.insert(0, str(DESKTOP_ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from manga_translator.config import Inpainter, InpainterConfig
from manga_translator.inpainting import INPAINTERS
from manga_translator.inpainting.inpainting_flux import Flux2KleinInpainter

from PyQt6.QtCore import QEvent, pyqtSignal
from PyQt6.QtGui import QFocusEvent
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from desktop_qt_ui.core.config_models import InpainterSettings
from desktop_qt_ui.editor.controller_inpaint_service import EditorControllerInpaintService
from desktop_qt_ui.editor.inpaint_state import InpaintConfigSnapshot, InpaintKey, InpaintRequest, MaskDelta
from desktop_qt_ui.ui.main_page import dynamic_settings

EXPECTED_LOCALES = ("en_US", "es_ES", "fr_FR", "ja_JP", "ko_KR", "zh_CN", "zh_TW")


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_flux_inpainter_is_registered():
    assert Inpainter.flux2_klein.value == "flux2-klein"
    assert INPAINTERS[Inpainter.flux2_klein] is Flux2KleinInpainter


def test_flux_resize_keeps_model_alignment():
    image = np.zeros((33, 65, 3), dtype=np.uint8)
    mask = np.zeros((33, 65), dtype=np.uint8)
    resized_image, resized_mask = Flux2KleinInpainter._resize_inputs(image, mask, 64)

    assert resized_image.shape[:2] == (32, 64)
    assert resized_mask.shape == (32, 64)


def test_flux_inpaint_preserves_unmasked_pixels_and_uses_configured_steps():
    inpainter = Flux2KleinInpainter()
    inpainter.prompt_embeds = object()
    original = np.full((32, 48, 3), 17, dtype=np.uint8)
    mask = np.zeros((32, 48), dtype=np.uint8)
    mask[8:24, 12:36] = 255
    captured_steps: list[int] = []

    def fake_pipeline(**kwargs):
        captured_steps.append(kwargs["num_inference_steps"])
        generated = np.ones((kwargs["height"], kwargs["width"], 3), dtype=np.float32)
        return (np.asarray([generated]),)

    inpainter.pipeline = fake_pipeline

    default_result = asyncio.run(inpainter._infer(original, mask, InpainterConfig(), inpainting_size=64))
    assert np.all(default_result[mask == 0] == 17)
    assert np.all(default_result[mask > 0] == 255)

    asyncio.run(inpainter._infer(original, mask, InpainterConfig(flux2_klein_steps=3), inpainting_size=64))
    asyncio.run(inpainter._infer(original, mask, None, inpainting_size=64))
    asyncio.run(inpainter._infer(original, mask, SimpleNamespace(flux2_klein_steps=0), inpainting_size=64))
    asyncio.run(inpainter._infer(original, mask, SimpleNamespace(flux2_klein_steps=999), inpainting_size=64))

    assert captured_steps == [20, 3, 20, 1, 100]


def test_flux2_klein_steps_config_validation():
    for cls in (InpainterConfig, InpainterSettings):
        assert cls().flux2_klein_steps == 20
        assert cls(flux2_klein_steps=1).flux2_klein_steps == 1
        assert cls(flux2_klein_steps=100).flux2_klein_steps == 100
        with pytest.raises(ValidationError):
            cls(flux2_klein_steps=0)
        with pytest.raises(ValidationError):
            cls(flux2_klein_steps=-3)
        with pytest.raises(ValidationError):
            cls(flux2_klein_steps=101)

        obj = cls(flux2_klein_steps=4)
        assert obj.flux2_klein_steps == 4
        with pytest.raises(ValidationError):
            obj.flux2_klein_steps = 0
        with pytest.raises(ValidationError):
            obj.flux2_klein_steps = 101


def test_flux2_klein_steps_schema_layout_and_locales():
    example_cfg = json.loads((ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    assert example_cfg["inpainter"]["flux2_klein_steps"] == 20

    tab_layout = json.loads(
        (DESKTOP_ROOT / "ui" / "main_page" / "settings_tab_layout.json").read_text(encoding="utf-8")
    )
    inpainting_tab = next(tab for tab in tab_layout["tabs"] if tab["title"] == "Inpainting")
    items = inpainting_tab["items"]
    assert "inpainter.flux2_klein_steps" in items
    assert items.index("inpainter.flux2_klein_steps") == items.index("inpainter.blur_radius") + 1

    app_logic_src = (DESKTOP_ROOT / "app_logic.py").read_text(encoding="utf-8")
    assert '"flux2_klein_steps": self._t("label_flux2_klein_steps")' in app_logic_src

    locale_dir = DESKTOP_ROOT / "locales"
    for locale in EXPECTED_LOCALES:
        raw = (locale_dir / f"{locale}.json").read_bytes()
        assert b"\r\n" not in raw, f"{locale}.json must keep LF line endings"
        data = json.loads(raw.decode("utf-8"))
        assert data.get("label_flux2_klein_steps"), f"Missing label_flux2_klein_steps in {locale}.json"
        assert data.get("desc_inpainter_flux2_klein_steps"), (
            f"Missing desc_inpainter_flux2_klein_steps in {locale}.json"
        )


def test_flux2_klein_steps_dynamic_settings_widget_validation():
    _ensure_qapp()

    class _DummyController:
        def get_display_mapping(self, key: str):
            if key == "labels":
                return {"flux2_klein_steps": "Flux2-Klein 迭代步数"}
            return None

        def get_options_for_key(self, _key: str):
            return []

    class _DummyHost(QWidget):
        setting_changed = pyqtSignal(str, object)

        def __init__(self):
            super().__init__()
            self.controller = _DummyController()
            self._settings_value_bindings = {}
            self._current_steps = 4
            self.config_service = SimpleNamespace(
                get_config=lambda: SimpleNamespace(
                    inpainter=SimpleNamespace(flux2_klein_steps=self._current_steps)
                )
            )

        def _t(self, key: str, **_kwargs) -> str:
            return key

        def _on_numeric_input_changed(self, text, full_key, value_type, widget=None):
            dynamic_settings._on_numeric_input_changed(self, text, full_key, value_type, widget)

    host = _DummyHost()
    emitted: list[tuple[str, object]] = []
    host.setting_changed.connect(lambda k, v: emitted.append((k, v)))
    layout = QVBoxLayout(host)
    try:
        added = dynamic_settings._create_param_widgets(
            host,
            {"flux2_klein_steps": 20},
            layout,
            "inpainter",
        )
        assert added == 1
        widget, _ = host._settings_value_bindings["inpainter.flux2_klein_steps"]
        assert widget.text() == "20"
        assert widget.placeholderText() == "1~100"
        validator = widget.validator()
        assert isinstance(validator, dynamic_settings.IntRangeValidator)
        assert (validator.bottom(), validator.top(), validator.default_val) == (1, 100, 20)

        # Valid edit
        dynamic_settings._on_numeric_input_changed(host, "3", "inpainter.flux2_klein_steps", int, widget)
        assert emitted[-1] == ("inpainter.flux2_klein_steps", 3)

        # Empty input resets to default 20
        dynamic_settings._on_numeric_input_changed(host, "", "inpainter.flux2_klein_steps", int, widget)
        assert emitted[-1] == ("inpainter.flux2_klein_steps", 20)
        assert widget.text() == "20"

        # Out-of-range and non-numeric inputs restore current config value without emitting
        before_count = len(emitted)
        dynamic_settings._on_numeric_input_changed(host, "0", "inpainter.flux2_klein_steps", int, widget)
        assert len(emitted) == before_count
        assert widget.text() == "4"

        dynamic_settings._on_numeric_input_changed(host, "150", "inpainter.flux2_klein_steps", int, widget)
        assert len(emitted) == before_count
        assert widget.text() == "4"

        dynamic_settings._on_numeric_input_changed(host, "abc", "inpainter.flux2_klein_steps", int, widget)
        assert len(emitted) == before_count
        assert widget.text() == "4"

        # Focus-out fixup clamps invalid input automatically
        widget.setText("0")
        widget.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        assert widget.text() == "1"

        widget.setText("")
        widget.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        assert widget.text() == "20"
    finally:
        host.deleteLater()


def test_editor_inpaint_service_forwards_flux2_klein_steps(monkeypatch):
    fake_config = SimpleNamespace(
        cli=SimpleNamespace(use_gpu=False),
        inpainter=SimpleNamespace(
            inpainter="flux2-klein",
            inpainting_precision="bf16",
            force_use_torch_inpainting=False,
            inpainting_size=1024,
            blur_radius=0,
            flux2_klein_steps=3,
        ),
    )
    monkeypatch.setattr(
        "desktop_qt_ui.editor.controller_inpaint_service.get_config_service",
        lambda: SimpleNamespace(get_config=lambda: fake_config),
    )

    service = EditorControllerInpaintService(SimpleNamespace())
    snapshot = service._snapshot_inpaint_config()
    assert snapshot.inpainter == "flux2-klein"
    assert snapshot.flux2_klein_steps == 3

    seen_configs: list[InpainterConfig] = []

    async def fake_dispatch(**kwargs):
        seen_configs.append(kwargs["config"])
        return kwargs["image"]

    monkeypatch.setattr("manga_translator.inpainting.dispatch", fake_dispatch)

    img = np.zeros((16, 16, 3), dtype=np.uint8)
    mask = np.full((16, 16), 255, dtype=np.uint8)
    request = InpaintRequest(
        key=InpaintKey(document_id=1, mask_revision=1),
        image=img,
        mask=mask,
        delta=MaskDelta(added=mask, removed=np.zeros_like(mask), mask_revision=1),
        previous_artifact=None,
        config=InpaintConfigSnapshot(
            inpainter="flux2-klein",
            inpainting_precision="bf16",
            force_use_torch_inpainting=False,
            inpainting_size=1024,
            device="cpu",
            flux2_klein_steps=3,
        ),
    )

    out = asyncio.run(EditorControllerInpaintService._dispatch_inpaint(request, img, mask))
    assert out is not None
    assert len(seen_configs) == 1
    assert seen_configs[0].flux2_klein_steps == 3
