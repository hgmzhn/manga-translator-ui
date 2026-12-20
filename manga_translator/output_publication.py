"""Short, serialized publication of staged images, project sidecars and source maps."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import tempfile
from contextlib import contextmanager

from .output_paths import (
    OutputOwners,
    _require_writable_target,
    atomic_write_bytes,
    check_image,
    file_identity,
    file_version,
    path_key,
    pending_project_path,
    project_page_key,
    same_path,
)

logger = logging.getLogger("manga_translator")


def require_complete_project(path: str) -> None:
    pending = pending_project_path(path)
    if os.path.lexists(pending):
        raise OSError(f"Interrupted project save. Check the recovery copy before editing: {pending}")


def publication_target(output: str, source: str | None) -> str:
    """Stage and replace on the target volume without destroying an existing symlink."""
    target = os.path.realpath(output)
    directory = os.path.realpath(os.path.dirname(os.path.abspath(output)))
    if not same_path(os.path.dirname(target), directory):
        raise OSError(f"Output link leaves the selected directory: {output}")
    if source and same_path(target, os.path.realpath(source)):
        raise ValueError("Refusing to replace the source image")
    if os.path.exists(target) and not os.path.isfile(target):
        raise OSError(f"Output is not a regular file: {output}")
    return target


def sidecar_target(path: str, source: str | None) -> str:
    """Implicit project and inpaint paths have no output map to prove a link's owner."""
    target = publication_target(path, source)
    if os.path.islink(path):
        raise OSError(f"Refusing to replace a project or inpaint file through a link: {path}")
    return target


def _unchanged(path: str, identity: tuple[int, ...]) -> bool:
    try:
        return file_identity(os.stat(path, follow_symlinks=False)) == identity
    except FileNotFoundError:
        return False


_CHECKPOINT_PREFIX = b"mt-pending-v2 "
_PAGE_ONLY_PREFIX = b"mt-pending-v1 "


def _checkpoint_header(source: str, target: str) -> bytes:
    # Keep the old project bytes intact below a single, path-safe metadata line.
    pair = [path_key(source), path_key(target)]
    return _CHECKPOINT_PREFIX + json.dumps(pair).encode("ascii") + b"\n"


