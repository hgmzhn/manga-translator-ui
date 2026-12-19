"""Shared, read-only output planning for the CLI, desktop catalog and task audit."""

from __future__ import annotations

import os
import stat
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


def _unique_subdirs(roots: Iterable[str]) -> dict[str, str]:
    """Disambiguate duplicate input names consistently, independent of selection order."""
    names = {}
    for root in roots:
        if root:
            root = os.path.abspath(root)
            name = os.path.basename(root)
            names[root] = os.path.splitext(name)[0] if is_archive(root) else name
    counts = Counter(name.casefold() for name in names.values())
    reserved = {name for name, count in counts.items() if count == 1}
    result = {}
    for root, name in sorted(names.items()):
        if counts[name.casefold()] > 1:
            parent = os.path.basename(os.path.dirname(root)) or "root"
            prefix = name = f"{parent}_{name}"
            suffix = 2
            while name.casefold() in reserved:
                name = f"{prefix}_{suffix}"
                suffix += 1
            reserved.add(name.casefold())
        result[path_key(root)] = name
    return result


class OutputLayout:
    """Build once per selection. Folder and retry subsets must retain the same layout."""

    def __init__(self, roots: Iterable[str] = (), standalone: Iterable[str] = ()):
        self.subdirs = _unique_subdirs(set(roots))
        by_stem = defaultdict(set)
        for path in standalone:
            parent, filename = os.path.split(os.path.abspath(path))
            by_stem[os.path.splitext(filename)[0].casefold()].add(parent)
        self._loose = {
            stem: _unique_subdirs(parents) for stem, parents in by_stem.items() if len(parents) > 1
        }

    @classmethod
    def from_sources(cls, sources: Mapping[str, str | None]) -> OutputLayout:
        return cls(
            (root for root in sources.values() if root),
            (src for src, root in sources.items() if not root),
        )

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
            filename = f"{stem}.{extension}"
        if to_source:
            directory = os.path.join(parent, "manga_translator_work", "result")
        elif output:
            directory = _archive_dir(parent, output) or self._folder_dir(parent, output, root)
            if not directory:
                subdir = self._loose.get(stem.casefold(), {}).get(path_key(parent), "")
                directory = os.path.join(output, subdir)
            if path_key(directory) == path_key(parent):
                # The selected output root would overwrite the source itself.
                directory = os.path.join(parent, "manga_translator_work", "result")
        else:
            return None
        return os.path.normpath(os.path.join(directory, filename))


def valid_output(path: str, min_mtime_ns: int = 0) -> bool:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_mtime_ns >= min_mtime_ns


def _candidate_key(name: str) -> str:
    # Only a lookup bucket. The filesystem decides whether a spelling is an alias.
    return unicodedata.normalize("NFC", name).casefold()


class OutputFileIndex:
    """Index nonempty files once per directory, including valid symlink targets."""

    def __init__(self):
        self._entries: dict[str, dict[str, list[tuple[str, int]]]] = {}

    def clear(self) -> None:
        self._entries.clear()

    def _scan(self, directory: str) -> dict[str, list[tuple[str, int]]]:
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
                    files[_candidate_key(stem)].append((entry.path, info.st_mtime_ns))
        except OSError:
            pass
        self._entries[directory] = files
        return files

    def find(
        self, expected: str, *, allow_other_format: bool = False, min_mtime_ns: int = 0
    ) -> str | None:
        directory, name = os.path.split(os.path.abspath(expected))
        stem, extension = os.path.splitext(name)
        fallback = []
        for path, modified in self._scan(directory).get(_candidate_key(stem), ()):
            if modified < min_mtime_ns:
                continue
            if os.path.basename(path) == name:
                return path
            candidate_stem, ext = os.path.splitext(os.path.basename(path))
            try:
                if ext.lower() == extension.lower() and os.path.samefile(path, expected):
                    return path
                if not allow_other_format or ext.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                    continue
                if candidate_stem != stem and not os.path.samefile(path, os.path.join(directory, stem + ext)):
                    continue
            except OSError:
                continue
            fallback.append(path)
        return fallback[0] if len(fallback) == 1 else None
