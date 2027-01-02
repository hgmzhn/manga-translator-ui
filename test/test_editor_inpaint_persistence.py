from __future__ import annotations

import json
import logging
import os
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


def test_manifest_rejects_missing_unsupported_versions_and_invalid_digests(
    tmp_path: Path,
):
    sidecar = tmp_path / "page_inpainted.png"
    sidecar.write_bytes(b"sidecar")
    mask = np.ones((3, 3), dtype=np.uint8) * 255
    valid_manifest = build_inpaint_manifest(mask, str(sidecar))
    assert inpaint_manifest_matches(valid_manifest, mask, str(sidecar))

    invalid_manifests = [
        None,
        {},
        {**valid_manifest, "version": 2},
        {**valid_manifest, "version": True},
        {**valid_manifest, "mask_sha256": "0" * 64},
        {**valid_manifest, "sidecar_sha256": "0" * 64},
    ]
    for manifest in invalid_manifests:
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


def test_loader_checks_dimensions_only_after_valid_manifest(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    sidecar_path = _masked_sidecar_path(source_path)
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (12, 5), (10, 200, 30)).save(sidecar_path)
    wrong_size_manifest = build_inpaint_manifest(mask, str(sidecar_path))

    loader = _loader()
    decoded: list[str] = []
    warnings: list[tuple] = []
    real_decode = loader.controller._load_detached_image_array

    def tracking_decode(path: str, image_size, resize: bool = False):
        decoded.append(path)
        return real_decode(path, image_size, resize)

    loader.controller._load_detached_image_array = tracking_decode
    loader.service.logger = SimpleNamespace(
        warning=lambda *args, **kwargs: warnings.append(args),
        error=lambda *args, **kwargs: None,
    )

    assert loader._load_inpaint_sidecar(
        str(sidecar_path), mask, (12, 10), wrong_size_manifest
    ) is None
    assert decoded == [str(sidecar_path)]
    assert any(
        "incompatible dimensions" in " ".join(str(part) for part in warning)
        for warning in warnings
    )

    Image.new("RGB", (12, 10), (10, 200, 30)).save(sidecar_path)
    matching_manifest = build_inpaint_manifest(mask, str(sidecar_path))
    decoded.clear()
    warnings.clear()
    loaded = loader._load_inpaint_sidecar(
        str(sidecar_path), mask, (12, 10), matching_manifest
    )
    assert loaded is not None
    assert loaded.image.shape == (10, 12, 3)
    assert decoded == [str(sidecar_path)]
    assert warnings == []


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


def _fail_json_replacement(monkeypatch, json_path: Path) -> None:
    from services import export_service as export_service_module

    real_replace = export_service_module._atomic_replace_file

    def fail_for_project_json(src, dst, **kwargs):
        if os.path.abspath(dst) == os.path.abspath(json_path):
            raise PermissionError("project JSON is locked")
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(
        export_service_module, "_atomic_replace_file", fail_for_project_json
    )


def test_save_editor_project_restores_previous_sidecar_when_json_commit_fails(
    tmp_path: Path, monkeypatch
):
    source_path, old_mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path),
        [],
        old_mask,
        {},
        inpaint_image=Image.new("RGB", (12, 10), (10, 200, 30)),
    )
    json_path = Path(find_json_path(str(source_path)))
    sidecar_path = _masked_sidecar_path(source_path)
    previous_json = json_path.read_bytes()
    previous_sidecar = sidecar_path.read_bytes()
    _fail_json_replacement(monkeypatch, json_path)

    new_mask = old_mask.copy()
    new_mask[8, 10] = 255
    with pytest.raises(PermissionError, match="project JSON is locked"):
        exporter.save_editor_project(
            str(source_path),
            [],
            new_mask,
            {},
            inpaint_image=Image.new("RGB", (12, 10), (220, 30, 40)),
        )

    assert json_path.read_bytes() == previous_json
    assert sidecar_path.read_bytes() == previous_sidecar
    assert list(sidecar_path.parent.glob("*.bak")) == []
    assert list(json_path.parent.glob("*.tmp")) == []


