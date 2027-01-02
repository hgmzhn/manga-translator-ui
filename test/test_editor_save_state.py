import _bootstrap  # noqa: F401, I001

import concurrent.futures
from types import SimpleNamespace
from typing import ClassVar

import numpy as np
import pytest

from editor.controller_export_service import EditorControllerExportService
from editor.document_state import ExportBase
from editor.inpaint_state import InpaintArtifact, InpaintKey


class _History:
    def __init__(self):
        self.clean = False

    def mark_clean(self):
        self.clean = True


class _Model:
    def __init__(
        self, source_path, source_image, *, mask=None, artifact=None, display_image=None
    ):
        self.source_path = str(source_path)
        self.source_image = source_image
        self.mask = mask
        self.artifact = artifact
        self.display_image = display_image
        self.ready_calls = 0

    def get_source_image_path(self):
        return self.source_path

    def get_image(self):
        return self.source_image

    def get_regions(self):
        return [{"translation": "saved text"}]

    def get_refined_mask(self):
        return self.mask

    def get_raw_mask(self):
        return None

    def get_ready_inpaint_artifact(self):
        self.ready_calls += 1
        return self.artifact

    def get_paint_overlay_image(self):
        return None

    def get_stamp_overlay_image(self):
        return None

    def get_paste_overlays(self):
        return []

    def get_display_layers(self):
        image = self.display_image
        if image is None:
            image = self.artifact.image if self.artifact is not None else self.source_image
        return SimpleNamespace(inpaint_display_image=image)

    def get_export_base(self):
        if self.mask is None or not np.any(self.mask):
            return ExportBase(
                "source", self.source_image, self.source_image, None, None
            )
        if self.artifact is not None:
            return ExportBase(
                "paired",
                self.source_image,
                self.artifact.image,
                self.artifact.mask,
                self.artifact.key,
            )
        return ExportBase(
            "backend_inpaint",
            self.source_image,
            self.source_image,
            self.mask,
            InpaintKey(7, 13),
        )


class _Controller:
    def __init__(self, source_path, *, mask=None, artifact=None, display_image=None):
        self.base_image = np.full((8, 8, 3), 23, dtype=np.uint8)
        self.model = _Model(
            source_path,
            self.base_image,
            mask=mask,
            artifact=artifact,
            display_image=display_image,
        )
        self.history_service = _History()
        self.logger = SimpleNamespace(
            error=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        )
        self.config_service = SimpleNamespace(
            get_config=lambda: SimpleNamespace(
                model_dump=lambda: {"app": {}, "cli": {}}
            )
        )
        self.commits = 0

    def commit_pending_edits(self):
        self.commits += 1

    def get_toast_manager(self):
        return None


class _PersistenceService:
    calls: ClassVar[list] = []
    saved_images: ClassVar[list[np.ndarray]] = []
    sidecar_path = None

    def save_editor_project(self, source_path, regions, mask, config, **kwargs):
        self.calls.append((regions, None, source_path, mask, config, kwargs))

    def save_inpainted_image(self, _source_path, image, _config):
        self.saved_images.append(np.array(image, copy=True))

    def delete_inpainted_image(self, _source_path):
        if self.sidecar_path is None:
            return False
        self.sidecar_path.unlink(missing_ok=True)
        return True

    def build_output_path(self, _config, source_path):
        return str(source_path) + ".export.png"


class _RenderParameterService:
    def export_parameters_for_backend(self, _index, _region):
        return {}


def _ready_artifact(mask_value=255, image_value=173):
    return InpaintArtifact(
        key=InpaintKey(document_id=7, mask_revision=13),
        mask=np.full((8, 8), mask_value, dtype=np.uint8),
        image=np.full((8, 8, 3), image_value, dtype=np.uint8),
    )


def _completed_future():
    future = concurrent.futures.Future()
    future.set_result(None)
    return future


def test_inpaint_artifact_owns_immutable_arrays():
    source_mask = np.full((3, 4), 29, dtype=np.uint8)
    source_image = np.full((3, 4, 3), 47, dtype=np.uint8)
    artifact = InpaintArtifact(
        key=InpaintKey(1, 3),
        mask=source_mask,
        image=source_image,
    )

    source_mask[:] = 0
    source_image[:] = 0

    assert np.all(artifact.mask == 29)
    assert np.all(artifact.image == 47)
    assert not artifact.mask.flags.writeable
    assert not artifact.image.flags.writeable
    with pytest.raises(ValueError):
        artifact.mask[:] = 5
    with pytest.raises(ValueError):
        artifact.image[:] = 6


