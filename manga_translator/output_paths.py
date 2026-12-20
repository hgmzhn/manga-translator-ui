"""Shared output planning and artifact checks for the CLI, desktop catalog and task audit."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import threading
import time
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple

from .image_formats import SUPPORTED_IMAGE_EXTENSIONS
from .output_lock import publication_lock

SUPPORTED_ARCHIVE_EXTENSIONS = frozenset({".pdf", ".epub", ".cbz", ".cbr", ".zip"})
_MISSING_MAP = object()
_READABLE_IMAGE_CACHE_SIZE = 65536
_PARALLEL_DECODE_BUDGET_BYTES = 128 * 1024 * 1024
_MAX_PARALLEL_DECODE_IMAGE_BYTES = 32 * 1024 * 1024


class _CacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int | None
    currsize: int


class _ImageReadableCache:
    """Thread-safe bounded LRU cache that releases its lock during image decoding."""

    def __init__(self, maxsize: int = _READABLE_IMAGE_CACHE_SIZE):
        self._maxsize = maxsize
        self._cache: OrderedDict[tuple[str, tuple[int, ...]], bool] = OrderedDict()
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def contains(self, path: str, version: tuple[int, ...]) -> bool:
        with self._lock:
            return (path, version) in self._cache

    def __call__(self, path: str, version: tuple[int, ...]) -> bool:
        key = (path, version)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self._hits += 1
                return cached
            self._misses += 1
        # Only cache a definitive result for this exact version, never pixels or I/O errors.
        result = check_image(path)
        if file_version(os.stat(path)) != version:
            return False
        with self._lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            if len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)
        return result

    def cache_clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._hits = 0
            self._misses = 0

    def cache_info(self) -> _CacheInfo:
        with self._lock:
            return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._cache))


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
        self._folder_dir_cache: dict[tuple[str, str, str | None], str | None] = {}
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
        flat_reserved = (
            {
                filename_bucket(os.path.splitext(os.path.basename(path))[0])
                for paths in by_stem.values() for path in paths if path_key(path) in self._flat_files
            }
            if self._flat_files
            else set()
        )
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
        return normalize_output_format(fmt) is None and (
            not self._name_conflicts or path_key(source) not in self._name_conflicts
        )

    def _same_directory(self, directory: str, parent: str) -> bool:
        if directory == parent:
            return True
        raw_pair = (directory, parent)
        cached = self._directory_aliases.get(raw_pair)
        if cached is not None:
            return cached
        pair = (path_key(directory), path_key(parent))
        if pair[0] == pair[1]:
            same = True
        elif pair in self._directory_aliases:
            same = self._directory_aliases[pair]
        else:
            try:
                same = os.path.samefile(directory, parent)
            except OSError:
                same = False
            self._directory_aliases[pair] = same
        self._directory_aliases[raw_pair] = same
        return same

    @classmethod
    def from_sources(cls, sources: Mapping[str, str | None]) -> OutputLayout:
        layout = cls(
            (root for root in sources.values() if root),
            (src for src, root in sources.items() if not root),
        )
        layout.register_files(sources)
        return layout

    def _folder_dir(self, parent: str, output: str, root: str | None) -> str | None:
        cache_key = (parent, output, root)
        if cache_key in self._folder_dir_cache:
            return self._folder_dir_cache[cache_key]
        result: str | None = None
        if root and is_archive(root):
            name = self.subdirs.get(path_key(root), os.path.splitext(os.path.basename(root))[0])
            result = os.path.abspath(os.path.join(output, name))
        else:
            # Walk up by components, so Vol1 cannot match Vol10 or a different drive.
            current = parent
            while True:
                subdir = self.subdirs.get(path_key(current))
                if subdir is not None:
                    relative = os.path.relpath(parent, current)
                    result = os.path.abspath(os.path.join(output, subdir, relative))
                    break
                ancestor = os.path.dirname(current)
                if current == ancestor:
                    break
                current = ancestor
        self._folder_dir_cache[cache_key] = result
        return result

    def image_path(
        self, source: str, output: str | None, fmt: str | None, to_source: bool,
        *, root: str | None = None, owners: OutputFileIndex | None = None,
    ) -> str | None:
        abs_source = os.path.abspath(source)
        parent, filename = os.path.split(abs_source)
        stem = os.path.splitext(filename)[0]
        extension = normalize_output_format(fmt)
        if extension:
            # Preserve the source extension when a forced format would collapse
            # two distinct inputs such as page.jpg and page.png into page.png.
            output_stem = (
                self._name_conflicts.get(os.path.normcase(abs_source), stem)
                if self._name_conflicts
                else stem
            )
            filename = f"{output_stem}.{extension}"
        if to_source:
            directory = os.path.join(parent, "manga_translator_work", "result")
        elif output:
            directory = _archive_dir(parent, output) or self._folder_dir(parent, output, root)
            if not directory:
                subdir = (
                    self._loose.get(path_key(parent), "")
                    if self._duplicate_stems and filename_bucket(stem) in self._duplicate_stems
                    else ""
                )
                directory = os.path.abspath(os.path.join(output, subdir))
            if self._same_directory(directory, parent):
                # The selected output root would overwrite the source itself.
                directory = os.path.join(parent, "manga_translator_work", "result")
        else:
            return None
        owner_index = owners or self._owners
        target = os.path.join(directory, filename)
        if not owner_index.file_may_exist(target) or owner_index.belongs_to(target, source):
            return target

        # A separate batch may have assigned the exact filename to another
        # page. Reserve a full-filename variant without taking a sibling's name.
        base = os.path.basename(abs_source)
        ext = os.path.splitext(filename)[1]
        number = 1
        while True:
            candidate_stem = base if number == 1 else f"{base}_{number}"
            number += 1
            if filename_bucket(candidate_stem) in self._reserved_stems:
                continue
            candidate = os.path.normpath(os.path.join(directory, candidate_stem + ext))
            if not os.path.lexists(candidate) or owner_index.belongs_to(candidate, source, require_map=True):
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


def _require_writable_target(target: str) -> int | None:
    """Reject read-only regular targets before staging, and return POSIX mode to preserve."""
    try:
        info = os.stat(target)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    # POSIX rename only checks parent directory permissions; checking before staging
    # also prevents temp/marker/checkpoint side effects for read-only targets on Windows.
    if not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), target)
    return (stat.S_IMODE(info.st_mode) & 0o777) if os.name != "nt" else None


def _write_empty_text(path: str) -> None:
    mode = _require_writable_target(path)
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
        if mode is not None:
            os.chmod(staged, mode)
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


_readable_image = _ImageReadableCache(_READABLE_IMAGE_CACHE_SIZE)


def _estimated_decoded_bytes(path: str) -> int | None:
    """Estimate uncompressed pixel memory from the image header without decoding pixels."""
    from PIL import Image

    try:
        with open(path, "rb") as stream:
            with Image.open(stream) as image:
                width, height = image.size
                if width <= 0 or height <= 0:
                    return None
                # Pillow allocates 1 byte/px for L/1/P and 4 bytes/px for RGB/RGBA/CMYK/I/F.
                bpp = 1 if image.mode in {"1", "L", "P"} else 4
                return width * height * bpp
    except Exception:
        return None


def prefetch_readable_images(
    paths: Iterable[str],
    *,
    cancel_event: threading.Event | None = None,
    max_workers: int | None = None,
    memory_budget_bytes: int = _PARALLEL_DECODE_BUDGET_BYTES,
    max_parallel_image_bytes: int = _MAX_PARALLEL_DECODE_IMAGE_BYTES,
) -> None:
    """Warm `_readable_image` in parallel under a decoded-pixel memory budget.

    Oversized images (such as long-strip webtoons) are excluded from parallel prefetch
    so they remain decoded one at a time on the caller path without spiking RAM.
    """
    candidates: list[tuple[str, tuple[int, ...]]] = []
    seen: set[tuple[str, tuple[int, ...]]] = set()
    for path in paths:
        if cancel_event is not None and cancel_event.is_set():
            return
        if not path or os.path.splitext(path)[1].lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            continue
        try:
            info = os.stat(path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            continue
        version = file_version(info)
        key = (path, version)
        if key in seen or _readable_image.contains(path, version):
            continue
        seen.add(key)
        candidates.append(key)

    if not candidates:
        return

    from PIL import Image

    # Initialize Pillow plugin registries once before worker threads decode concurrently.
    Image.init()

    if len(candidates) == 1:
        if cancel_event is None or not cancel_event.is_set():
            path, version = candidates[0]
            est_bytes = _estimated_decoded_bytes(path)
            if est_bytes is not None and est_bytes <= max_parallel_image_bytes:
                try:
                    _readable_image(path, version)
                except (OSError, ValueError):
                    pass
        return

    default_workers = min(8, max(2, os.cpu_count() or 4))
    worker_limit = max(1, int(max_workers)) if max_workers is not None else default_workers
    workers = min(len(candidates), worker_limit)
    budget = max(1, int(memory_budget_bytes))
    budget_cond = threading.Condition()
    in_flight_bytes = 0

    def _probe(item: tuple[str, tuple[int, ...]]) -> None:
        nonlocal in_flight_bytes
        if cancel_event is not None and cancel_event.is_set():
            return
        path, version = item
        est_bytes = _estimated_decoded_bytes(path)
        if est_bytes is None or est_bytes > max_parallel_image_bytes:
            # Leave oversized or unreadable-header images to serial validation.
            return
        with budget_cond:
            while (
                in_flight_bytes > 0
                and in_flight_bytes + est_bytes > budget
                and (cancel_event is None or not cancel_event.is_set())
            ):
                budget_cond.wait(timeout=0.05)
            if cancel_event is not None and cancel_event.is_set():
                return
            in_flight_bytes += est_bytes
        try:
            _readable_image(path, version)
        except (OSError, ValueError):
            pass
        finally:
            with budget_cond:
                in_flight_bytes -= est_bytes
                budget_cond.notify_all()

    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="image_check")
    futures = []
    try:
        for item in candidates:
            if cancel_event is not None and cancel_event.is_set():
                break
            futures.append(executor.submit(_probe, item))
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                for pending in futures:
                    pending.cancel()
                with budget_cond:
                    budget_cond.notify_all()
                break
            future.result()
    finally:
        with budget_cond:
            budget_cond.notify_all()
        # Cancel unstarted futures and wait for the bounded in-flight decodes so
        # no stray thread holds an open handle after cancellation.
        executor.shutdown(wait=True, cancel_futures=True)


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
                if file_version(os.stat(path)) != version:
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
    _require_writable_target(target)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(target), suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        mode = _require_writable_target(target)
        if mode is not None:
            os.chmod(temporary, mode)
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


def _stat_dir_version(path: str) -> tuple[int, ...] | None:
    """Stat the real directory (following directory symlinks) for cache invalidation."""
    try:
        return file_version(os.stat(path))
    except OSError:
        return None


def _symlink_watch_dirs(link_path: str, base_dir_keys: set[str]) -> tuple[str, ...]:
    """Return external parent directories traversed by a chained symlink."""
    extra: list[str] = []
    seen = set(base_dir_keys)
    current = link_path
    for _ in range(40):
        try:
            raw_target = os.readlink(current)
        except OSError:
            break
        next_path = (
            raw_target
            if os.path.isabs(raw_target)
            else os.path.join(os.path.dirname(current), raw_target)
        )
        next_path = os.path.normpath(next_path)
        parent = os.path.dirname(next_path) or "."
        parent_key = path_key(parent)
        real_parent_key = path_key(os.path.realpath(parent))
        if parent_key not in seen and real_parent_key not in seen:
            seen.add(parent_key)
            seen.add(real_parent_key)
            extra.append(parent)
        if not os.path.islink(next_path):
            break
        current = next_path
    return tuple(extra)


class OutputOwners:
    """Index recorded names, but confirm aliases against the filesystem before use."""

    def __init__(
        self, directory: str, mapping: dict, *, symlinks: Iterable[tuple[str, str]] | None = None,
    ):
        self.mapping = mapping
        self._names = defaultdict(set)
        self.watched_dirs: tuple[str, ...] = ()
        for name in mapping:
            if name:
                self._names[filename_bucket(os.path.basename(name))].add(name)
        # An old map may record only a symlink, even when the new writer is
        # publishing through its physical filename. Index those links once.
        if not mapping:
            return
        base_dir = directory or "."
        base_dir_keys = {path_key(base_dir), path_key(os.path.realpath(base_dir))}
        watched: list[str] = []
        watched_keys = set(base_dir_keys)

        def record_link(entry_path: str, aliases: Iterable[str]) -> None:
            for ext_dir in _symlink_watch_dirs(entry_path, base_dir_keys):
                ext_key = path_key(os.path.realpath(ext_dir))
                if ext_key not in watched_keys:
                    watched_keys.add(ext_key)
                    watched.append(ext_dir)
            target = os.path.basename(os.path.realpath(entry_path))
            self._names[filename_bucket(target)].update(aliases)

        if symlinks is not None:
            for entry_name, entry_path in symlinks:
                aliases = self._names.get(filename_bucket(entry_name))
                if aliases:
                    record_link(entry_path, aliases)
            self.watched_dirs = tuple(watched)
            return
        try:
            with os.scandir(base_dir) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        aliases = self._names.get(filename_bucket(entry.name))
                        if aliases:
                            record_link(entry.path, aliases)
        except OSError:
            # Search-only directories still allow looking up a known filename.
            # Keep the exact map even if the optional alias scan was denied.
            for name in mapping:
                link = os.path.join(directory, os.path.basename(name))
                if os.path.islink(link):
                    record_link(link, (name,))
        self.watched_dirs = tuple(watched)

    def keys_for(self, path: str) -> set[str]:
        if not self._names:
            return set()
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

    def __init__(self, *, snapshot_cache: bool = False):
        self._snapshot_cache = bool(snapshot_cache)
        self._entries: dict[str, dict[str, list[str]]] = {}
        self._sources: dict[str, object] = {}
        self._dir_status: dict[str, str] = {}
        self._dir_checked_ns: dict[str, int] = {}
        self._dir_all_files: dict[str, set[str]] = {}
        self._dir_symlinks: dict[str, tuple[tuple[str, str], ...]] = {}
        self._dirs_with_map: set[str] = set()
        self._dir_key_cache: dict[str, str] = {}

    def clear(self) -> None:
        self._entries.clear()
        self._sources.clear()
        self._dir_status.clear()
        self._dir_checked_ns.clear()
        self._dir_all_files.clear()
        self._dir_symlinks.clear()
        self._dirs_with_map.clear()
        self._dir_key_cache.clear()

    def invalidate_directory(self, directory: str) -> None:
        dir_key = self._dir_key(directory)
        self._entries.pop(dir_key, None)
        self._sources.pop(dir_key, None)
        self._dir_status.pop(dir_key, None)
        self._dir_checked_ns.pop(dir_key, None)
        self._dir_all_files.pop(dir_key, None)
        self._dir_symlinks.pop(dir_key, None)
        self._dirs_with_map.discard(dir_key)

    def _dir_key(self, directory: str) -> str:
        key = self._dir_key_cache.get(directory)
        if key is None:
            key = path_key(directory or ".")
            self._dir_key_cache[directory] = key
        return key

    def dir_checked_ns(self, directory: str) -> int | None:
        if not self._snapshot_cache:
            return None
        dir_key = self._dir_key(directory)
        if self._dir_status.get(dir_key) in {"missing", "scanned"}:
            return self._dir_checked_ns.get(dir_key)
        return None

    @staticmethod
    def _split_abs(path: str) -> tuple[str, str]:
        if (
            os.path.isabs(path)
            and (os.name != "nt" or (len(path) >= 3 and (path[1] == ":" or path.startswith("\\\\"))))
            and (os.altsep is None or os.altsep not in path)
            and (os.sep + os.sep) not in path[2:]
            and (os.sep + "." + os.sep) not in path
            and (os.sep + ".." + os.sep) not in path
            and not path.endswith((os.sep + ".", os.sep + ".."))
        ):
            directory, name = os.path.split(path)
            if directory and name:
                return directory, name
        return os.path.split(os.path.abspath(path))

    def file_may_exist(self, path: str) -> bool:
        if not self._snapshot_cache:
            return os.path.isfile(path)
        directory, name = self._split_abs(path)
        self._scan(directory)
        dir_key = self._dir_key(directory)
        status = self._dir_status.get(dir_key)
        if status == "missing":
            return False
        if status == "scanned":
            if filename_bucket(name) not in self._dir_all_files[dir_key]:
                return False
        return os.path.isfile(path)

    def _mapped_sources(self, path: str, *, verify_fresh: bool = False) -> set[str]:
        directory = os.path.dirname(path)
        dir_key = self._dir_key(directory)
        if self._snapshot_cache and not verify_fresh:
            cached = self._sources.get(dir_key)
            if cached is _MISSING_MAP:
                return set()
            if cached is not None and cached[3] is not None:
                return cached[3].sources(path)
            if cached is None:
                status = self._dir_status.get(dir_key)
                if status == "missing" or (status == "scanned" and dir_key not in self._dirs_with_map):
                    self._sources[dir_key] = _MISSING_MAP
                    return set()
        map_path = os.path.join(directory, "translation_map.json")
        try:
            map_version = file_version(os.stat(map_path))
            dir_version = _stat_dir_version(directory or ".")
            cached = self._sources.get(dir_key)
            cache_valid = False
            if cached and cached is not _MISSING_MAP:
                cached_map_ver, cached_dir_ver, cached_extra_vers, _ = cached
                if (
                    cached_map_ver == map_version
                    and cached_dir_ver is not None
                    and cached_dir_ver == dir_version
                ):
                    cache_valid = not cached_extra_vers or all(
                        ext_ver is not None and _stat_dir_version(ext_dir) == ext_ver
                        for ext_dir, ext_ver in cached_extra_vers
                    )
            if not cache_valid:
                try:
                    with open(map_path, encoding="utf-8-sig") as stream:
                        raw = json.load(stream)
                except ValueError:
                    # Do not cache a corrupt or mid-write map as permanently missing;
                    # key the invalid sentinel to this stat version so updates reload immediately.
                    self._sources[dir_key] = (map_version, dir_version, (), None)
                    return set()
                if not isinstance(raw, dict):
                    self._sources[dir_key] = (map_version, dir_version, (), None)
                    return set()
                symlinks = (
                    self._dir_symlinks.get(dir_key)
                    if (self._snapshot_cache and not verify_fresh and dir_key in self._dirs_with_map)
                    else None
                )
                owners = OutputOwners(directory, raw, symlinks=symlinks)
                extra_vers = tuple((ext_dir, _stat_dir_version(ext_dir)) for ext_dir in owners.watched_dirs)
                self._sources[dir_key] = (map_version, dir_version, extra_vers, owners)
            owners = self._sources[dir_key][3]
            return owners.sources(path) if owners is not None else set()
        except (FileNotFoundError, NotADirectoryError):
            if self._snapshot_cache:
                self._sources[dir_key] = _MISSING_MAP
            else:
                self._sources.pop(dir_key, None)
            return set()
        except OSError:
            return set()

    def mapped_source(self, path: str) -> str | None:
        owners = self._mapped_sources(path)
        return next(iter(owners)) if len(owners) == 1 else None

    def belongs_to(
        self, output: str, source: str, *, require_map: bool = False, verify_fresh: bool = False,
    ) -> bool:
        owners = self._mapped_sources(output, verify_fresh=verify_fresh)
        return all(same_path(owner, source) for owner in owners) if owners else not require_map

    def _scan(self, directory: str) -> dict[str, list[str]]:
        dir_key = self._dir_key(directory)
        if dir_key in self._entries:
            return self._entries[dir_key]
        files = defaultdict(list)
        all_files: set[str] = set()
        symlinks: list[tuple[str, str]] = []
        has_map = False
        stat_denied = False
        scanned_ns = time.perf_counter_ns()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            symlinks.append((entry.name, entry.path))
                    except OSError:
                        stat_denied = True
                    name_bucket = filename_bucket(entry.name)
                    if name_bucket == "translation_map.json":
                        has_map = True
                    try:
                        info = entry.stat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        stat_denied = True
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    all_files.add(name_bucket)
                    if info.st_size <= 0:
                        continue
                    stem = os.path.splitext(entry.name)[0]
                    files[filename_bucket(stem)].append(entry.path)
            if stat_denied:
                self._dir_status[dir_key] = "unreadable"
            else:
                self._dir_status[dir_key] = "scanned"
                self._dir_checked_ns[dir_key] = scanned_ns
                self._dir_all_files[dir_key] = all_files
                self._dir_symlinks[dir_key] = tuple(symlinks)
                if has_map:
                    self._dirs_with_map.add(dir_key)
        except (FileNotFoundError, NotADirectoryError):
            self._dir_status[dir_key] = "missing"
            self._dir_checked_ns[dir_key] = scanned_ns
            self._dir_all_files[dir_key] = set()
            self._dir_symlinks[dir_key] = ()
        except OSError:
            # Distinguish PermissionError / search-only directories from missing ones.
            self._dir_status[dir_key] = "unreadable"
        self._entries[dir_key] = files
        return files

    def candidate_image_for_find(
        self, expected: str, *, source: str | None = None, allow_alternate: bool = False,
    ) -> str | None:
        """Resolve the single candidate image `find()` would validate, without decoding pixels."""
        directory, name = self._split_abs(expected)
        stem, extension = os.path.splitext(name)
        entries = self._scan(directory)
        dir_key = self._dir_key(directory)
        status = self._dir_status.get(dir_key)
        if self._snapshot_cache and status == "missing":
            return None
        fallback = []
        for path in entries.get(filename_bucket(stem), ()):
            if os.path.basename(path) == name:
                return expected if (source is None or self.belongs_to(expected, source)) else None
            candidate_stem, ext = os.path.splitext(os.path.basename(path))
            try:
                if ext.lower() == extension.lower() and os.path.samefile(path, expected):
                    return expected if (source is None or self.belongs_to(expected, source)) else None
                if not allow_alternate or not source or ext.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                    continue
                if candidate_stem != stem and not os.path.samefile(path, os.path.join(directory, stem + ext)):
                    continue
            except OSError:
                continue
            fallback.append(path)
        if not (self._snapshot_cache and status == "scanned"):
            if os.path.isfile(expected) and (source is None or self.belongs_to(expected, source)):
                return expected
        if len(fallback) == 1 and self.belongs_to(fallback[0], source, require_map=True):
            return fallback[0]
        return None

    def find(
        self, expected: str, *, source: str | None = None, allow_alternate: bool = False, min_mtime_ns: int = 0,
        layout: OutputLayout | None = None,
    ) -> str | None:
        def valid_exact():
            # A different page may claim this name after planning, even with a fixed format.
            if source is not None and not self.belongs_to(
                expected, source, verify_fresh=self._snapshot_cache,
            ):
                return False
            if not valid_output(expected, min_mtime_ns, layout=layout):
                return False
            # Re-check translation_map.json version on final acceptance so a concurrent
            # writer claiming this filename for another page cannot be attributed here.
            return source is None or not self._snapshot_cache or self.belongs_to(
                expected, source, verify_fresh=True
            )

        directory, name = self._split_abs(expected)
        stem, extension = os.path.splitext(name)
        entries = self._scan(directory)
        dir_key = self._dir_key(directory)
        status = self._dir_status.get(dir_key)
        if self._snapshot_cache and status == "missing":
            return None
        fallback = []
        for path in entries.get(filename_bucket(stem), ()):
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
        if not (self._snapshot_cache and status == "scanned"):
            # A different page may have populated the directory cache before this
            # output appeared. An exact path also works in a search-only directory.
            if valid_exact():
                return expected
        if (
            len(fallback) == 1
            and self.belongs_to(fallback[0], source, require_map=True, verify_fresh=self._snapshot_cache)
            and valid_output(fallback[0], min_mtime_ns, layout=layout)
            and (
                not self._snapshot_cache
                or self.belongs_to(fallback[0], source, require_map=True, verify_fresh=True)
            )
        ):
            return fallback[0]
        return None
