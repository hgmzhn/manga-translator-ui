"""Short, serialized publication of staged images, project sidecars and source maps."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import tempfile
import threading
from contextlib import contextmanager

from .output_paths import (
    atomic_write_bytes,
    check_image,
    file_identity,
    file_version,
    path_key,
    pending_project_path,
)

logger = logging.getLogger("manga_translator")
_writer = threading.Lock()


@contextmanager
def publication_lock():
    """Share one commit lock across local CLI/editor workers. Never unlink a live lock."""
    user = os.getuid() if hasattr(os, "getuid") else "user"
    name = os.path.join(tempfile.gettempdir(), f"manga-translator-{user}.lock")
    with _writer:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(name, flags, 0o600), "r+b") as handle:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            # Closing the descriptor also releases the lock after an exception.
            yield


def write_project(path: str, data: bytes) -> None:
    """Standalone JSON writers participate in the same lock as paired saves."""
    with publication_lock():
        require_complete_project(path)
        atomic_write_bytes(path, data)


def require_complete_project(path: str) -> None:
    pending = pending_project_path(path)
    if os.path.lexists(pending):
        raise OSError(f"Interrupted project save. Check the recovery copy before editing: {pending}")


def image_target(output: str, source: str | None) -> str:
    """Stage and replace on the target volume without destroying an existing symlink."""
    target = os.path.realpath(output)
    if source and path_key(target) == path_key(os.path.realpath(source)):
        raise ValueError("Refusing to replace the source image")
    if os.path.exists(target) and not os.path.isfile(target):
        raise OSError(f"Output is not a regular file: {output}")
    return target


def _unchanged(path: str, identity: tuple[int, ...]) -> bool:
    try:
        return file_identity(os.stat(path, follow_symlinks=False)) == identity
    except FileNotFoundError:
        return False


class ProjectCommit:
    """Hold an on-disk recovery copy until the paired image has been published."""

    def __init__(self):
        self.pending = None
        self.installed = None
        self.previous = None
        self.interrupted = False

    def __enter__(self):
        return self

    def write(self, path: str, data: bytes) -> None:
        path = os.path.realpath(path)
        pending = pending_project_path(path)
        self.interrupted = os.path.lexists(pending)
        if self.interrupted:
            info = os.lstat(pending)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"Unexpected recovery file: {pending}")
            self.pending = pending, file_identity(info)
        try:
            with open(path, "rb") as old:
                self.previous = old.read()
        except FileNotFoundError:
            pass
        # A zero-length marker means that there was no previous project.
        if not self.interrupted:
            self.pending = pending, atomic_write_bytes(pending, self.previous or b"")
        self.installed = path, atomic_write_bytes(path, data)

    def __exit__(self, exc_type, exc, tb):
        if exc_type and self.installed:
            path, identity = self.installed
            if _unchanged(path, identity):
                if self.previous is None:
                    os.unlink(path)
                else:
                    atomic_write_bytes(path, self.previous)
        if not self.pending or (self.interrupted and exc_type):
            return
        path, identity = self.pending
        try:
            if not _unchanged(path, identity):
                return
            if self.interrupted:
                # Retain the original checkpoint across every failed retry. Only
                # retire it after a matching image and project have been saved.
                with tempfile.NamedTemporaryFile(
                    dir=os.path.dirname(path), prefix=".mt-recovered-", suffix=".bak", delete=False,
                ) as backup:
                    recovered = backup.name
                os.replace(path, recovered)
                logger.warning("Preserved an interrupted project backup at %s", recovered)
            else:
                os.unlink(path)
        except OSError as error:
            logger.warning("Could not retire project recovery file %s: %s", path, error)


@contextmanager
def mapped_output(output: str, source: str | None):
    """Invalidate a prior owner before replacing pixels, then record the new one."""
    map_path = os.path.join(os.path.dirname(output), "translation_map.json")
    damaged = None
    try:
        with open(map_path, "rb") as stream:
            try:
                mapping = json.load(stream)
                if not isinstance(mapping, dict):
                    raise ValueError("Expected an output mapping")
            except ValueError:
                stream.seek(0)
                damaged = stream.read()
                mapping = {}
    except FileNotFoundError:
        mapping = {}

    def save():
        return atomic_write_bytes(map_path, json.dumps(mapping, ensure_ascii=False, indent=4).encode("utf-8"))

    output_key = path_key(output)
    keys = [key for key in mapping if path_key(key) == output_key]
    if len(keys) == 1 and source and isinstance(mapping[keys[0]], str) and path_key(mapping[keys[0]]) == path_key(source):
        yield
        return
    if keys:
        old_image = file_version(os.stat(output)) if os.path.isfile(output) else None
        prior = {key: mapping.pop(key) for key in keys}
        cleared = save()
    try:
        yield
    except BaseException:
        if keys and old_image is not None:
            try:
                if _unchanged(os.path.realpath(map_path), cleared) and file_version(os.stat(output)) == old_image:
                    mapping.update(prior)
                    save()
            except OSError as exc:
                logger.warning("Could not restore image source in %s: %s", map_path, exc)
        raise
    if source:
        mapping[os.path.normpath(output)] = os.path.normpath(source)
        try:
            if damaged is not None:
                with tempfile.NamedTemporaryFile(
                    dir=os.path.dirname(os.path.abspath(map_path)),
                    prefix=".translation_map-", suffix=".bak", delete=False,
                ) as backup:
                    backup.write(damaged)
                    backup.flush()
                    os.fsync(backup.fileno())
                logger.warning("Preserved invalid source map at %s", backup.name)
            save()
        except (OSError, ValueError) as exc:
            # The image is already committed. Missing provenance disables
            # cross-format reuse, whereas a stale owner could skip a different page.
            logger.warning("Could not record image source in %s: %s", map_path, exc)


def preserve_output_mode(staged: str, output: str) -> None:
    """Carry existing POSIX access bits across an atomic replacement."""
    if os.name != "nt":
        try:
            mode = os.stat(output).st_mode
        except FileNotFoundError:
            return
        os.chmod(staged, stat.S_IMODE(mode) & 0o777)


def install_image(staged: str, output: str, overwrite: bool) -> None:
    """Called under publication_lock after encoding on the destination volume."""
    if os.path.isfile(output):
        before = file_version(os.stat(output))
        if not overwrite:
            # Reopen under the writer lock. Never infer damage from an earlier
            # access error, a stale negative lookup or an unavailable codec.
            if (before[-1] and check_image(output)) or file_version(os.stat(output)) != before:
                raise FileExistsError(output)
        preserve_output_mode(staged, output)
        os.replace(staged, output)
    elif overwrite:
        os.replace(staged, output)
    elif os.name == "nt":
        os.rename(staged, output)  # Windows rename refuses an occupied destination.
    else:
        try:
            os.link(staged, output)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            # FAT and some network shares lack hard links. Only release the
            # exclusive reservation if it is still the file created here.
            with open(output, "xb") as placeholder:
                identity = file_identity(os.fstat(placeholder.fileno()))
            if not _unchanged(output, identity):
                raise FileExistsError(output)
            try:
                os.replace(staged, output)
            except OSError:
                if _unchanged(output, identity):
                    os.unlink(output)
                raise