def _sync_parent_directory(path: str, *, allow_search_only: bool = False) -> None:
    """A file fsync alone does not persist a newly created name on POSIX."""
    if os.name == "posix":
        try:
            fd = os.open(os.path.dirname(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except PermissionError as exc:
            # Creating a checkpoint only needs write + search. A recovery copy,
            # however, must be durable before replacing the last original.
            if allow_search_only and exc.errno == errno.EACCES:
                return
            raise
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _recovery_copy(pending: str, data: bytes, prefix: str) -> None:
    with tempfile.NamedTemporaryFile(
        dir=os.path.dirname(pending), prefix=prefix, suffix=".bak", delete=False,
    ) as backup:
        backup.write(data)
        backup.flush()
        os.fsync(backup.fileno())
    _sync_parent_directory(backup.name)
    logger.warning("Preserved a project recovery copy at %s", backup.name)


class ProjectRecoveryError(OSError):
    """The image was published, but the project still needs recovery."""


class ProjectCommit:
    """Hold an on-disk recovery copy until the paired image has been published."""

    def __init__(self, target: str):
        self.target = target
        self.pending = None
        self.installed = None
        self.previous = None
        self.interrupted = False
        self.checkpoint = None

    def __enter__(self):
        return self

    @staticmethod
    def _other_pages(content: bytes | None, source: str, sidecar: bool) -> dict:
        if not content:
            return {}
        pages = json.loads(content)
        if not isinstance(pages, dict):
            raise ValueError("Cannot verify the interrupted project")
        key = project_page_key(pages, source, sidecar=sidecar, allow_unlabelled=True)
        if key is not None:
            del pages[key]
        return pages

    def _check_recovery(self, pending: str, data: bytes, source: str, sidecar: bool) -> None:
        """Publishing one page must not confirm another page's unfinished save."""
        with open(pending, "rb") as stream:
            checkpoint = stream.read()
        attributed = checkpoint.startswith(b"mt-pending-")
        if attributed:
            if checkpoint.startswith(_PAGE_ONLY_PREFIX):
                # Older markers recorded only the page, without an output path.
                header = _PAGE_ONLY_PREFIX + json.dumps(path_key(source)).encode("ascii") + b"\n"
            else:
                header = _checkpoint_header(source, self.target)
            if not checkpoint.startswith(header):
                raise OSError(f"Another page or output still needs recovery: {pending}")
            checkpoint = checkpoint[len(header):]
        self.checkpoint = checkpoint
        versions = [data]
        if self.previous != checkpoint:
            versions.append(self.previous)
        try:
            others = self._other_pages(checkpoint, source, sidecar)
        except ValueError as exc:
            # Automatic sidecars can be regenerated from a damaged file. Keep
            # the original bytes and require every replacement to name just
            # this page. A custom project may have held unrelated pages.
            if not sidecar:
                raise OSError(f"Unreadable shared project checkpoint: {pending}") from exc
            for version in versions:
                pages = json.loads(version or b"{}")
                if (
                    not isinstance(pages, dict) or len(pages) != 1
                    or project_page_key(pages, source, sidecar=True) is None
                ):
                    raise OSError(f"Cannot confirm the interrupted page: {pending}") from exc
        else:
            if not attributed and (others or not sidecar):
                # Legacy checkpoints had no page identity. Byte formatting alone
                # cannot identify a page if the project contents did not change.
                if json.loads(checkpoint or b"{}") == json.loads(self.previous or b"{}"):
                    raise OSError(f"Cannot confirm the interrupted page: {pending}")
            for version in versions:
                if self._other_pages(version, source, sidecar) != others:
                    raise OSError(f"Another page still needs recovery: {pending}")

        # An older editor can ignore the checkpoint and modify the interrupted
        # project. Keep those bytes too, before attempting to regenerate the page.
        if self.previous and self.previous not in (checkpoint, data):
            _recovery_copy(pending, self.previous, ".mt-unconfirmed-")

    def write(self, path: str, data: bytes, *, source: str, sidecar: bool = False) -> None:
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
        _require_writable_target(path)
        if self.interrupted:
            self._check_recovery(pending, data, source, sidecar)
        else:
            checkpoint = _checkpoint_header(source, self.target) + (self.previous or b"")
            self.pending = pending, atomic_write_bytes(pending, checkpoint)
            _sync_parent_directory(pending, allow_search_only=True)
        self.installed = path, atomic_write_bytes(path, data)

    def __exit__(self, exc_type, exc, tb):
        if isinstance(exc, ProjectRecoveryError):
            # The new pixels already exist. Keep the recovery copy and hide the
            # unconfirmed project instead of rolling it back to unrelated data.
            return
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
                if os.path.lexists(path):
                    raise OSError("Recovery marker changed during save")
                return
            if self.interrupted:
                # Only retire the marker after the original bytes are recoverable.
                _recovery_copy(path, self.checkpoint, ".mt-recovered-")
                if not _unchanged(path, identity):
                    raise OSError("Recovery marker changed during backup")
            os.unlink(path)
        except OSError as error:
            if exc_type is None:
                raise ProjectRecoveryError(
                    f"Image saved, but the project is unavailable. Check {path}: {error}"
                ) from error
            logger.warning("Could not retire project recovery file %s: %s", path, error)


@contextmanager
def mapped_output(output: str, source: str | None):
    """Invalidate a prior owner before replacing pixels, then record the new one."""
    map_path = os.path.join(os.path.dirname(output), "translation_map.json")
    if os.path.islink(map_path):
        raise OSError(f"Refusing to publish through a linked source map: {map_path}")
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

    owners = OutputOwners(os.path.dirname(output), mapping)
    keys = owners.keys_for(output)
    # A directory link can change the path even when the image is a regular file.
    # Consumers may open the image through either spelling.
    names = (os.path.normpath(output), os.path.realpath(output))
    if os.path.isfile(output) and keys:
        # A separate job may have claimed the path since planning, including
        # through a case alias or a symlink. Check before writing the project.
        if not source or any(
            not isinstance(mapping[key], str) or not same_path(mapping[key], source) for key in keys
        ):
            raise FileExistsError(f"Output is owned by another page: {output}")
        if all(name in keys for name in names):
            yield
            return
        # The existing image already belongs to this page. Keep its confirmed
        # keys while adding the missing spelling after successful publication.
        keys = set()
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
        for name in names:
            mapping[name] = os.path.normpath(source)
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
        # POSIX rename only requires directory access. Respect the existing
        # file's write protection just as a direct save would.
        if not os.access(output, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), output)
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
