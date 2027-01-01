from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from editor.controller_export_service import EditorControllerExportService, ExportJob
from editor.document_load_worker import DocumentLoadWorker
from editor.document_state import ExportBase
from editor.inpaint_persistence import (
    build_inpaint_manifest,
    inpaint_manifest_matches,
    mask_sha256,
)
from editor.inpaint_state import InpaintArtifact, InpaintKey
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils.path_manager import find_json_path, get_inpainted_path
from services.export_service import BackendRenderResult, ExportService
from services.file_service import FileService


LOGGER = logging.getLogger(__name__)


def _make_source(tmp_path: Path) -> tuple[Path, np.ndarray]:
    source_path = tmp_path / "page.png"
    Image.new("RGB", (12, 10), (240, 240, 240)).save(source_path)
    mask = np.zeros((10, 12), dtype=np.uint8)
    mask[2:6, 3:8] = 255
    return source_path, mask


def _masked_sidecar_path(source_path: Path) -> Path:
    return Path(get_inpainted_path(str(source_path), create_dir=False))


def _project_entry(source_path: Path) -> dict:
    json_path = find_json_path(str(source_path))
    assert json_path
    with open(json_path, "r", encoding="utf-8") as handle:
        return json.load(handle)[str(source_path.resolve())]


def test_manifest_binds_normalized_mask_and_sidecar_bytes(tmp_path: Path):
    sidecar = tmp_path / "page_inpainted.png"
    sidecar.write_bytes(b"sidecar-v1")
    mask = np.zeros((4, 5), dtype=np.uint8)
    mask[1, 2] = 17

    manifest = build_inpaint_manifest(mask, str(sidecar))

    assert manifest["version"] == 1
    assert inpaint_manifest_matches(
        manifest, np.where(mask > 0, 255, 0).astype(np.uint8), str(sidecar)
    )
    assert mask_sha256(mask) == mask_sha256((mask > 0).astype(np.uint8))

    changed_mask = mask.copy()
    changed_mask[3, 4] = 255
    assert not inpaint_manifest_matches(manifest, changed_mask, str(sidecar))

    sidecar.write_bytes(b"sidecar-v2")
    assert not inpaint_manifest_matches(manifest, mask, str(sidecar))


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        {},
        {"version": 2, "mask_sha256": "0" * 64, "sidecar_sha256": "0" * 64},
        {"version": True, "mask_sha256": "0" * 64, "sidecar_sha256": "0" * 64},
    ],
)
def test_manifest_rejects_missing_or_unsupported_versions(tmp_path: Path, manifest):
    sidecar = tmp_path / "page_inpainted.png"
    sidecar.write_bytes(b"sidecar")
    mask = np.ones((3, 3), dtype=np.uint8) * 255

    assert not inpaint_manifest_matches(manifest, mask, str(sidecar))


