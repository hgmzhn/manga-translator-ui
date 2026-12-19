"""Shared output planning and artifact checks for the CLI, desktop catalog and task audit."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping

from .image_formats import SUPPORTED_IMAGE_EXTENSIONS

SUPPORTED_ARCHIVE_EXTENSIONS = frozenset({".pdf", ".epub", ".cbz", ".cbr", ".zip"})


def path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def normalize_output_format(value: str | None) -> str | None:
    text = str(value or "").strip().lstrip(".").lower()
    return None if text in {"", "none", "不指定", "not specified"} else text


def is_archive(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SUPPORTED_ARCHIVE_EXTENSIONS and not os.path.isdir(path)


def _archive_dir(parent: str, output: str) -> str | None:
    if os.path.basename(parent) != "original_images" or not os.path.isfile(
        os.path.join(parent, ".extract_meta.json")
    ):
        return None
    root = os.path.dirname(parent)
    try:
        if os.path.commonpath((path_key(output), path_key(root))) == path_key(output):
            return root
    except ValueError:  # Different Windows drives.
        pass
    return None


def _unique_subdirs(roots: Iterable[str], occupied: Iterable[str] = ()) -> dict[str, str]:
    """Reserve names across selected roots and loose files, independent of selection order."""
    names = {}
    for root in roots:
        if root:
            root = os.path.abspath(root)
            name = os.path.basename(root) or "root"
            names[root] = os.path.splitext(name)[0] if is_archive(root) else name
    counts = Counter(filename_bucket(name) for name in names.values())
    unavailable = {filename_bucket(name) for name in occupied}
    reserved = unavailable | {name for name, count in counts.items() if count == 1}
    result = {}
    for root, name in sorted(names.items()):
        key = filename_bucket(name)
        if counts[key] > 1 or key in unavailable:
            parent = os.path.basename(os.path.dirname(root)) or "root"
            prefix = name = f"{parent}_{name}"
            suffix = 2
            while filename_bucket(name) in reserved:
                name = f"{prefix}_{suffix}"
                suffix += 1
            reserved.add(filename_bucket(name))
        result[path_key(root)] = name
    return result


class OutputLayout:
    """Build once per selection. Folder and retry subsets must retain the same layout."""

    def __init__(self, roots: Iterable[str] = (), standalone: Iterable[str] = ()):
        selected = set(roots)
        standalone = tuple(standalone)
        self.source_versions: dict[str, tuple[int, ...] | None] = {}
        self._before: dict[str, tuple[int, ...] | None] = {}
        self._name_conflicts: dict[str, str] = {}
        self._directory_aliases: dict[tuple[str, str], bool] = {}
        by_stem = defaultdict(set)
        for path in standalone:
            if is_archive(path):
                selected.add(path)
                continue
            parent, filename = os.path.split(os.path.abspath(path))
            by_stem[filename_bucket(os.path.splitext(filename)[0])].add(parent)
        self.subdirs = _unique_subdirs(selected)
        # Allocate once across all duplicate stems, avoiding an O(stems * folders) scan.
        self._loose = _unique_subdirs(
            {p for parents in by_stem.values() if len(parents) > 1 for p in parents},
            self.subdirs.values(),
        )
        self._duplicate_stems = {key for key, parents in by_stem.items() if len(parents) > 1}

        # Independent loose files without a duplicate stem share the output root.
        # Keep that namespace separate from files routed into folder subdirectories.
        self._flat_files = {
            path_key(path) for path in standalone
            if filename_bucket(os.path.splitext(os.path.basename(path))[0]) not in self._duplicate_stems
        }
        self.register_files(standalone)

    def capture_source(self, path: str) -> None:
        """Record the source used by the worker, independent of the last UI scan."""
        try:
            version = file_version(os.stat(path))
        except OSError:
            version = None
        self.source_versions[path_key(path)] = version

    def capture_output(self, path: str) -> None:
        """Record the pre-write state for a task or retry round, on the worker."""
        key = path_key(path)
        try:
            self._before[key] = file_version(os.stat(path))
        except FileNotFoundError:
            self._before[key] = None
        except OSError:
            self._before.pop(key, None)

    def changed_output(self, path: str, info: os.stat_result) -> bool | None:
        """Return None for an uncaptured path, distinct from a confirmed stale file."""
        key = path_key(path)
        if key not in self._before:
            return None
        before = self._before[key]
        if before is None:
            return True
        if not info.st_ino and before[1]:
            # Windows DirEntry.stat() omits the volume and file IDs. Compare
            # like with like when size and time alone cannot prove a write.
            if before[3:] != (info.st_mtime_ns, info.st_size):
                return True
            try:
                info = os.stat(path)
            except OSError:
                return False
        return before != file_version(info)

    def register_files(self, files: Iterable[str]) -> None:
        """Index complete sibling sets before looking up alternate image extensions."""
        by_stem = defaultdict(set)
        for source in files:
            full_path = os.path.abspath(source)
            stem, ext = os.path.splitext(full_path)
            if ext.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                by_stem[filename_bucket(stem)].add(full_path)
        reserved = set(by_stem)
        flat_reserved = {
            filename_bucket(os.path.splitext(os.path.basename(path))[0])
            for paths in by_stem.values() for path in paths if path_key(path) in self._flat_files
        }
        for paths in sorted(sorted(group) for group in by_stem.values() if len(group) > 1):
            for path in paths:
                flat = path_key(path) in self._flat_files
                candidate = path
                number = 2
                while filename_bucket(candidate) in reserved or (
                    flat and filename_bucket(os.path.basename(candidate)) in flat_reserved
                ):
                    candidate = f"{path}_{number}"
                    number += 1
                reserved.add(filename_bucket(candidate))
                name = os.path.basename(candidate)
                if flat:
                    flat_reserved.add(filename_bucket(name))
                self._name_conflicts[path_key(path)] = name

    def allow_other_format(self, source: str, fmt: str | None) -> bool:
        return normalize_output_format(fmt) is None and path_key(source) not in self._name_conflicts

    def _same_directory(self, directory: str, parent: str) -> bool:
        pair = (path_key(directory), path_key(parent))
        if pair[0] == pair[1]:
            return True
        if pair not in self._directory_aliases:
            try:
                self._directory_aliases[pair] = os.path.samefile(directory, parent)
            except OSError:
                self._directory_aliases[pair] = False
        return self._directory_aliases[pair]

    @classmethod
    def from_sources(cls, sources: Mapping[str, str | None]) -> OutputLayout:
        layout = cls(
            (root for root in sources.values() if root),
            (src for src, root in sources.items() if not root),
        )
        layout.register_files(sources)
        return layout

    def _folder_dir(self, parent: str, output: str, root: str | None) -> str | None:
        if root and is_archive(root):
            name = self.subdirs.get(path_key(root), os.path.splitext(os.path.basename(root))[0])
            return os.path.join(output, name)
        # Walk up by components, so Vol1 cannot match Vol10 or a different drive.
        current = parent
        while True:
            subdir = self.subdirs.get(path_key(current))
            if subdir is not None:
                relative = os.path.relpath(parent, current)
                return os.path.normpath(os.path.join(output, subdir, relative))
            ancestor = os.path.dirname(current)
            if current == ancestor:
                return None
            current = ancestor

    def image_path(
        self, source: str, output: str | None, fmt: str | None, to_source: bool,
        *, root: str | None = None,
    ) -> str | None:
        parent, filename = os.path.split(os.path.abspath(source))
        stem = os.path.splitext(filename)[0]
        extension = normalize_output_format(fmt)
        if extension:
            # Preserve the source extension when a forced format would collapse
            # two distinct inputs such as page.jpg and page.png into page.png.
            output_stem = self._name_conflicts.get(path_key(source), stem)
            filename = f"{output_stem}.{extension}"
        if to_source:
            directory = os.path.join(parent, "manga_translator_work", "result")
        elif output:
            directory = _archive_dir(parent, output) or self._folder_dir(parent, output, root)
            if not directory:
                subdir = self._loose.get(path_key(parent), "") if filename_bucket(stem) in self._duplicate_stems else ""
                directory = os.path.join(output, subdir)
            if self._same_directory(directory, parent):
                # The selected output root would overwrite the source itself.
                directory = os.path.join(parent, "manga_translator_work", "result")
        else:
            return None
        return os.path.normpath(os.path.join(directory, filename))


def _empty_text_marker(path: str) -> str:
    return os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.mt-empty")


def _empty_text_signature(info: os.stat_result) -> bytes:
    # A rename changes ctime on POSIX. The file ID and mtime survive publication.
    return f"mt-empty-v2 {info.st_dev} {info.st_ino} {info.st_mtime_ns}".encode("ascii")


def write_text_export(path: str, content: str) -> None:
    """Never truncate a previous export when its empty-page marker cannot be saved."""
    # Atomic replacement must publish at the target, not replace a user's link.
    path = os.path.realpath(path)
    if content:
        atomic_write_bytes(path, content.encode("utf-8"))
        return
    marker = _empty_text_marker(path)
    previous = None
    if os.path.lexists(marker):
        if os.path.islink(marker) or not os.path.isfile(marker):
            raise FileExistsError(marker)
        with open(marker, "rb") as stream:
            previous = stream.read(128)
        if not previous.startswith((b"mt-empty-v1 ", b"mt-empty-v2 ")) or len(previous) == 128:
            raise FileExistsError(marker)

    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as stream:
        staged = stream.name
    try:
        if os.name != "nt" and os.path.isfile(path):
            os.chmod(staged, stat.S_IMODE(os.stat(path).st_mode) & 0o777)
        signature = _empty_text_signature(os.stat(staged))
        if previous is None:
            # An occupied name must never be deleted when exclusive creation fails.
            marker_file = open(marker, "xb")
            try:
                with marker_file as stream:
                    stream.write(signature)
            except OSError:
                os.unlink(marker)
                raise
        else:
            atomic_write_bytes(marker, signature)
        try:
            os.replace(staged, path)
            staged = None
        except OSError:
            if previous is not None:
                atomic_write_bytes(marker, previous)
            else:
                os.unlink(marker)
            raise
    finally:
        if staged:
            os.unlink(staged)


def file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _current_output(path: str, info: os.stat_result, minimum: int, layout: OutputLayout | None) -> bool:
    if minimum <= 0:
        return True
    changed = layout.changed_output(path, info) if layout else None
    if changed is False:
        return False  # A future timestamp does not make an unchanged file a new result.
    # FAT can round down by up to two seconds. Only allow this for proven writes.
    tolerance = 2_000_000_000 if changed else 0
    return info.st_mtime_ns >= minimum - tolerance


def valid_output(
    path: str, min_mtime_ns: int = 0, *,
    allow_empty_text: bool = False, layout: OutputLayout | None = None,
) -> bool:
    if not path:
        return False
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or not _current_output(path, info, min_mtime_ns, layout):
            return False
        if info.st_size > 0:
            return True
        if allow_empty_text:
            marker = _empty_text_marker(os.path.realpath(path))
            if os.path.isfile(marker) and not os.path.islink(marker):
                with open(marker, "rb") as stream:
                    legacy = f"mt-empty-v1 {info.st_ino} {info.st_mtime_ns} {info.st_ctime_ns}".encode("ascii")
                    return stream.read(128) in (_empty_text_signature(info), legacy)
    except (OSError, ValueError):
        pass
    return False


def valid_project_json(
    path: str, min_mtime_ns: int = 0, *, layout: OutputLayout | None = None, source: str | None = None,
) -> bool:
    """A truncated JSON file is not a completed project, even if it has a size."""
    if not valid_output(path, min_mtime_ns, layout=layout):
        return False
    try:
        with open(path, encoding="utf-8-sig") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or not data:
            return False
        if source:
            page = next((
                value for key, value in data.items()
                if path_key(key) == path_key(source) or os.path.normcase(key) == os.path.normcase(os.path.basename(source))
            ), None)
        else:
            page = next(iter(data.values()))
        return isinstance(page, list) or (isinstance(page, dict) and isinstance(page.get("regions"), list))
    except (OSError, ValueError):
        return False


def atomic_write_bytes(path: str, content: bytes) -> None:
    """Publish complete metadata only after the same-directory temporary file closes."""
    target = os.path.realpath(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(target), suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt" and os.path.isfile(target):
            os.chmod(temporary, stat.S_IMODE(os.stat(target).st_mode))
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


class ProjectCommit:
    """Retain the previous bytes until the paired image is successfully installed."""

    def __init__(self):
        self._installed = None
        self._previous = None

    def write(self, path: str, data: bytes) -> None:
        path = os.path.realpath(path)
        try:
            with open(path, "rb") as previous:
                self._previous = previous.read()
        except FileNotFoundError:
            self._previous = None
        atomic_write_bytes(path, data)
        self._installed = (path, file_version(os.stat(path)))

    def rollback(self) -> None:
        if not self._installed:
            return
        path, version = self._installed
        try:
            if file_version(os.stat(path)) != version:
                return  # Another writer has superseded this version.
            if self._previous is None:
                os.unlink(path)
            else:
                atomic_write_bytes(path, self._previous)
        except FileNotFoundError:
            pass


def install_image(staged: str, output: str, overwrite: bool) -> None:
    """Publish a finished image, preserving any competing incremental output."""
    if overwrite or (os.path.isfile(output) and not os.stat(output).st_size):
        if os.name != "nt" and os.path.isfile(output) and not os.path.islink(output):
            os.chmod(staged, stat.S_IMODE(os.stat(output).st_mode) & 0o777)
        os.replace(staged, output)
    elif os.name == "nt":
        os.rename(staged, output)  # On Windows rename refuses an occupied destination.
    else:
        try:
            os.link(staged, output)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            # FAT and some network shares have no hard links. Claim an unused
            # name exclusively before publishing on the same filesystem.
            with open(output, "xb"):
                pass
            os.replace(staged, output)


def filename_bucket(name: str) -> str:
    # Only a lookup bucket. The filesystem decides whether a spelling is an alias.
    return unicodedata.normalize("NFC", name).casefold()


class OutputFileIndex:
    """Index nonempty files once per directory, including valid symlink targets."""

    def __init__(self):
        self._entries: dict[str, dict[str, list[tuple[str, os.stat_result]]]] = {}
        self._sources: dict[str, dict[str, str]] = {}

    def clear(self) -> None:
        self._entries.clear()
        self._sources.clear()

    def mapped_source(self, path: str) -> str | None:
        """Return the normalized source key recorded by the saver, if available."""
        directory = os.path.dirname(path)
        if directory not in self._sources:
            mapping = {}
            try:
                with open(os.path.join(directory, "translation_map.json"), encoding="utf-8") as stream:
                    raw = json.load(stream)
                if isinstance(raw, dict):
                    mapping = {
                        path_key(output): path_key(source)
                        for output, source in raw.items() if output and isinstance(source, str) and source
                    }
            except (OSError, ValueError):
                pass
            self._sources[directory] = mapping
        return self._sources[directory].get(path_key(path))

    def _scan(self, directory: str) -> dict[str, list[tuple[str, os.stat_result]]]:
        if directory in self._entries:
            return self._entries[directory]
        files = defaultdict(list)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        info = entry.stat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                        continue
                    stem = os.path.splitext(entry.name)[0]
                    files[filename_bucket(stem)].append((entry.path, info))
        except OSError:
            pass
        self._entries[directory] = files
        return files

    def find(
        self, expected: str, *, alternate_for: str | None = None, min_mtime_ns: int = 0,
        layout: OutputLayout | None = None,
    ) -> str | None:
        directory, name = os.path.split(os.path.abspath(expected))
        stem, extension = os.path.splitext(name)
        fallback = []
        for path, info in self._scan(directory).get(filename_bucket(stem), ()):
            if not _current_output(path, info, min_mtime_ns, layout):
                continue
            if os.path.basename(path) == name:
                return path
            candidate_stem, ext = os.path.splitext(os.path.basename(path))
            try:
                if ext.lower() == extension.lower() and os.path.samefile(path, expected):
                    return path
                if not alternate_for or ext.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                    continue
                if candidate_stem != stem and not os.path.samefile(path, os.path.join(directory, stem + ext)):
                    continue
            except OSError:
                continue
            fallback.append(path)
        if len(fallback) == 1 and self.mapped_source(fallback[0]) == path_key(alternate_for):
            return fallback[0]
        return None