def test_save_editor_state_with_empty_mask_deletes_sidecar_without_exporting(
    monkeypatch, tmp_path
):
    from services import export_service

    _PersistenceService.calls.clear()
    _PersistenceService.saved_images.clear()
    monkeypatch.setattr(export_service, "ExportService", _PersistenceService)
    source_path = tmp_path / "page.png"
    source_path.touch()
    stale_sidecar = tmp_path / "stale_inpainted.png"
    stale_sidecar.write_bytes(b"stale")
    _PersistenceService.sidecar_path = stale_sidecar
    empty_mask = np.zeros((8, 8), dtype=np.uint8)
    controller = _Controller(source_path, mask=empty_mask)
    service = EditorControllerExportService(controller)
    submitted = []
    monkeypatch.setattr(service, "_submit_job", lambda job: submitted.append(job))

    assert service.save_editor_state() is True
    assert controller.commits == 1
    assert controller.history_service.clean is True
    assert controller.model.ready_calls == 0
    assert submitted == []
    assert len(_PersistenceService.calls) == 1
    regions, _json_path, saved_source_path, mask, _config, _kwargs = (
        _PersistenceService.calls[0]
    )
    assert regions == [{"translation": "saved text"}]
    assert saved_source_path == str(source_path)
    assert np.array_equal(mask, empty_mask)
    assert not stale_sidecar.exists()

    service.shutdown()


def test_save_uses_current_in_memory_inpaint_image(monkeypatch, tmp_path):
    from services import export_service

    _PersistenceService.calls.clear()
    _PersistenceService.saved_images.clear()
    monkeypatch.setattr(export_service, "ExportService", _PersistenceService)
    source_path = tmp_path / "page.png"
    source_path.touch()
    artifact = _ready_artifact()
    controller = _Controller(
        source_path,
        mask=artifact.mask.copy(),
        display_image=artifact.image,
    )
    service = EditorControllerExportService(controller)

    assert service.save_editor_state() is True
    assert controller.model.ready_calls == 0
    assert np.array_equal(_PersistenceService.calls[0][3], artifact.mask)
    assert np.array_equal(_PersistenceService.saved_images[0], artifact.image)
    assert service.unfinished_count() == 0

    service.shutdown()


def test_export_uses_mask_and_image_from_one_ready_artifact(monkeypatch, tmp_path):
    from editor import controller_export_service as export_module

    monkeypatch.setattr(
        export_module,
        "get_render_parameter_service",
        lambda: _RenderParameterService(),
    )
    source_path = tmp_path / "page.png"
    source_path.touch()
    artifact = _ready_artifact(mask_value=255, image_value=149)
    model_mask = artifact.mask.copy()
    controller = _Controller(source_path, mask=model_mask, artifact=artifact)
    service = EditorControllerExportService(controller)
    submitted = []
    monkeypatch.setattr(
        service,
        "_submit_job",
        lambda job: submitted.append(job) or _completed_future(),
    )

    assert service.export_image() is not None
    assert controller.model.ready_calls == 0
    assert len(submitted) == 1
    controller.base_image[:] = 99
    assert np.all(np.asarray(submitted[0].export_base.source_image) == 23)
    assert np.array_equal(submitted[0].export_base.mask, artifact.mask)
    assert np.array_equal(submitted[0].export_base.mask, model_mask)
    assert np.array_equal(submitted[0].export_base.render_image, artifact.image)
    assert submitted[0].export_base.render_image.flags.writeable
    assert not np.shares_memory(
        submitted[0].export_base.render_image,
        artifact.image,
    )
    submitted[0].release_resources()
    service.shutdown()