def test_save_editor_project_removes_new_sidecar_when_json_commit_fails(
    tmp_path: Path, monkeypatch
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], mask, {}, clear_inpaint=True
        )
    )
    sidecar_path = _masked_sidecar_path(source_path)
    previous_json = json_path.read_bytes()
    assert not sidecar_path.exists()
    _fail_json_replacement(monkeypatch, json_path)

    with pytest.raises(PermissionError, match="project JSON is locked"):
        exporter.save_editor_project(
            str(source_path),
            [],
            mask,
            {},
            inpaint_image=Image.new("RGB", (12, 10), (220, 30, 40)),
        )

    assert json_path.read_bytes() == previous_json
    assert not sidecar_path.exists()
    assert list(sidecar_path.parent.glob("*.bak")) == []


def test_save_editor_project_defers_clear_until_json_commit(
    tmp_path: Path, monkeypatch
):
    source_path, old_mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path),
        [],
        old_mask,
        {},
        inpaint_image=Image.new("RGB", (12, 10), (10, 200, 30)),
    )
    json_path = Path(find_json_path(str(source_path)))
    sidecar_path = _masked_sidecar_path(source_path)
    previous_json = json_path.read_bytes()
    previous_sidecar = sidecar_path.read_bytes()
    _fail_json_replacement(monkeypatch, json_path)
    new_mask = old_mask.copy()
    new_mask[8, 10] = 255

    with pytest.raises(PermissionError, match="project JSON is locked"):
        exporter.save_editor_project(
            str(source_path), [], new_mask, {}, clear_inpaint=True
        )

    assert json_path.read_bytes() == previous_json
    assert sidecar_path.read_bytes() == previous_sidecar


def test_backend_persist_restores_previous_sidecar_when_manifest_write_fails(
    tmp_path: Path, monkeypatch
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path),
        [],
        mask,
        {},
        inpaint_image=Image.new("RGB", (12, 10), (10, 200, 30)),
    )
    json_path = Path(find_json_path(str(source_path)))
    sidecar_path = _masked_sidecar_path(source_path)
    previous_json = json_path.read_bytes()
    previous_sidecar = sidecar_path.read_bytes()
    monkeypatch.setattr(
        exporter, "_write_inpaint_manifest_to_project", lambda *args, **kwargs: False
    )

    assert not exporter.persist_generated_inpaint(
        str(source_path),
        Image.new("RGB", (12, 10), (220, 30, 40)),
        mask,
        {},
    )
    assert json_path.read_bytes() == previous_json
    assert sidecar_path.read_bytes() == previous_sidecar
    assert list(sidecar_path.parent.glob("*.bak")) == []


def test_backend_persist_removes_new_sidecar_when_manifest_write_fails(
    tmp_path: Path, monkeypatch
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    exporter.save_editor_project(
        str(source_path), [], mask, {}, clear_inpaint=True
    )
    json_path = Path(find_json_path(str(source_path)))
    sidecar_path = _masked_sidecar_path(source_path)
    previous_json = json_path.read_bytes()
    assert not sidecar_path.exists()
    monkeypatch.setattr(
        exporter, "_write_inpaint_manifest_to_project", lambda *args, **kwargs: False
    )

    assert not exporter.persist_generated_inpaint(
        str(source_path),
        Image.new("RGB", (12, 10), (220, 30, 40)),
        mask,
        {},
    )
    assert json_path.read_bytes() == previous_json
    assert not sidecar_path.exists()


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


def test_metadata_update_stamps_generated_manifest_for_saved_mask(tmp_path: Path):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], mask, {}, clear_inpaint=True
        )
    )
    project = json.loads(json_path.read_text(encoding="utf-8"))
    project_entry = next(iter(project.values()))
    project_entry["regions"] = [{"marker": "keep-me"}]
    json_path.write_text(
        json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    translator = _make_translator_for_pipeline(source_path, tmp_path)
    sidecar = translator._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 180, dtype=np.uint8),
        mask=mask,
    )
    assert sidecar
    ctx = _make_pipeline_context(mask)
    # In load_text the raw mask can be injected into ctx and cleared again
    # before the metadata write-back; the saved JSON mask is authoritative.
    ctx.mask = None

    assert translator._update_existing_json_metadata_after_load_text(
        str(source_path), ctx
    )

    entry = _read_saved_entry(json_path)
    assert entry["regions"] == [{"marker": "keep-me"}]
    assert inpaint_manifest_matches(entry["inpaint_manifest"], mask, sidecar)


