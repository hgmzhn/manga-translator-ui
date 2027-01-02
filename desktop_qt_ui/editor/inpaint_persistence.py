"""Compatibility re-exports for the core inpaint manifest helpers."""

from manga_translator.utils.inpaint_manifest import (
    INPAINT_MANIFEST_VERSION,
    _as_binary_mask,
    _is_sha256_hex,
    build_inpaint_manifest,
    file_sha256,
    inpaint_manifest_matches,
    mask_sha256,
    mask_sha256_from_json_entry,
)

__all__ = [
    "INPAINT_MANIFEST_VERSION",
    "build_inpaint_manifest",
    "file_sha256",
    "inpaint_manifest_matches",
    "mask_sha256",
    "mask_sha256_from_json_entry",
]
