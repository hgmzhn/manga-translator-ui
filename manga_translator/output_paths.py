"""Shared output planning and artifact checks for the CLI, desktop catalog and task audit."""

from __future__ import annotations

import os
import stat
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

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
    counts = Counter(_candidate_key(name) for name in names.values())
    unavailable = {_candidate_key(name) for name in occupied}
    reserved = unavailable | {name for name, count in counts.items() if count == 1}
    result = {}
    for root, name in sorted(names.items()):
        key = _candidate_key(name)
        if counts[key] > 1 or key in unavailable:
            parent = os.path.basename(os.path.dirname(root)) or "root"
            prefix = name = f"{parent}_{name}"
            suffix = 2
            while _candidate_key(name) in reserved:
                name = f"{prefix}_{suffix}"
                suffix += 1
            reserved.add(_candidate_key(name))
        result[path_key(root)] = name
    return result


class OutputLayout:
    """Build once per selection. Folder and retry subsets must retain the same layout."""

    def __init__(self, roots: Iterable[str] = (), standalone: Iterable[str] = ()):
        selected = set(roots)
        standalone = tuple(standalone)
        self._name_conflicts: dict[str, str] = {}
        self._directory_aliases: dict[tuple[str, str], bool] = {}
        by_stem = defaultdict(set)
        for path in standalone:
            if is_archive(path):
                selected.add(path)
                continue
            parent, filename = os.path.split(os.path.abspath(path))
            by_stem[_candidate_key(os.path.splitext(filename)[0])].add(parent)
        self.subdirs = _unique_subdirs(selected)
        # Allocate once across all duplicate stems, avoiding an O(stems * folders) scan.
        self._loose = _unique_subdirs(
            {p for parents in by_stem.values() if len(parents) > 1 for p in parents},
            self.subdirs.values(),
        )
        self._duplicate_stems = {key for key, parents in by_stem.items() if len(parents) > 1}

        self.register_files(standalone)

    def register_files(self, files: Iterable[str]) -> None:
        """Index complete sibling sets before looking up alternate image extensions."""
        by_stem = defaultdict(set)
        for source in files:
            full_path = os.path.abspath(source)
            stem, ext = os.path.splitext(full_path)
            if ext.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                by_stem[_candidate_key(stem)].add(full_path)
        reserved = set(by_stem)
        for paths in by_stem.values():
            if len(paths) < 2:
                continue
            for path in sorted(paths):
                candidate = path
                number = 2
                while _candidate_key(candidate) in reserved:
                    candidate = f"{path}_{number}"
                    number += 1
                reserved.add(_candidate_key(candidate))
                self._name_conflicts[path_key(path)] = os.path.basename(candidate)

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
                subdir = self._loose.get(path_key(parent), "") if _candidate_key(stem) in self._duplicate_stems else ""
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
    return f"mt-empty-v1 {info.st_ino} {info.st_mtime_ns} {info.st_ctime_ns}".encode("ascii")


def record_empty_text_export(path: str) -> None:
    """Record a successful zero-length template export without changing its contents."""
    info = os.stat(path)
    if info.st_size:
        return
    marker = _empty_text_marker(path)
    signature = _empty_text_signature(info)
    try:
        with open(marker, "xb") as stream:
            stream.write(signature)
    except FileExistsError:
        if os.path.islink(marker) or not os.path.isfile(marker):
            raise
        with open(marker, "r+b") as stream:
            if not stream.read(12).startswith(b"mt-empty-v1 "):
                raise FileExistsError(marker)
            stream.seek(0)
            stream.write(signature)
            stream.truncate()


def valid_output(path: str, min_mtime_ns: int = 0, *, allow_empty_text: bool = False) -> bool:
    if not path:
        return False
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns < min_mtime_ns:
            return False
        if info.st_size > 0:
            return True
        if allow_empty_text:
            marker = _empty_text_marker(path)
            if os.path.isfile(marker) and not os.path.islink(marker):
                with open(marker, "rb") as stream:
                    return stream.read(128) == _empty_text_signature(info)
    except (OSError, ValueError):
        pass
    return False


@dataclass(frozen=True)
class ProjectRepair:
    """A previously completed image and the metadata that still needs to be saved."""

    image: str
    project: str


def project_repair_image(source: str, save_info: dict) -> str | None:
    """Reuse an earlier image while reconstructing its missing project metadata."""
    repair = save_info.get("project_repairs", {}).get(path_key(source))
    return repair.image if repair and valid_output(repair.image) else None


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