def test_file_service_propagates_manifest(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    service = ExportService()
    service.save_editor_project(
        str(source_path),
        [],
        mask,
        {},
        inpaint_image=Image.new("RGB", (12, 10), (10, 200, 30)),
    )
    manifest = _project_entry(source_path)["inpaint_manifest"]

    file_service = object.__new__(FileService)
    file_service.logger = LOGGER
    file_service.config_service = SimpleNamespace(get_config=lambda: None)
    regions, raw_mask, _, overlays = file_service.load_translation_json(
        str(source_path)
    )

    assert regions == []
    assert np.array_equal(raw_mask, mask)
    assert overlays["inpaint_manifest"] == manifest


def _decode_image(path: str, image_size, resize: bool = False):
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB"))


def _loader() -> DocumentLoadWorker:
    worker = object.__new__(DocumentLoadWorker)
    worker.service = SimpleNamespace(logger=LOGGER)
    worker.controller = SimpleNamespace(
        _load_detached_image_array=_decode_image
    )
    return worker


def test_loader_accepts_matching_manifest_and_rejects_stale_sidecar(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    service = ExportService()
    service.save_editor_project(
        str(source_path),
        [],
        mask,
        {},
        inpaint_image=Image.new("RGB", (12, 10), (10, 200, 30)),
    )
    entry = _project_entry(source_path)
    manifest = entry["inpaint_manifest"]
    sidecar_path = _masked_sidecar_path(source_path)

    loader = _loader()
    assert loader._load_inpaint_sidecar(
        str(sidecar_path), mask, (12, 10), manifest
    ) is not None
    assert loader._load_inpaint_sidecar(
        str(sidecar_path), mask, (12, 10), None
    ) is None

    changed_mask = mask.copy()
    changed_mask[8, 10] = 255
    assert loader._load_inpaint_sidecar(
        str(sidecar_path), changed_mask, (12, 10), manifest
    ) is None


class _FakeModel:
    def __init__(
        self,
        source_path: str,
        mask: np.ndarray,
        ready: InpaintArtifact | None,
        stale_display: object | None,
    ):
        self._source_path = source_path
        self._mask = mask
        self._ready = ready
        self._stale_display = stale_display

    def get_source_image_path(self):
        return self._source_path

    def get_image(self):
        return Image.new("RGB", (12, 10), (240, 240, 240))

    def get_regions(self):
        return []

    def get_refined_mask(self):
        return self._mask

    def get_raw_mask(self):
        return None

    def get_ready_inpaint_artifact(self):
        return self._ready

    def get_display_layers(self):
        return SimpleNamespace(inpaint_display_image=self._stale_display)

    def get_paint_overlay_image(self):
        return None

    def get_stamp_overlay_image(self):
        return None

    def get_paste_overlays(self):
        return []

    def is_detect_only(self):
        return False


class _FakeController:
    def __init__(self, model: _FakeModel):
        self.model = model
        self.logger = LOGGER
        self.config_service = SimpleNamespace(
            get_config=lambda: SimpleNamespace(model_dump=lambda: {})
        )
        self.history_service = SimpleNamespace(
            is_clean=lambda: False,
            mark_clean=lambda: None,
        )
        self.view = SimpleNamespace(logic=SimpleNamespace())
        self.document_service = SimpleNamespace(
            invalidate_prefetched_document=lambda _path: None
        )
        self.toast = SimpleNamespace(show_success=lambda *args, **kwargs: None)

    def commit_pending_edits(self):
        pass

    def get_toast_manager(self):
        return self.toast


def _controller_for(
    source_path: Path,
    mask: np.ndarray,
    ready: InpaintArtifact | None,
    stale_display: object | None,
) -> EditorControllerExportService:
    controller = _FakeController(
        _FakeModel(str(source_path), mask, ready, stale_display)
    )
    return EditorControllerExportService(controller)


def _shutdown(service: EditorControllerExportService) -> None:
    service._executor.shutdown(wait=True)


def test_controller_save_discards_stale_display_sidecar_without_ready_artifact(
    tmp_path: Path,
):
    source_path, old_mask = _make_source(tmp_path)
    exporter = ExportService()
    stale_image = Image.new("RGB", (12, 10), (10, 100, 220))
    exporter.save_editor_project(
        str(source_path), [], old_mask, {}, inpaint_image=stale_image
    )
    sidecar_path = _masked_sidecar_path(source_path)
    assert sidecar_path.exists()
    assert "inpaint_manifest" in _project_entry(source_path)

    new_mask = old_mask.copy()
    new_mask[8, 2] = 255
    service = _controller_for(
        source_path, new_mask, ready=None, stale_display=np.asarray(stale_image)
    )
    try:
        assert service.save_editor_state() is True
    finally:
        _shutdown(service)

    assert not sidecar_path.exists()
    entry = _project_entry(source_path)
    assert "inpaint_manifest" not in entry
    assert entry["mask_raw"] is not None


def test_controller_save_persists_only_ready_artifact_and_manifest(
    tmp_path: Path,
):
    source_path, mask = _make_source(tmp_path)
    ready_image = np.full((10, 12, 3), 255, dtype=np.uint8)
    ready_image[..., 0] = 220
    ready = InpaintArtifact(InpaintKey(1, 1), mask, ready_image)
    stale_image = Image.new("RGB", (12, 10), (10, 100, 220))

    service = _controller_for(
        source_path, mask, ready=ready, stale_display=stale_image
    )
    try:
        assert service.save_editor_state() is True
    finally:
        _shutdown(service)

    sidecar_path = _masked_sidecar_path(source_path)
    with Image.open(sidecar_path) as saved:
        saved_array = np.asarray(saved.convert("RGB"))
    assert np.array_equal(saved_array, np.asarray(ready_image))
    entry = _project_entry(source_path)
    assert inpaint_manifest_matches(
        entry["inpaint_manifest"], mask, str(sidecar_path)
    )


def test_backend_persist_writes_only_when_saved_mask_matches(tmp_path: Path):
    source_path, old_mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path), [], old_mask, {}, clear_inpaint=True
    )
    generated = Image.new("RGB", (12, 10), (20, 210, 40))

    assert exporter.persist_generated_inpaint(
        str(source_path), generated, old_mask, {}
    )
    sidecar_path = _masked_sidecar_path(source_path)
    entry = _project_entry(source_path)
    assert inpaint_manifest_matches(
        entry["inpaint_manifest"], old_mask, str(sidecar_path)
    )

    # The editor saves a newer mask while the old backend job is still running.
    new_mask = old_mask.copy()
    new_mask[8, 2] = 255
    exporter.save_editor_project(
        str(source_path), [], new_mask, {}, clear_inpaint=True
    )
    assert not sidecar_path.exists()

    stale_generated = Image.new("RGB", (12, 10), (230, 30, 30))
    assert not exporter.persist_generated_inpaint(
        str(source_path), stale_generated, old_mask, {}
    )
    assert not sidecar_path.exists()
    entry = _project_entry(source_path)
    assert "inpaint_manifest" not in entry
    assert inpaint_manifest_matches(
        entry.get("inpaint_manifest"), new_mask, None
    ) is False