def test_metadata_update_does_not_stamp_manifest_for_different_saved_mask(
    tmp_path: Path,
):
    source_path, saved_mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], saved_mask, {}, clear_inpaint=True
        )
    )
    previous_json = json_path.read_bytes()
    different_mask = saved_mask.copy()
    different_mask[8, 10] = 255
    translator = _make_translator_for_pipeline(source_path, tmp_path)
    assert translator._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 180, dtype=np.uint8),
        mask=different_mask,
    )
    ctx = _make_pipeline_context(different_mask)
    ctx.mask = None

    assert translator._update_existing_json_metadata_after_load_text(
        str(source_path), ctx
    )

    assert "inpaint_manifest" not in _read_saved_entry(json_path)
    assert json_path.read_bytes() == previous_json


def test_metadata_update_does_not_stamp_manifest_after_sidecar_changed(
    tmp_path: Path,
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], mask, {}, clear_inpaint=True
        )
    )
    previous_json = json_path.read_bytes()
    translator = _make_translator_for_pipeline(source_path, tmp_path)
    sidecar = translator._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 180, dtype=np.uint8),
        mask=mask,
    )
    assert sidecar
    Path(sidecar).write_bytes(b"tampered sidecar bytes")
    ctx = _make_pipeline_context(mask)
    ctx.mask = None

    assert translator._update_existing_json_metadata_after_load_text(
        str(source_path), ctx
    )

    assert "inpaint_manifest" not in _read_saved_entry(json_path)
    assert json_path.read_bytes() == previous_json


def test_metadata_update_atomically_replaces_json_after_complete_write(
    tmp_path: Path, monkeypatch
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], mask, {}, clear_inpaint=True
        )
    )
    project = json.loads(json_path.read_text(encoding="utf-8"))
    next(iter(project.values()))["regions"] = [{"marker": "keep-me"}]
    json_path.write_text(
        json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    previous_json = json_path.read_bytes()
    translator = _make_translator_for_pipeline(source_path, tmp_path)
    sidecar = translator._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 180, dtype=np.uint8),
        mask=mask,
    )
    assert sidecar
    ctx = _make_pipeline_context(mask)
    ctx.mask = None

    from manga_translator import manga_translator as manga_translator_module

    real_replace = manga_translator_module.os.replace
    staged = {}

    def observe_replace(src, dst):
        staged["src"] = Path(src)
        staged["dst"] = Path(dst)
        staged["original_before_replace"] = Path(dst).read_bytes()
        staged["temp_before_replace"] = Path(src).read_bytes()
        real_replace(src, dst)

    monkeypatch.setattr(manga_translator_module.os, "replace", observe_replace)

    assert translator._update_existing_json_metadata_after_load_text(
        str(source_path), ctx
    )

    assert staged["dst"] == json_path
    assert staged["src"].parent == json_path.parent
    assert staged["original_before_replace"] == previous_json
    staged_project = json.loads(staged["temp_before_replace"].decode("utf-8"))
    staged_entry = next(iter(staged_project.values()))
    assert staged_entry["regions"] == [{"marker": "keep-me"}]
    assert inpaint_manifest_matches(staged_entry["inpaint_manifest"], mask, sidecar)
    assert not list(json_path.parent.glob(f".{json_path.name}.*.tmp"))


@pytest.mark.parametrize("failure_stage", ["fsync", "replace"])
def test_metadata_update_preserves_json_when_atomic_commit_fails(
    tmp_path: Path, monkeypatch, failure_stage
):
    source_path, mask = _make_source(tmp_path)
    exporter = ExportService()
    json_path = Path(
        exporter.save_editor_project(
            str(source_path), [], mask, {}, clear_inpaint=True
        )
    )
    project = json.loads(json_path.read_text(encoding="utf-8"))
    next(iter(project.values()))["regions"] = [{"marker": "keep-me"}]
    json_path.write_text(
        json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    previous_json = json_path.read_bytes()
    translator = _make_translator_for_pipeline(source_path, tmp_path)
    sidecar = translator._save_inpainted_image(
        str(source_path),
        np.full((10, 12, 3), 180, dtype=np.uint8),
        mask=mask,
    )
    assert sidecar
    ctx = _make_pipeline_context(mask)
    ctx.mask = None

    from manga_translator import manga_translator as manga_translator_module

    def fail_write(*args, **kwargs):
        raise OSError("simulated metadata write failure")

    monkeypatch.setattr(
        manga_translator_module.os, failure_stage, fail_write
    )

    assert not translator._update_existing_json_metadata_after_load_text(
        str(source_path), ctx
    )

    assert json_path.read_bytes() == previous_json
    assert not list(json_path.parent.glob(f".{json_path.name}.*.tmp"))