def test_save_does_not_wait_for_inpaint_and_export_still_queues_backend(
    monkeypatch, tmp_path
):
    from editor import controller_export_service as export_module
    from services import export_service

    monkeypatch.setattr(
        export_module,
        "get_render_parameter_service",
        lambda: _RenderParameterService(),
    )

    _PersistenceService.calls.clear()
    _PersistenceService.saved_images.clear()
    monkeypatch.setattr(export_service, "ExportService", _PersistenceService)
    source_path = tmp_path / "page.png"
    source_path.touch()
    mask = np.full((8, 8), 255, dtype=np.uint8)
    display_image = np.full((8, 8, 3), 77, dtype=np.uint8)
    controller = _Controller(
        source_path,
        mask=mask,
        display_image=display_image,
    )
    service = EditorControllerExportService(controller)
    submitted = []
    monkeypatch.setattr(
        service,
        "_submit_job",
        lambda job: submitted.append(job) or _completed_future(),
    )

    assert service.save_editor_state() is True
    assert controller.model.ready_calls == 0
    assert np.array_equal(_PersistenceService.calls[0][3], mask)
    assert np.array_equal(_PersistenceService.saved_images[0], display_image)
    assert controller.history_service.clean is True

    assert service.export_image() is not None
    assert controller.model.ready_calls == 0
    assert len(submitted) == 1
    assert submitted[0].export_base.kind == "backend_inpaint"
    assert np.array_equal(submitted[0].export_base.mask, mask)

    submitted[0].release_resources()
    service.shutdown()


def test_save_editor_state_invalidates_prefetched_document(monkeypatch, tmp_path):
    import threading

    from PIL import Image

    from editor.controller_document_service import EditorControllerDocumentService
    from editor.document_state import DocumentSnapshot
    from services import export_service

    _PersistenceService.calls.clear()
    _PersistenceService.saved_images.clear()
    monkeypatch.setattr(export_service, "ExportService", _PersistenceService)

    source_path = tmp_path / "page.png"
    Image.new("RGB", (8, 8), "white").save(source_path)

    doc_service = EditorControllerDocumentService.__new__(
        EditorControllerDocumentService
    )
    doc_service._prefetch_lock = threading.RLock()
    doc_service._prefetched_documents = {}
    doc_service._prefetch_key_versions = {}
    doc_service._prefetched_document_versions = {}
    doc_service._desired_prefetch_keys = set()

    key = doc_service._prefetch_key(str(source_path))
    doc_service._prefetched_documents[key] = DocumentSnapshot(
        source_path=str(source_path),
        image=Image.new("RGB", (8, 8), "white"),
        display_image_path=str(source_path),
        regions=[{"translation": "stale"}],
    )
    doc_service._prefetched_document_versions[key] = 0

    controller = _Controller(source_path)
    controller.document_service = doc_service
    service = EditorControllerExportService(controller)

    assert service.save_editor_state() is True
    assert doc_service._take_prefetched_document(str(source_path)) is None
    assert doc_service._prefetch_key_versions[key] == 1

    service.shutdown()


def test_export_image_clears_pending_auto_export_on_success(monkeypatch, tmp_path):
    from editor import controller_export_service as export_module
    from editor.controller_document_service import EditorControllerDocumentService

    monkeypatch.setattr(
        export_module,
        "get_render_parameter_service",
        lambda: _RenderParameterService(),
    )
    source_path = tmp_path / "page.png"
    source_path.touch()

    doc_service = EditorControllerDocumentService.__new__(
        EditorControllerDocumentService
    )
    doc_service._pending_auto_export = True

    controller = _Controller(source_path)
    controller.document_service = doc_service
    service = EditorControllerExportService(controller)
    submitted = []
    monkeypatch.setattr(
        service,
        "_submit_job",
        lambda job: submitted.append(job) or _completed_future(),
    )

    assert service.export_image(automatic=False) is not None
    assert doc_service._pending_auto_export is False
    submitted[0].release_resources()
    service.shutdown()