def test_execute_export_job_persists_generated_sidecar_with_manifest(
    tmp_path: Path, monkeypatch
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path), [], mask, {}, clear_inpaint=True
    )
    source_image = Image.open(source_path).convert("RGB")
    key = InpaintKey(1, 1)
    export_base = ExportBase(
        "backend_inpaint", source_image, source_image, mask, key
    )
    job = ExportJob(
        automatic=True,
        source_path=str(source_path),
        output_path=str(tmp_path / "exported.png"),
        export_base=export_base,
        regions=[],
        config={"cli": {"save_quality": 95}},
    )
    generated = np.full((10, 12, 3), 180, dtype=np.uint8)
    rendered = Image.new("RGB", (12, 10), (120, 120, 120))

    monkeypatch.setattr(
        exporter, "_build_load_text_payload", lambda *args, **kwargs: {}
    )
    monkeypatch.setattr(
        exporter, "_prepare_translator_params", lambda _config: {}
    )
    monkeypatch.setattr(
        exporter,
        "_execute_backend_render",
        lambda *args, **kwargs: BackendRenderResult(rendered, generated),
    )
    try:
        result = exporter.execute_export_job(job)
        assert result.error is None
        assert result.inpainted_persisted is True
        assert result.generated_inpainted_image is not None
        assert Path(job.output_path).is_file()
        sidecar_path = _masked_sidecar_path(source_path)
        entry = _project_entry(source_path)
        assert inpaint_manifest_matches(
            entry["inpaint_manifest"], mask, str(sidecar_path)
        )
    finally:
        job.release_resources()


def _make_translator_for_pipeline(source_path: Path, tmp_path: Path) -> MangaTranslator:
    translator = object.__new__(MangaTranslator)
    translator.save_quality = 95
    translator.verbose = False
    translator.text_output_file = str(tmp_path / "automatic_project.json")
    translator.font_family = ""
    translator.template = False
    translator.save_text = True
    translator.translate_json_only = False
    translator.generate_and_export = False
    translator.save_mask = True
    return translator


def _make_pipeline_context(mask: np.ndarray) -> SimpleNamespace:
    return SimpleNamespace(
        text_regions=[],
        mask=mask,
        img_rendered=None,
        original_size=(12, 10),
        input=None,
        detect_only_complete=False,
        used_imported_yolo_labels=False,
        skip_font_scaling=True,
    )


def _read_saved_entry(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return next(iter(json.load(handle).values()))


def test_automatic_translation_stamps_manifest_on_sidecar_and_json(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    translator = _make_translator_for_pipeline(source_path, tmp_path)
    inpainted = np.full((10, 12, 3), 180, dtype=np.uint8)

    sidecar = translator._save_inpainted_image(
        str(source_path), inpainted, mask=mask
    )
    assert sidecar
    assert translator._save_text_to_file(
        str(source_path), _make_pipeline_context(mask), None
    )

    entry = _read_saved_entry(Path(translator.text_output_file))
    assert inpaint_manifest_matches(entry["inpaint_manifest"], mask, sidecar)


def test_json_rewrite_preserves_only_a_valid_manifest(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    first = _make_translator_for_pipeline(source_path, tmp_path)
    sidecar = first._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 190, dtype=np.uint8),
        mask=mask,
    )
    assert first._save_text_to_file(
        str(source_path), _make_pipeline_context(mask), None
    )
    json_path = Path(first.text_output_file)
    original_manifest = _read_saved_entry(json_path)["inpaint_manifest"]

    # A JSON-only backend rewrite has no sidecar-generation record in memory,
    # but the manifest already on disk is still valid and must survive.
    second = _make_translator_for_pipeline(source_path, tmp_path)
    assert second._save_text_to_file(
        str(source_path), _make_pipeline_context(mask), None
    )
    assert _read_saved_entry(json_path)["inpaint_manifest"] == original_manifest

    # The mask changed without rebuilding the sidecar: the old manifest must
    # not be copied forward, or reload would trust an unrelated inpaint base.
    changed_mask = mask.copy()
    changed_mask[8, 2] = 255
    assert second._save_text_to_file(
        str(source_path), _make_pipeline_context(changed_mask), None
    )
    entry = _read_saved_entry(json_path)
    assert "inpaint_manifest" not in entry
    assert not inpaint_manifest_matches(
        original_manifest, changed_mask, sidecar
    )
