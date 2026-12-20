"""Shared output planning and artifact checks for the CLI, desktop catalog and task audit."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from functools import lru_cache

from .image_formats import SUPPORTED_IMAGE_EXTENSIONS
from .output_lock import publication_lock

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
        self.verified_images: dict[str, tuple[int, ...]] = {}
        self._before: dict[str, tuple[int, ...] | None] = {}
        self._name_conflicts: dict[str, str] = {}
        self._reserved_stems: set[str] = set()
        self._owners = OutputFileIndex()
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

    def capture_replanned_output(self, path: str) -> None:
        """A name claimed by another task can move our write beyond the initial plan."""
        if self._before and path_key(path) not in self._before:
            self.capture_output(path)

    def changed_output(self, path: str, info: os.stat_result) -> bool | None:
        """Once a round has a baseline, an uncaptured alternate cannot prove a new write."""
        key = path_key(path)
        if key not in self._before:
            return False if self._before else None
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
        self._reserved_stems.update(os.path.basename(stem) for stem in reserved)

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
        target = os.path.normpath(os.path.join(directory, filename))
        if not os.path.isfile(target) or self._owners.belongs_to(target, source):
            return target

        # A separate batch may have assigned the exact filename to another
        # page. Reserve a full-filename variant without taking a sibling's name.
        base = os.path.basename(source)
        ext = os.path.splitext(filename)[1]
        number = 1
        while True:
            candidate_stem = base if number == 1 else f"{base}_{number}"
            number += 1
            if filename_bucket(candidate_stem) in self._reserved_stems:
                continue
            candidate = os.path.normpath(os.path.join(directory, candidate_stem + ext))
            if not os.path.lexists(candidate) or self._owners.belongs_to(candidate, source, require_map=True):
                return candidate


def _empty_text_marker(path: str) -> str:
    return os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.mt-empty")


def _empty_text_signature(info: os.stat_result) -> bytes:
    # A rename changes ctime on POSIX. The file ID and mtime survive publication.
    return f"mt-empty-v2 {info.st_dev} {info.st_ino} {info.st_mtime_ns}".encode("ascii")


def write_text_export(path: str, content: str) -> None:
    """Never truncate a previous export when its empty-page marker cannot be saved."""
    # Atomic replacement must publish at the target, not replace a user's link.
    target = os.path.realpath(path)
    with publication_lock(target):
        if os.path.realpath(path) != target:
            raise OSError("Text target changed before save")
        if content:
            atomic_write_bytes(target, content.encode("utf-8"))
        else:
            _write_empty_text(target)


def _write_empty_text(path: str) -> None:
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


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    # A rename changes POSIX ctime. On Windows stat and fstat can disagree
    # about ctime even on the same open file. Do not use it across handles.
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _current_output(path: str, info: os.stat_result, minimum: int, layout: OutputLayout | None) -> bool:
    if minimum <= 0:
        return True
    changed = layout.changed_output(path, info) if layout else None
    if changed is False:
        return False  # A future timestamp does not make an unchanged file a new result.
    # FAT can round down by up to two seconds. Only allow this for proven writes.
    tolerance = 2_000_000_000 if changed else 0
    return info.st_mtime_ns >= minimum - tolerance


def check_image(path: str) -> bool:
    """Decode the pixels. An access error is not evidence of a corrupt file."""
    from PIL import Image, UnidentifiedImageError

    with open(path, "rb") as stream:
        try:
            with Image.open(stream) as image:
                image.load()
        except UnidentifiedImageError:
            # A missing decoder (notably HEIF/AVIF) must not authorize replacement.
            ext = os.path.splitext(path)[1].lower()
            if ext in SUPPORTED_IMAGE_EXTENSIONS and ext not in Image.registered_extensions():
                raise
            return False
        except (SyntaxError, EOFError):
            return False
        except OSError as exc:
            reason = str(exc).lower()
            if exc.errno is None and ("truncated" in reason or "broken data stream" in reason):
                return False
            raise
        except Image.DecompressionBombError as exc:
            raise ValueError(str(exc)) from exc
    return True


@lru_cache(maxsize=1024)
def _readable_image(path: str, version: tuple[int, ...]) -> bool:
    # Only cache a definitive result for this exact version, never pixels or I/O errors.
    return check_image(path)


def valid_output(
    path: str, min_mtime_ns: int = 0, *,
    text_output: bool = False, layout: OutputLayout | None = None,
    verified_only: bool = False,
) -> bool:
    if not path:
        return False
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or not _current_output(path, info, min_mtime_ns, layout):
            return False
        if info.st_size > 0:
            # Template exports may use any safe extension, even an image suffix.
            if not text_output and os.path.splitext(path)[1].lower() in SUPPORTED_IMAGE_EXTENSIONS:
                version = file_version(info)
                if layout and layout.verified_images.get(path_key(path)) == version:
                    return True
                if verified_only or not _readable_image(path, version):
                    return False
                if layout:
                    layout.verified_images[path_key(path)] = version
                return True
            return True
        if text_output:
            marker = _empty_text_marker(os.path.realpath(path))
            if os.path.isfile(marker) and not os.path.islink(marker):
                with open(marker, "rb") as stream:
                    legacy = f"mt-empty-v1 {info.st_ino} {info.st_mtime_ns} {info.st_ctime_ns}".encode("ascii")
                    return stream.read(128) in (_empty_text_signature(info), legacy)
    except (OSError, ValueError):
        pass
    return False


def project_page_key(
    keys: Iterable[str], source: str, *, sidecar: bool = False, allow_unlabelled: bool = False,
) -> str | None:
    """Prefer an exact key. Only a page-specific sidecar may follow a moved bundle."""
    keys = tuple(keys)
    source_key = path_key(source)
    for key in keys:
        if key and path_key(key) == source_key:
            return key
    name = os.path.basename(source)
    for key in keys:
        recorded = key.replace("\\", "/").rsplit("/", 1)[-1]
        if key != recorded and not (sidecar and len(keys) == 1):
            continue
        if name == recorded:
            return key
        if filename_bucket(name) == filename_bucket(recorded):
            try:
                if os.path.samefile(source, os.path.join(os.path.dirname(source), recorded)):
                    return key
            except (OSError, ValueError):
                pass
    if sidecar and allow_unlabelled and len(keys) == 1 and not os.path.splitext(keys[0])[1]:
        # Only after path resolution has ruled out ambiguous shared sidecars.
        return keys[0]
    return None


def pending_project_path(project: str) -> str:
    return os.path.realpath(project) + ".mt-pending"


def read_project_regions(path: str, source: str, *, sidecar: bool) -> list | None:
    """Select the same page for skip validation and context, including legacy region lists."""
    # An interrupted paired save can leave a readable but unrelated new JSON.
    if os.path.lexists(pending_project_path(path)):
        return None
    try:
        with open(path, encoding="utf-8-sig") as stream:
            data = json.load(stream)
        if isinstance(data, dict) and data:
            key = project_page_key(data, source, sidecar=sidecar, allow_unlabelled=True)
            page = data.get(key)
            regions = page.get("regions") if isinstance(page, dict) else page
            if isinstance(regions, list):
                return regions
    except (OSError, ValueError):
        pass
    return None


def atomic_write_bytes(path: str, content: bytes) -> tuple[int, ...]:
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
        identity = file_identity(os.stat(temporary))
        os.replace(temporary, target)
        temporary = None
        return identity
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def filename_bucket(name: str) -> str:
    # Only a lookup bucket. The filesystem decides whether a spelling is an alias.
    return unicodedata.normalize("NFC", name).casefold()


def same_path(first: str, second: str) -> bool:
    if path_key(first) == path_key(second):
        return True
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return False


class OutputOwners:
    """Index recorded names, but confirm aliases against the filesystem before use."""

    def __init__(self, directory: str, mapping: dict):
        self.mapping = mapping
        self._names = defaultdict(set)
        for name in mapping:
            if name:
                self._names[filename_bucket(os.path.basename(name))].add(name)
        # An old map may record only a symlink, even when the new writer is
        # publishing through its physical filename. Index those links once.
        if not mapping:
            return
        try:
            with os.scandir(directory or ".") as entries:
                for entry in entries:
                    if entry.is_symlink():
                        aliases = self._names.get(filename_bucket(entry.name))
                        if aliases:
                            target = os.path.basename(os.path.realpath(entry.path))
                            self._names[filename_bucket(target)].update(aliases)
        except OSError:
            # Search-only directories still allow looking up a known filename.
            # Keep the exact map even if the optional alias scan was denied.
            for name in mapping:
                link = os.path.join(directory, os.path.basename(name))
                if os.path.islink(link):
                    target = os.path.basename(os.path.realpath(link))
                    self._names[filename_bucket(target)].add(name)

    def keys_for(self, path: str) -> set[str]:
        names = self._names.get(filename_bucket(os.path.basename(path)), set())
        if os.path.islink(path):
            target = os.path.basename(os.path.realpath(path))
            names = names.union(self._names.get(filename_bucket(target), ()))
        return {name for name in names if same_path(name, path)}

    def sources(self, path: str) -> set[str]:
        return {
            path_key(self.mapping[name]) for name in self.keys_for(path)
            if isinstance(self.mapping[name], str) and self.mapping[name]
        }


class OutputFileIndex:
    """Index nonempty files once per directory, including valid symlink targets."""

    def __init__(self):
        self._entries: dict[str, dict[str, list[str]]] = {}
        self._sources: dict[str, tuple[tuple[int, ...], OutputOwners]] = {}

    def clear(self) -> None:
        self._entries.clear()
        self._sources.clear()

    def _mapped_sources(self, path: str) -> set[str]:
        directory = os.path.dirname(path)
        map_path = os.path.join(directory, "translation_map.json")
        try:
            version = file_version(os.stat(map_path))
            cached = self._sources.get(directory)
            if not cached or cached[0] != version:
                with open(map_path, encoding="utf-8-sig") as stream:
                    raw = json.load(stream)
                if not isinstance(raw, dict):
                    return set()
                self._sources[directory] = version, OutputOwners(directory, raw)
            return self._sources[directory][1].sources(path)
        except (OSError, ValueError):
            return set()

    def mapped_source(self, path: str) -> str | None:
        owners = self._mapped_sources(path)
        return next(iter(owners)) if len(owners) == 1 else None

    def belongs_to(self, output: str, source: str, *, require_map: bool = False) -> bool:
        owners = self._mapped_sources(output)
        return all(same_path(owner, source) for owner in owners) if owners else not require_map

    def _scan(self, directory: str) -> dict[str, list[str]]:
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
                    files[filename_bucket(stem)].append(entry.path)
        except OSError:
            pass
        self._entries[directory] = files
        return files

    def find(
        self, expected: str, *, source: str | None = None, allow_alternate: bool = False, min_mtime_ns: int = 0,
        layout: OutputLayout | None = None,
    ) -> str | None:
        def valid_exact():
            # A different page may claim this name after planning, even with a fixed format.
            return valid_output(expected, min_mtime_ns, layout=layout) and (
                source is None or self.belongs_to(expected, source)
            )

        directory, name = os.path.split(os.path.abspath(expected))
        stem, extension = os.path.splitext(name)
        fallback = []
        for path in self._scan(directory).get(filename_bucket(stem), ()):
            if os.path.basename(path) == name:
                return path if valid_exact() else None
            candidate_stem, ext = os.path.splitext(os.path.basename(path))
            try:
                if ext.lower() == extension.lower() and os.path.samefile(path, expected):
                    # Apply the overwrite cutoff to the requested spelling, then
                    # share that verified version with the filename returned by scandir.
                    if not valid_exact():
                        return None
                    if layout and (version := layout.verified_images.get(path_key(expected))):
                        layout.verified_images[path_key(path)] = version
                    return path
                if not allow_alternate or not source or ext.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                    continue
                if candidate_stem != stem and not os.path.samefile(path, os.path.join(directory, stem + ext)):
                    continue
            except OSError:
                continue
            fallback.append(path)
        # A different page may have populated the directory cache before this
        # output appeared. An exact path also works in a search-only directory.
        if valid_exact():
            return expected
        if len(fallback) == 1 and self.belongs_to(fallback[0], source, require_map=True):
            return fallback[0] if valid_output(fallback[0], min_mtime_ns, layout=layout) else None
        return None
