"""Persistence and validation helpers for editor inpaint sidecars.

An inpaint sidecar is only meaningful for the exact mask it was generated
from.  The project JSON stores a small manifest that binds the current mask
to the sidecar bytes so a stale or interrupted save can never be mistaken
for a valid edited base image.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Any, Optional

import cv2
import numpy as np


INPAINT_MANIFEST_VERSION = 1
_MASK_DIGEST_DOMAIN = b"manga-translator-inpaint-mask-v1\0"
_HEX_DIGITS = frozenset("0123456789abcdef")


def _as_binary_mask(mask: Any) -> np.ndarray:
    array = np.asarray(mask)
    if array.ndim == 3:
        array = array[..., 0]
    if array.ndim != 2:
        raise ValueError(f"mask must be 2-D, got shape {array.shape}")

    if (
        array.dtype == np.uint8
        and np.all((array == 0) | (array == 255))
    ):
        binary = array
    else:
        binary = np.where(array > 0, 255, 0).astype(np.uint8)
    return np.ascontiguousarray(binary)


def mask_sha256(mask: Any) -> str:
    """Return a stable digest for a binary mask (nonzero pixels are 255)."""
    binary = _as_binary_mask(mask)
    digest = hashlib.sha256()
    digest.update(_MASK_DIGEST_DOMAIN)
    digest.update(f"{binary.shape[0]}x{binary.shape[1]}:".encode("ascii"))
    digest.update(binary.tobytes())
    return digest.hexdigest()


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _HEX_DIGITS for char in value)
    )


def build_inpaint_manifest(mask: Any, sidecar_path: str) -> dict[str, Any]:
    if mask is None:
        raise ValueError("cannot build an inpaint manifest without a mask")
    if not sidecar_path:
        raise ValueError("cannot build an inpaint manifest without a sidecar")
    return {
        "version": INPAINT_MANIFEST_VERSION,
        "mask_sha256": mask_sha256(mask),
        "sidecar_sha256": file_sha256(sidecar_path),
    }


def inpaint_manifest_matches(
    manifest: Any,
    mask: Any,
    sidecar_path: Optional[str],
) -> bool:
    """Return True only when the manifest describes this mask and these bytes."""
    if not isinstance(manifest, dict):
        return False
    version = manifest.get("version")
    if type(version) is not int or version != INPAINT_MANIFEST_VERSION:
        return False
    expected_mask_digest = manifest.get("mask_sha256")
    expected_sidecar_digest = manifest.get("sidecar_sha256")
    if not _is_sha256_hex(expected_mask_digest):
        return False
    if not _is_sha256_hex(expected_sidecar_digest):
        return False
    if mask is None or not sidecar_path or not os.path.isfile(sidecar_path):
        return False

    try:
        actual_mask_digest = mask_sha256(mask)
        actual_sidecar_digest = file_sha256(sidecar_path)
    except (OSError, TypeError, ValueError):
        return False

    return hmac.compare_digest(
        actual_mask_digest, expected_mask_digest
    ) and hmac.compare_digest(actual_sidecar_digest, expected_sidecar_digest)


def mask_sha256_from_json_entry(entry: Any) -> Optional[str]:
    """Read a project entry's ``mask_raw`` exactly like FileService does."""
    if not isinstance(entry, dict):
        return None
    mask_data = entry.get("mask_raw")
    if mask_data is None:
        return None
    try:
        if isinstance(mask_data, str):
            raw = base64.b64decode(mask_data)
            decoded = cv2.imdecode(
                np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_GRAYSCALE
            )
            if decoded is None:
                return None
            mask = decoded
        elif isinstance(mask_data, list):
            mask = np.asarray(mask_data)
        else:
            return None
        return mask_sha256(mask)
    except (TypeError, ValueError, cv2.error):
        return None