def test_save_editor_state_skips_rewriting_unchanged_loaded_inpaint_sidecar(
    monkeypatch, tmp_path
):
    from PIL import Image
    from editor.document_state import DocumentSnapshot, LoadedInpaintSidecar
    from editor.session import EditorSession
    from manga_translator.utils.path_manager import get_inpainted_path
    from services import export_service

    source_path = tmp_path / "page.png"
    source_img = Image.new("RGB", (8, 8), (20, 20, 20))
    source_img.save(source_path)

    inpainted_path = get_inpainted_path(str(source_path), create_dir=True)
    inpainted_arr = np.full((8, 8, 3), 180, dtype=np.uint8)
    Image.fromarray(inpainted_arr).save(inpainted_path)
    st = (tmp_path / "manga_translator_work" / "inpainted" / "page_inpainted.png").stat()
    sig = (st.st_mtime_ns, st.st_size)

    mask = np.full((8, 8), 255, dtype=np.uint8)
    session = EditorSession()
    session.load_document(
        DocumentSnapshot(
            source_path=str(source_path),
            image=source_img,
            regions=[{"translation": "edited text"}],
            raw_mask=mask,
            inpaint_sidecar=LoadedInpaintSidecar(
                inpainted_arr, path=inpainted_path, file_signature=sig
            ),
        )
    )

    class _SessionModel:
        def get_source_image_path(self):
            return session.get_source_image_path()

        def get_image(self):
            return session.get_image()

        def get_regions(self):
            return session.get_regions()

        def get_refined_mask(self):
            return session.get_effective_mask()

        def get_raw_mask(self):
            return session.get_effective_mask()

        def get_display_layers(self):
            return session.get_display_layers()

        def get_paint_overlay_image(self):
            return None

        def get_stamp_overlay_image(self):
            return None

        def get_paste_overlays(self):
            return []

        def is_inpaint_image_persisted(self, image, target_path):
            return session.is_inpaint_image_persisted(image, target_path)

        def mark_inpaint_image_persisted(self, image, target_path, file_signature=None):
            session.mark_inpaint_image_persisted(
                image, target_path, file_signature=file_signature
            )

        def clear_persisted_inpaint(self):
            session.clear_persisted_inpaint()

    saved_calls = []
    project_calls = []

    class _SpyPersistence:
        def save_editor_project(self, src, regions, msk, cfg, **kwargs):
            project_calls.append((src, regions))

        def save_inpainted_image(self, src, image, cfg):
            saved_calls.append(np.array(image, copy=True))
            out_path = get_inpainted_path(src, create_dir=True)
            Image.fromarray(np.asarray(image)).save(out_path)
            return out_path

        def delete_inpainted_image(self, src):
            out_path = get_inpainted_path(src, create_dir=False)
            if out_path and (tmp_path / "manga_translator_work" / "inpainted" / "page_inpainted.png").exists():
                (tmp_path / "manga_translator_work" / "inpainted" / "page_inpainted.png").unlink()
                return True
            return False

    monkeypatch.setattr(export_service, "ExportService", _SpyPersistence)
    controller = _Controller(source_path)
    controller.model = _SessionModel()
    service = EditorControllerExportService(controller)

    # 1. Text-only save skips rewriting unchanged sidecar PNG
    assert service.save_editor_state() is True
    assert len(project_calls) == 1
    assert len(saved_calls) == 0

    # 2. If sidecar file is deleted externally, save MUST rewrite it
    (tmp_path / "manga_translator_work" / "inpainted" / "page_inpainted.png").unlink()
    assert service.save_editor_state() is True
    assert len(saved_calls) == 1

    # 3. Subsequent save without inpaint changes skips rewriting again
    assert service.save_editor_state() is True
    assert len(saved_calls) == 1

    # 4. Installing a new inpaint artifact clears stale persisted ref, triggers one write, then skips again
    new_artifact = InpaintArtifact(
        key=session.get_inpaint_key(),
        mask=mask,
        image=np.full((8, 8, 3), 99, dtype=np.uint8),
    )
    assert session.install_inpaint_artifact(new_artifact) is True
    assert session._document._persisted_inpaint is None
    assert service.save_editor_state() is True
    assert len(saved_calls) == 2
    assert np.all(saved_calls[-1] == 99)

    assert service.save_editor_state() is True
    assert len(saved_calls) == 2

    # 5. Export worker written signature protects against concurrent disk overwrite before callback
    worker_artifact = InpaintArtifact(
        key=session.get_inpaint_key(),
        mask=mask,
        image=np.full((8, 8, 3), 55, dtype=np.uint8),
    )
    stale_sig = (1, 1)  # simulates worker's write signature before disk was overwritten
    assert session.install_inpaint_artifact(worker_artifact) is True
    session.mark_inpaint_image_persisted(
        worker_artifact.image, inpainted_path, file_signature=stale_sig
    )
    assert session.is_inpaint_image_persisted(worker_artifact.image, inpainted_path) is False
    assert service.save_editor_state() is True
    assert len(saved_calls) == 3
    assert np.all(saved_calls[-1] == 55)

    # 6. Clearing mask immediately drops persisted ref and deletes sidecar on save
    session.replace_masks(raw=np.zeros((8, 8), dtype=np.uint8), refined=np.zeros((8, 8), dtype=np.uint8))
    assert session._document._persisted_inpaint is None
    assert service.save_editor_state() is True
    assert not (tmp_path / "manga_translator_work" / "inpainted" / "page_inpainted.png").exists()

    service.shutdown()
