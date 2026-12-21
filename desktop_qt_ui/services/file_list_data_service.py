"""后台构建桌面文件列表所需的完整、不可变快照。"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional

from manga_translator.image_formats import SUPPORTED_IMAGE_EXTENSIONS
from manga_translator.output_paths import (
    SUPPORTED_ARCHIVE_EXTENSIONS,
    OutputFileIndex,
    OutputLayout,
    file_version,
    filename_bucket,
    pending_project_path,
    valid_output,
)
from manga_translator.utils.path_manager import (
    _project_owner,
    _shared_stem,
    json_path_candidates,
    resolve_original_image_path,
)
from PyQt6.QtCore import QObject, pyqtSignal

from services.task_audit_service import (
    CheckedOutput,
    OutputDirectoryIndex,
)

SUPPORTED_LIST_EXTENSIONS = frozenset(SUPPORTED_IMAGE_EXTENSIONS) | SUPPORTED_ARCHIVE_EXTENSIONS
KIND_FOLDER = "folder"
KIND_IMAGE = "image"
KIND_ARCHIVE = "archive"
_VERIFY_CHUNK_SIZE = 512
_PROGRESS_EMIT_INTERVAL_SEC = 0.08
_PROGRESS_EMIT_BATCH_SIZE = 128
_DEFAULT_JSON_PATH_CANDIDATES = json_path_candidates
_WORKFLOW_WORK_SUBDIRS = {
    "export_original": "originals",
    "export_translation": "translations",
    "translate_json_only": "json",
}


def canonical_path_key(path: str) -> str:
    """Windows 友好的路径身份键；显示路径仍保留规范化后的原大小写。"""
    return os.path.normcase(os.path.abspath(path))


def natural_sort_key(path: str) -> tuple:
    name = os.path.basename(os.path.normpath(path))
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", name))


@dataclass(frozen=True, slots=True)
class FileCatalogNode:
    path: str
    kind: str
    children: tuple["FileCatalogNode", ...] = ()
    file_count: int = 0
    source_path: Optional[str] = None
    json_path: Optional[str] = None
    source_root: Optional[str] = None
    mtime_ns: int = 0
    size: int = 0
    output_path: Optional[str] = None
    translated_count: int = 0
    failed_count: int = 0
    failed: bool = False
    failure_message: Optional[str] = None
    requires_output: bool = False
    output_mtime_ns: int = 0
    output_check: CheckedOutput | None = None
    source_identity: tuple[int, ...] | None = None
    # Zero when a source-only scan could not inspect this page's output.
    output_checked_ns: int = field(default=0, compare=False)

    @property
    def name(self) -> str:
        return os.path.basename(self.path) or self.path

    @property
    def thumbnail_key(self) -> tuple[str, int, int]:
        return canonical_path_key(self.path), self.mtime_ns, self.size


@dataclass(frozen=True, slots=True)
class FileCatalogSnapshot:
    generation: int
    sources: tuple[str, ...]
    roots: tuple[FileCatalogNode, ...]
    files: tuple[str, ...]
    image_files: tuple[str, ...]
    editor_files: tuple[str, ...]
    file_to_folder: dict[str, Optional[str]]
    source_by_file: dict[str, str]
    json_by_file: dict[str, str]
    excluded_folders: tuple[str, ...] = ()
    excluded_files: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    output_verified: bool = True
    _node_coords_by_key: Optional[dict[str, tuple[tuple[int, ...], ...]]] = field(
        default=None, init=False, repr=False, compare=False
    )
    _unique_json_counts: Optional[dict[str, int]] = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def unique_json_count(self) -> int:
        """Return lexically deduplicated project JSON count without disk syscalls."""
        counts = self._unique_json_counts
        if counts is None:
            counts = {}
            for path in self.json_by_file.values():
                if path:
                    key = canonical_path_key(path)
                    counts[key] = counts.get(key, 0) + 1
            object.__setattr__(self, "_unique_json_counts", counts)
        return len(counts)

    def _get_node_coords_by_key(self) -> dict[str, tuple[tuple[int, ...], ...]]:
        """惰性构建并缓存规范化源路径到目录树节点坐标的映射索引。"""
        cached = self._node_coords_by_key
        if cached is not None:
            return cached
        coords_map: dict[str, list[tuple[int, ...]]] = {}

        def visit(node: FileCatalogNode, coord: tuple[int, ...]) -> None:
            if node.kind in {KIND_IMAGE, KIND_ARCHIVE}:
                node_key = canonical_path_key(node.path)
                coords_map.setdefault(node_key, []).append(coord)
                if node.source_path and node.source_path != node.path:
                    src_key = canonical_path_key(node.source_path)
                    if src_key != node_key:
                        coords_map.setdefault(src_key, []).append(coord)
                return
            for idx, child in enumerate(node.children):
                visit(child, coord + (idx,))

        for root_idx, root in enumerate(self.roots):
            visit(root, (root_idx,))

        frozen_map = {k: tuple(v) for k, v in coords_map.items()}
        object.__setattr__(self, "_node_coords_by_key", frozen_map)
        return frozen_map

    @classmethod
    def empty(cls, generation: int = 0) -> "FileCatalogSnapshot":
        return cls(generation, (), (), (), (), (), {}, {}, {})

    def images_only(self) -> "FileCatalogSnapshot":
        """生成编辑器投影；复用同一份扫描数据，不再次访问磁盘。"""
        if self.files == self.image_files:
            return self

        def keep_images(node: FileCatalogNode) -> Optional[FileCatalogNode]:
            if node.kind == KIND_ARCHIVE:
                return None
            if node.kind == KIND_IMAGE:
                return node
            children = tuple(child for child in (keep_images(item) for item in node.children) if child is not None)
            return FileCatalogNode(
                path=node.path,
                kind=node.kind,
                children=children,
                file_count=sum(child.file_count for child in children),
                source_root=node.source_root,
                mtime_ns=node.mtime_ns,
                size=node.size,
                translated_count=sum(child.translated_count for child in children),
                failed_count=sum(child.failed_count for child in children),
            )

        roots = tuple(node for node in (keep_images(root) for root in self.roots) if node is not None)
        allowed = set(self.image_files)
        json_allowed = allowed | set(self.editor_files)
        return FileCatalogSnapshot(
            generation=self.generation,
            sources=self.sources,
            roots=roots,
            files=self.image_files,
            image_files=self.image_files,
            editor_files=self.editor_files,
            file_to_folder={path: folder for path, folder in self.file_to_folder.items() if path in allowed},
            source_by_file={path: source for path, source in self.source_by_file.items() if path in allowed},
            json_by_file={
                path: json_path
                for path, json_path in self.json_by_file.items()
                if path in json_allowed
            },
            excluded_folders=self.excluded_folders,
            excluded_files=self.excluded_files,
            warnings=self.warnings,
            output_verified=self.output_verified,
        )

    def _node_at(self, coord: tuple[int, ...]) -> FileCatalogNode:
        node = self.roots[coord[0]]
        for row in coord[1:]:
            node = node.children[row]
        return node

    def _with_changes(
        self,
        changes,
        *,
        polling: bool = False,
        clearing: bool = False,
        checks=None,
        verified: bool = False,
        skip_output_check: bool = False,
    ) -> "FileCatalogSnapshot":
        """Group edits by tree coordinates so each affected folder is rebuilt only once."""
        index = self._get_node_coords_by_key()
        tree = {}
        for path, values in changes:
            if not path:
                continue
            key = canonical_path_key(path)
            for coord in index.get(key, ()):
                # Replay was verified per node. Live events may still update aliases.
                if verified and canonical_path_key(self._node_at(coord).path) != key:
                    continue
                branch = tree
                for row in coord[:-1]:
                    branch = branch.setdefault(row, {})
                branch[coord[-1]] = values
        if not tree:
            return self

        new_json = {}

        def update(nodes, edits):
            updated = None
            for row, change in edits.items():
                node = nodes[row]
                if node.kind == KIND_FOLDER:
                    children = update(node.children, change)
                    if children is node.children:
                        continue
                    replacement = replace(
                        node, children=children,
                        translated_count=sum(child.translated_count for child in children),
                        failed_count=sum(child.failed_count for child in children),
                    )
                elif change is None:
                    # A save disappeared before replay. The scan itself may
                    # also describe an obsolete version of the same path.
                    if node.failed or not node.output_check or node.output_check.still_current():
                        continue
                    replacement = replace(
                        node, output_path=None, output_check=None, output_mtime_ns=0,
                        translated_count=int(bool(node.json_path and not node.requires_output)),
                    )
                else:
                    output_path, json_path, failure = change
                    if polling and node.failed:
                        continue
                    if node.kind == KIND_IMAGE and node.requires_output and failure is None and not clearing and (
                        not output_path
                        or (not verified and not skip_output_check and not valid_output(output_path, text_output=True))
                    ):
                        continue
                    if json_path:
                        if self.json_by_file.get(node.path) != json_path:
                            new_json[node.path] = json_path
                        if node.source_path and self.json_by_file.get(node.source_path) != json_path:
                            new_json[node.source_path] = json_path
                    failed = failure is not None
                    translated = not failed
                    if clearing:
                        translated = bool(node.output_path or (node.json_path and not node.requires_output))
                    check = (checks or {}).get(output_path or json_path)
                    replacement = replace(
                        node, output_path=output_path or node.output_path,
                        output_check=check if output_path else node.output_check,
                        output_mtime_ns=check.output_mtime_ns if check and output_path else node.output_mtime_ns,
                        json_path=json_path or node.json_path,
                        translated_count=int(translated), failed_count=int(failed),
                        failed=failed, failure_message=failure or None,
                    )
                    if replacement == node:
                        continue
                if updated is None:
                    updated = list(nodes)
                updated[row] = replacement
            return tuple(updated) if updated is not None else nodes

        roots = update(self.roots, tree)
        if roots is self.roots and not new_json:
            return self
        result = replace(self, roots=roots, json_by_file=self.json_by_file | new_json if new_json else self.json_by_file)
        object.__setattr__(result, "_node_coords_by_key", index)
        if not new_json:
            object.__setattr__(result, "_unique_json_counts", self._unique_json_counts)
        elif self._unique_json_counts is not None:
            counts = self._unique_json_counts.copy()
            for file_key, new_path in new_json.items():
                old_path = self.json_by_file.get(file_key)
                if old_path:
                    old_key = canonical_path_key(old_path)
                    remaining = counts.get(old_key, 0) - 1
                    if remaining > 0:
                        counts[old_key] = remaining
                    else:
                        counts.pop(old_key, None)
                if new_path:
                    new_key = canonical_path_key(new_path)
                    counts[new_key] = counts.get(new_key, 0) + 1
            object.__setattr__(result, "_unique_json_counts", counts)
        return result

    def with_files_translated(
        self,
        entries: Iterable[tuple[str, Optional[str], Optional[str], CheckedOutput | None]],
        *,
        skip_output_check: bool = False,
    ) -> "FileCatalogSnapshot":
        """Apply a batch of translated-file updates in a single tree and dict pass."""
        changes = []
        checks = {}
        for source_path, output_path, json_path, output_check in entries:
            if not source_path:
                continue
            output = os.path.abspath(output_path) if output_path else None
            metadata = os.path.abspath(json_path) if json_path else None
            changes.append((source_path, (output, metadata, None)))
            if output_check is not None:
                key_path = output or metadata
                if key_path:
                    checks[key_path] = output_check
        if not changes:
            return self
        return self._with_changes(
            changes,
            checks=checks or None,
            skip_output_check=skip_output_check,
        )

    def with_file_translated(
        self, source_path: str, *, json_path: Optional[str] = None, output_path: Optional[str] = None,
        output_check: CheckedOutput | None = None,
    ) -> "FileCatalogSnapshot":
        return self.with_files_translated(((source_path, output_path, json_path, output_check),))

    def with_file_failed(
        self, source_path: str, *, error_message: Optional[str] = None
    ) -> "FileCatalogSnapshot":
        return self.with_failures({source_path: error_message or ""})

    def _direct_node(self, path: str) -> FileCatalogNode | None:
        """Resolve just this spelling, without consulting the disk on the UI thread."""
        key = canonical_path_key(path)
        for coord in self._get_node_coords_by_key().get(key, ()):
            node = self._node_at(coord)
            if canonical_path_key(node.path) == key:
                return node
        return None

    def unchanged_results(
        self, previous: "FileCatalogSnapshot", results: Mapping, versions: Mapping | None = None,
        *, completion_time: Callable[[Any], int] | None = None,
    ) -> dict:
        """Prefer a task version for this exact path. Aliases keep their own identities."""
        retained = {}
        for path, result in results.items():
            node = self._direct_node(path)
            if node is None or node.source_identity is None:
                continue
            if completion_time and node.output_checked_ns >= completion_time(result):
                continue
            key = canonical_path_key(path)
            if versions and key in versions:
                recorded = versions[key]
            else:
                old = previous._direct_node(path)
                recorded = old.source_identity if old else None
            if recorded == node.source_identity:
                retained[path] = result
        return retained

    def with_task_completions(
        self, pages: Mapping[str, CheckedOutput], *, invalidated: Iterable[str] = (),
    ) -> "FileCatalogSnapshot":
        """Replay worker-confirmed updates in one pass over an older in-flight scan."""
        def changes():
            for path in invalidated:
                yield path, None
            for path, item in pages.items():
                yield path, (item.output_path, item.json_path, None)

        return self._with_changes(
            changes(), polling=True,
            checks={item.output_path: item for item in pages.values() if item.output_path},
            verified=True,
        )

    def with_archive_results(self, results: Mapping[str, str | None]) -> "FileCatalogSnapshot":
        return self._with_changes((path, (None, None, failure)) for path, failure in results.items())

    def with_failures(self, failures: Mapping[str, str]) -> "FileCatalogSnapshot":
        return self._with_changes((path, (None, None, message.strip())) for path, message in failures.items())

    def without_failures(self, paths: Iterable[str]) -> "FileCatalogSnapshot":
        return self._with_changes(((path, (None, None, None)) for path in paths), clearing=True)


@dataclass(frozen=True, slots=True)
class CatalogPageUpdate:
    path: str
    json_path: Optional[str]
    output_path: Optional[str]
    output_mtime_ns: int
    output_check: CheckedOutput | None
    output_checked_ns: int
    translated_count: int


@dataclass(frozen=True, slots=True)
class CatalogProgressUpdate:
    generation: int
    pages: tuple[CatalogPageUpdate, ...]


class FileCatalogCancelled(RuntimeError):
    pass


class _CatalogBuilder:
    def __init__(
        self,
        generation: int,
        sources: Iterable[str],
        excluded_folders: Iterable[str],
        excluded_files: Iterable[str],
        cancel_event: Optional[threading.Event],
        *,
        output_folder: Optional[str] = None,
        output_format: Optional[str] = None,
        save_to_source_dir: bool = False,
        workflow_mode: str = "normal",
    ):
        self.generation = generation
        self.sources = self._normalize_unique(sources)
        self.excluded_folder_paths = self._normalize_unique(excluded_folders)
        self.excluded_file_paths = self._normalize_unique(excluded_files)
        self.excluded_folders = {canonical_path_key(path) for path in self.excluded_folder_paths}
        self.excluded_files = {canonical_path_key(path) for path in self.excluded_file_paths}
        self.cancel_event = cancel_event
        self.output_folder = os.path.abspath(output_folder) if output_folder else None
        self.output_format = output_format
        self.save_to_source_dir = bool(save_to_source_dir)
        self.workflow_mode = workflow_mode or "normal"
        self._output_index = (
            OutputDirectoryIndex(snapshot_cache=True)
            if (self.output_folder or self.save_to_source_dir or self.workflow_mode in {"export_original", "export_translation", "translate_json_only"})
            else None
        )
        self.seen_files: set[str] = set()
        self.visited_folders: set[str] = set()
        self._folder_files: dict[str, list[str]] = {}
        self._scanned_folder_meta: dict[str, tuple[bool, bool, int, tuple[int, ...] | None]] = {}
        self._folder_duplicate_stems: dict[str, dict[str, frozenset[str]]] = {}
        self._folder_json_candidates: dict[str, bool] = {}
        self._folder_meta_versions: dict[str, tuple[int, ...] | None] = {}
        self._json_dir_cache: dict[str, dict[str, Any]] = {}
        self._skipped_json_folders: dict[str, str] = {}
        self._skipped_work_folders: dict[str, str] = {}
        self._work_subdir_missing: dict[tuple[str, str], int | None] = {}
        self._excluded_folder_cache: dict[str, bool] = {}
        self._image_entries: list[tuple[str, str, Optional[str]]] = []
        self.files: list[str] = []
        self.image_files: list[str] = []
        self.editor_files: list[str] = []
        self._seen_editor_files: set[str] = set()
        self.file_to_folder: dict[str, Optional[str]] = {}
        self.source_by_file: dict[str, str] = {}
        self.json_by_file: dict[str, str] = {}
        self.warnings: list[str] = []
        self._translation_maps: dict[str, dict[str, str]] = {}
        self._json_index = OutputFileIndex(snapshot_cache=True)

    @staticmethod
    def _normalize_unique(paths: Iterable[str]) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[str] = set()
        for path in paths:
            if not path:
                continue
            normalized = os.path.abspath(path)
            key = os.path.normcase(normalized)
            if key in seen:
                continue
            seen.add(key)
            result.append(normalized)
        return tuple(result)

    def _check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise FileCatalogCancelled()

    @staticmethod
    def _has_ancestor(path_key: str, candidates: set[str]) -> bool:
        if not candidates:
            return False
        current = os.path.dirname(path_key)
        while current and current != os.path.dirname(current):
            if current in candidates:
                return True
            current = os.path.dirname(current)
        return current in candidates

    def _is_excluded_folder(self, path: str, *, key: str | None = None) -> bool:
        if not self.excluded_folders:
            return False
        folder_key = key if key is not None else canonical_path_key(path)
        cached = self._excluded_folder_cache.get(folder_key)
        if cached is not None:
            return cached
        excluded = folder_key in self.excluded_folders or self._has_ancestor(folder_key, self.excluded_folders)
        self._excluded_folder_cache[folder_key] = excluded
        return excluded

    def _root_sources(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        folders: list[str] = []
        files: list[str] = []
        for path in self.sources:
            self._check_cancelled()
            if os.path.isdir(path):
                folders.append(path)
            elif os.path.isfile(path):
                files.append(path)
            else:
                self.warnings.append(f"路径不存在，已跳过: {path}")

        folder_keys = {os.path.normcase(path) for path in folders}
        folders = [
            path for path in folders
            if not self._has_ancestor(os.path.normcase(path), folder_keys)
            and not self._is_excluded_folder(path, key=os.path.normcase(path))
        ]
        files = [
            path for path in files
            if not self._has_ancestor(os.path.normcase(path), folder_keys)
            and os.path.normcase(path) not in self.excluded_files
            and not self._is_excluded_folder(os.path.dirname(path))
        ]
        return tuple(sorted(folders, key=natural_sort_key)), tuple(sorted(files, key=natural_sort_key))

    def _make_snapshot(
        self,
        roots: tuple[FileCatalogNode, ...],
        *,
        json_by_file: dict[str, str],
        output_verified: bool,
    ) -> FileCatalogSnapshot:
        snapshot = FileCatalogSnapshot(
            generation=self.generation,
            sources=self.sources,
            roots=roots,
            files=tuple(self.files),
            image_files=tuple(self.image_files),
            editor_files=tuple(self.editor_files),
            file_to_folder=self.file_to_folder,
            source_by_file=self.source_by_file,
            json_by_file=json_by_file,
            excluded_folders=self.excluded_folder_paths,
            excluded_files=self.excluded_file_paths,
            warnings=tuple(self.warnings),
            output_verified=output_verified,
        )
        if self.cancel_event is not None:
            # Build the page index in the catalog worker, before the first live GUI update.
            self._check_cancelled()
            snapshot._get_node_coords_by_key()
        return snapshot

    def build(
        self,
        on_folders: Callable[[tuple[FileCatalogNode, ...]], None] | None = None,
        on_preliminary: Callable[[FileCatalogSnapshot], None] | None = None,
        on_progress: Callable[[CatalogProgressUpdate], None] | None = None,
    ) -> FileCatalogSnapshot:
        directories: list[FileCatalogNode] = []
        folders, standalone_files = self._root_sources()
        if self._output_index:
            self._output_index.layout = OutputLayout(folders, standalone_files)
        for folder in folders:
            node = self._scan_folder(folder, folder)
            if node is not None:
                directories.append(node)
        # Do not wait for per-page metadata or output verification to show the tree.
        if on_folders and any(folder.children for folder in directories):
            self._check_cancelled()
            on_folders(tuple(directories))

        roots = [self._populate_folder_structure(folder) for folder in directories]
        for file_path in standalone_files:
            node = self._scan_file_structure(file_path, None)
            if node is not None:
                roots.append(node)
        roots.sort(key=lambda node: natural_sort_key(node.path))
        structure_roots = tuple(roots)

        needs_output = bool(self._output_index is not None and self._image_entries)
        if not needs_output:
            unique_dirs = dict.fromkeys(os.path.dirname(src) for _, src, _ in self._image_entries)
            needs_json = any(
                self._folder_has_json_candidates(folder_dir, revalidate=True, force_scan=True)
                for folder_dir in unique_dirs
            )
            if not needs_json:
                return self._make_snapshot(structure_roots, json_by_file={}, output_verified=True)

        if on_preliminary is not None:
            self._check_cancelled()
            on_preliminary(
                self._make_snapshot(structure_roots, json_by_file={}, output_verified=False)
            )

        verified_roots = self._verify_outputs_and_metadata(structure_roots, on_progress=on_progress)
        return self._make_snapshot(verified_roots, json_by_file=self.json_by_file, output_verified=True)

    def _scan_folder(self, folder_path: str, source_root: str) -> Optional[FileCatalogNode]:
        self._check_cancelled()
        normalized = os.path.abspath(folder_path)
        folder_key = os.path.normcase(normalized)
        if folder_key in self.visited_folders or self._is_excluded_folder(normalized, key=folder_key):
            return None
        self.visited_folders.add(folder_key)

        directories: list[str] = []
        files: list[str] = []
        seen_image_stems: dict[str, set[str]] = {}
        duplicate_image_stems: dict[str, set[str]] = {}
        has_work_dir = False
        has_legacy_json = False
        has_translation_map = False
        scan_complete = True
        folder_scanned_ns = time.perf_counter_ns()
        folder_version: tuple[int, ...] | None = None
        mtime_ns = 0
        try:
            folder_stat = os.stat(normalized)
            mtime_ns = folder_stat.st_mtime_ns
            folder_version = file_version(folder_stat)
        except OSError:
            pass
        try:
            with os.scandir(normalized) as entries:
                for entry in entries:
                    self._check_cancelled()
                    name = entry.name
                    if name == "manga_translator_work" or (
                        os.name == "nt" and name.lower() == "manga_translator_work"
                    ):
                        has_work_dir = True
                        continue
                    name_lower = name.lower()
                    if name_lower == "translation_map.json":
                        has_translation_map = True
                    elif name_lower.endswith("_translations.json"):
                        has_legacy_json = True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            stem, extension = os.path.splitext(name)
                            ext_lower = extension.lower()
                            if ext_lower in SUPPORTED_LIST_EXTENSIONS:
                                files.append(entry.path)
                                if ext_lower in SUPPORTED_IMAGE_EXTENSIONS:
                                    stem_bucket = filename_bucket(stem)
                                    prior_stems = seen_image_stems.setdefault(stem_bucket, set())
                                    for prior in prior_stems:
                                        try:
                                            if stem == prior or os.path.samefile(
                                                entry.path, os.path.join(normalized, prior + extension)
                                            ):
                                                duplicate_image_stems.setdefault(stem_bucket, set()).update(
                                                    (stem, prior)
                                                )
                                        except OSError:
                                            continue
                                    prior_stems.add(stem)
                    except OSError as exc:
                        self.warnings.append(f"无法读取目录项 {entry.path}: {exc}")
        except OSError as exc:
            scan_complete = False
            self.warnings.append(f"无法扫描目录 {normalized}: {exc}")

        if scan_complete:
            self._scanned_folder_meta[folder_key] = (
                has_work_dir,
                has_legacy_json,
                folder_scanned_ns,
                folder_version,
            )
            self._folder_duplicate_stems[folder_key] = {
                bucket: frozenset(names) for bucket, names in duplicate_image_stems.items()
            }
            if not has_translation_map:
                self._translation_maps[folder_key] = {}

        self._folder_files[normalized] = files
        children: list[FileCatalogNode] = []
        for directory in sorted(directories, key=natural_sort_key):
            node = self._scan_folder(directory, source_root)
            if node is not None:
                children.append(node)

        return FileCatalogNode(
            path=normalized,
            kind=KIND_FOLDER,
            children=tuple(children),
            source_root=source_root,
            mtime_ns=mtime_ns,
        )

    def _populate_folder_structure(self, folder: FileCatalogNode) -> FileCatalogNode:
        self._check_cancelled()
        files = self._folder_files.pop(folder.path)
        if self._output_index:
            if self.excluded_files:
                self._output_index.layout.register_files(
                    p for p in files if os.path.normcase(p) not in self.excluded_files
                )
            else:
                self._output_index.layout.register_files(files)
        children = [self._populate_folder_structure(child) for child in folder.children]
        for file_path in sorted(files, key=natural_sort_key):
            node = self._scan_file_structure(
                file_path, folder.source_root, already_normalized=True, parent_dir=folder.path,
            )
            if node is not None:
                children.append(node)
        return replace(
            folder,
            children=tuple(children),
            file_count=sum(child.file_count for child in children),
            translated_count=sum(child.translated_count for child in children),
            failed_count=sum(child.failed_count for child in children),
        )

    def _scan_file_structure(
        self,
        file_path: str,
        source_root: Optional[str],
        *,
        already_normalized: bool = False,
        parent_dir: Optional[str] = None,
    ) -> Optional[FileCatalogNode]:
        self._check_cancelled()
        normalized = file_path if already_normalized else os.path.abspath(file_path)
        file_key = os.path.normcase(normalized)
        extension = os.path.splitext(normalized)[1].lower()
        if (
            extension not in SUPPORTED_LIST_EXTENSIONS
            or file_key in self.seen_files
            or (self.excluded_files and file_key in self.excluded_files)
            or (parent_dir is None and self._is_excluded_folder(os.path.dirname(normalized)))
        ):
            return None
        self.seen_files.add(file_key)

        try:
            stat = os.stat(normalized)  # Version the page actually read, including explicit symlink targets.
            mtime_ns, size = stat.st_mtime_ns, stat.st_size
        except OSError as exc:
            self.warnings.append(f"无法读取文件 {normalized}: {exc}")
            return None

        kind = KIND_ARCHIVE if extension in SUPPORTED_ARCHIVE_EXTENSIONS else KIND_IMAGE
        source_path: Optional[str] = None
        if kind == KIND_IMAGE:
            source_path = self._resolve_source_path(normalized, file_key=file_key, parent_dir=parent_dir)
            self.image_files.append(normalized)
            editor_key = file_key if source_path == normalized else os.path.normcase(source_path)
            if editor_key not in self._seen_editor_files:
                self._seen_editor_files.add(editor_key)
                self.editor_files.append(source_path)
            self.source_by_file[normalized] = source_path
            self._image_entries.append((normalized, source_path, source_root))

        self.files.append(normalized)
        self.file_to_folder[normalized] = source_root
        return FileCatalogNode(
            path=normalized,
            kind=kind,
            file_count=1,
            source_path=source_path,
            json_path=None,
            source_root=source_root,
            mtime_ns=mtime_ns,
            size=size,
            output_path=None,
            output_mtime_ns=0,
            output_check=None,
            requires_output=kind == KIND_IMAGE and self.workflow_mode in _WORKFLOW_WORK_SUBDIRS,
            source_identity=file_version(stat),
            output_checked_ns=0,
            translated_count=0,
        )

    def _ordered_verification_entries(
        self, roots: tuple[FileCatalogNode, ...],
    ) -> list[tuple[str, str, Optional[str], Optional[str]]]:
        """Order verification in exact UI display order so top folders finish and paint first."""
        by_path = {
            normalized: (normalized, source_path, source_root)
            for normalized, source_path, source_root in self._image_entries
        }
        ordered: list[tuple[str, str, Optional[str], Optional[str]]] = []

        def collect(node: FileCatalogNode, top_root: Optional[str]) -> None:
            if node.kind == KIND_IMAGE:
                entry = by_path.get(node.path)
                if entry is not None:
                    ordered.append((*entry, top_root))
            elif node.kind == KIND_FOLDER:
                for child in node.children:
                    collect(child, top_root)

        for root in roots:
            collect(root, root.path if root.kind == KIND_FOLDER else None)
        return ordered

    def _verify_outputs_and_metadata(
        self,
        roots: tuple[FileCatalogNode, ...],
        *,
        on_progress: Callable[[CatalogProgressUpdate], None] | None = None,
    ) -> tuple[FileCatalogNode, ...]:
        verified_by_path: dict[str, tuple[Optional[str], Optional[str], int, CheckedOutput | None, int, int]] = {}
        work_subdir = _WORKFLOW_WORK_SUBDIRS.get(self.workflow_mode)
        is_image_workflow = work_subdir is None
        ordered_entries = self._ordered_verification_entries(roots)
        pending_updates: list[CatalogPageUpdate] = []
        last_emit = time.monotonic()

        def flush_progress(*, force: bool = False) -> None:
            nonlocal last_emit
            if on_progress is None or not pending_updates:
                return
            now = time.monotonic()
            if not force and (now - last_emit) < _PROGRESS_EMIT_INTERVAL_SEC:
                return
            self._check_cancelled()
            batch = tuple(pending_updates)
            pending_updates.clear()
            last_emit = now
            on_progress(CatalogProgressUpdate(generation=self.generation, pages=batch))

        total_entries = len(ordered_entries)
        for offset in range(0, total_entries, _VERIFY_CHUNK_SIZE):
            self._check_cancelled()
            chunk = ordered_entries[offset : offset + _VERIFY_CHUNK_SIZE]

            # Re-verify negative per-folder JSON and work-subdir caches before verifying each chunk
            # so artifacts published after the preliminary snapshot are not missed.
            self._invalidate_negative_caches()

            chunk_len = len(chunk)
            for idx, (normalized, source_path, source_root, top_root) in enumerate(chunk):
                self._check_cancelled()
                json_path = self._find_json_path(source_path)
                output_path: Optional[str] = None
                output_mtime_ns = 0
                output_checked_ns = 0
                output: CheckedOutput | None = None
                if self._output_index is not None:
                    missing_ns = (
                        self._work_subdir_missing_ns(normalized, work_subdir)
                        if work_subdir is not None
                        else None
                    )
                    if missing_ns is not None:
                        output_checked_ns = missing_ns
                    else:
                        # A scan can straddle many completions. Compare each page with
                        # the time this worker actually started its output check.
                        output_checked_ns = time.perf_counter_ns()
                        output = self._output_index.checked_output(
                            normalized,
                            checked_ns=output_checked_ns,
                            source_root=source_root,
                            output_folder=self.output_folder,
                            output_format=self.output_format,
                            save_to_source_dir=self.save_to_source_dir,
                            workflow_mode=self.workflow_mode,
                            fast_image_check=is_image_workflow,
                        )
                        if output:
                            output_path = output.output_path
                            output_mtime_ns = output.output_mtime_ns
                        elif self._output_index.last_checked_ns is not None:
                            output_checked_ns = min(output_checked_ns, self._output_index.last_checked_ns)
                # Project JSON is editor metadata, not proof of a completed TXT export.
                if work_subdir is not None:
                    translated_count = int(bool(output_path))
                else:
                    translated_count = int(bool(json_path or output_path))
                if json_path:
                    self.json_by_file[normalized] = json_path
                    self.json_by_file.setdefault(source_path, json_path)
                verified_by_path[normalized] = (
                    json_path,
                    output_path,
                    output_mtime_ns,
                    output,
                    output_checked_ns,
                    translated_count,
                )
                if on_progress is not None:
                    pending_updates.append(
                        CatalogPageUpdate(
                            path=normalized,
                            json_path=json_path,
                            output_path=output_path,
                            output_mtime_ns=output_mtime_ns,
                            output_check=output,
                            output_checked_ns=output_checked_ns,
                            translated_count=translated_count,
                        )
                    )
                    global_next = offset + idx + 1
                    next_entry = (
                        chunk[idx + 1]
                        if idx + 1 < chunk_len
                        else (ordered_entries[global_next] if global_next < total_entries else None)
                    )
                    root_changed = next_entry is None or next_entry[3] != top_root
                    dir_changed = next_entry is None or os.path.dirname(next_entry[0]) != os.path.dirname(normalized)
                    if root_changed:
                        flush_progress(force=True)
                    elif dir_changed or len(pending_updates) >= _PROGRESS_EMIT_BATCH_SIZE:
                        flush_progress(force=False)

        # Backfill any folder where earlier chunks skipped JSON lookups: either it already turned
        # positive during a later chunk, or one final supplementary scandir catches coarse-mtime
        # same-tick legacy sidecars without O(N^2) re-enumeration across chunks.
        backfill_updates: list[CatalogPageUpdate] = []
        if self._skipped_json_folders:
            backfill_json_folders: set[str] = set()
            for folder_key, folder_path in list(self._skipped_json_folders.items()):
                self._check_cancelled()
                if self._folder_json_candidates.get(folder_key) or self._folder_has_json_candidates(
                    folder_path, revalidate=True, force_scan=True,
                ):
                    backfill_json_folders.add(folder_key)
            if backfill_json_folders:
                for folder_key in backfill_json_folders:
                    self._json_dir_cache.pop(folder_key, None)
                for normalized, source_path, _source_root in self._image_entries:
                    self._check_cancelled()
                    if canonical_path_key(os.path.dirname(source_path)) not in backfill_json_folders:
                        continue
                    prev = verified_by_path.get(normalized)
                    if prev is None or prev[0] is not None:
                        continue
                    json_path = self._find_json_path(source_path)
                    if not json_path:
                        continue
                    self.json_by_file[normalized] = json_path
                    self.json_by_file.setdefault(source_path, json_path)
                    _, output_path, output_mtime_ns, output, output_checked_ns, translated_count = prev
                    if work_subdir is None:
                        translated_count = 1
                    verified_by_path[normalized] = (
                        json_path,
                        output_path,
                        output_mtime_ns,
                        output,
                        output_checked_ns,
                        translated_count,
                    )
                    if on_progress is not None:
                        backfill_updates.append(
                            CatalogPageUpdate(
                                path=normalized,
                                json_path=json_path,
                                output_path=output_path,
                                output_mtime_ns=output_mtime_ns,
                                output_check=output,
                                output_checked_ns=output_checked_ns,
                                translated_count=translated_count,
                            )
                        )

        if work_subdir is not None and self._output_index is not None and self._skipped_work_folders:
            backfill_work_folders: set[str] = set()
            for folder_key, source_dir in list(self._skipped_work_folders.items()):
                self._check_cancelled()
                cache_key = (folder_key, work_subdir)
                if cache_key in self._work_subdir_missing and self._work_subdir_missing[cache_key] is None:
                    backfill_work_folders.add(folder_key)
                    continue
                try:
                    os.stat(os.path.join(source_dir, "manga_translator_work", work_subdir))
                    self._work_subdir_missing[cache_key] = None
                    backfill_work_folders.add(folder_key)
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError:
                    self._work_subdir_missing[cache_key] = None
                    backfill_work_folders.add(folder_key)
            if backfill_work_folders:
                for normalized, _source_path, source_root in self._image_entries:
                    self._check_cancelled()
                    src_dir = self._work_source_dir(normalized)
                    if canonical_path_key(src_dir) not in backfill_work_folders:
                        continue
                    prev = verified_by_path.get(normalized)
                    if prev is None or prev[1] is not None:
                        continue
                    output_checked_ns = time.perf_counter_ns()
                    output = self._output_index.checked_output(
                        normalized,
                        checked_ns=output_checked_ns,
                        source_root=source_root,
                        output_folder=self.output_folder,
                        output_format=self.output_format,
                        save_to_source_dir=self.save_to_source_dir,
                        workflow_mode=self.workflow_mode,
                    )
                    if output:
                        json_path, _, _, _, _, _ = prev
                        verified_by_path[normalized] = (
                            json_path,
                            output.output_path,
                            output.output_mtime_ns,
                            output,
                            output_checked_ns,
                            1,
                        )
                        if on_progress is not None:
                            backfill_updates.append(
                                CatalogPageUpdate(
                                    path=normalized,
                                    json_path=json_path,
                                    output_path=output.output_path,
                                    output_mtime_ns=output.output_mtime_ns,
                                    output_check=output,
                                    output_checked_ns=output_checked_ns,
                                    translated_count=1,
                                )
                            )

        if backfill_updates and on_progress is not None:
            pending_updates.extend(backfill_updates)
            flush_progress(force=True)

        def apply_verified(node: FileCatalogNode) -> FileCatalogNode:
            if node.kind == KIND_FOLDER:
                children = tuple(apply_verified(child) for child in node.children)
                return replace(
                    node,
                    children=children,
                    translated_count=sum(child.translated_count for child in children),
                )
            if node.kind == KIND_IMAGE:
                update = verified_by_path.get(node.path)
                if update is not None:
                    json_path, output_path, output_mtime_ns, output_check, output_checked_ns, translated_count = update
                    return replace(
                        node,
                        json_path=json_path,
                        output_path=output_path,
                        output_mtime_ns=output_mtime_ns,
                        output_check=output_check,
                        output_checked_ns=output_checked_ns,
                        translated_count=translated_count,
                    )
            return node

        return tuple(apply_verified(root) for root in roots)

    def _invalidate_negative_caches(self) -> None:
        self._folder_json_candidates = {
            key: value for key, value in self._folder_json_candidates.items() if value
        }
        self._work_subdir_missing = {
            key: value for key, value in self._work_subdir_missing.items() if value is None
        }
        # Refresh directory-level JSON indices whose directory versions changed mid-scan.
        for folder_key, info in list(self._json_dir_cache.items()):
            stale = False
            for dir_field, ver_field in (
                ("json_dir", "json_dir_version"),
                ("by_fn_dir", "by_fn_version"),
                ("folder_path", "folder_version"),
            ):
                target_dir = info.get(dir_field)
                prev_ver = info.get(ver_field)
                if target_dir is None or prev_ver is None:
                    continue
                try:
                    if file_version(os.stat(target_dir)) != prev_ver:
                        stale = True
                        break
                except OSError:
                    stale = True
                    break
            if stale:
                self._json_dir_cache.pop(folder_key, None)

    def _scan_work_json_dir(self, folder_path: str) -> bool:
        json_dir = os.path.join(folder_path, "manga_translator_work", "json")
        has_json = False
        has_by_filename = False
        try:
            with os.scandir(json_dir) as entries:
                for entry in entries:
                    name_lower = entry.name.lower()
                    if name_lower.endswith("_translations.json"):
                        has_json = True
                        break
                    if name_lower == "by_filename":
                        has_by_filename = True
        except (FileNotFoundError, NotADirectoryError):
            has_json = False
        except OSError:
            has_json = True

        if not has_json and has_by_filename:
            try:
                with os.scandir(os.path.join(json_dir, "by_filename")) as entries:
                    for entry in entries:
                        if entry.name.lower().endswith("_translations.json"):
                            has_json = True
                            break
            except (FileNotFoundError, NotADirectoryError):
                has_json = False
            except OSError:
                has_json = True
        return has_json

    def _scan_folder_for_json_entries(self, folder_path: str, folder_key: str) -> tuple[bool, bool]:
        try:
            self._folder_meta_versions[folder_key] = file_version(os.stat(folder_path))
        except OSError:
            self._folder_meta_versions[folder_key] = None
        has_work_dir = False
        found_legacy = False
        try:
            with os.scandir(folder_path) as entries:
                for entry in entries:
                    name = entry.name
                    if name == "manga_translator_work" or (
                        os.name == "nt" and name.lower() == "manga_translator_work"
                    ):
                        has_work_dir = True
                    elif name.lower().endswith("_translations.json"):
                        found_legacy = True
                        break
        except OSError:
            found_legacy = True
        return has_work_dir, found_legacy

    def _folder_has_json_candidates(
        self, folder_path: str, *, revalidate: bool = False, force_scan: bool = False,
    ) -> bool:
        if not force_scan:
            cached = self._folder_json_candidates.get(folder_path)
            if cached is not None:
                return cached
        folder_key = canonical_path_key(folder_path)
        if not force_scan:
            cached = self._folder_json_candidates.get(folder_key)
            if cached is not None:
                self._folder_json_candidates[folder_path] = cached
                return cached
        meta = self._scanned_folder_meta.get(folder_key)
        if meta is None:
            # Folder was not enumerated by _scan_folder (e.g. standalone file or mapped target).
            self._folder_json_candidates[folder_key] = True
            self._folder_json_candidates[folder_path] = True
            return True
        has_work_dir, has_legacy_json, _, scanned_version = meta
        if has_legacy_json:
            self._folder_json_candidates[folder_key] = True
            self._folder_json_candidates[folder_path] = True
            return True

        def record(result: bool) -> bool:
            self._folder_json_candidates[folder_key] = result
            self._folder_json_candidates[folder_path] = result
            if not result:
                self._skipped_json_folders[folder_key] = folder_path
            return result

        if not revalidate:
            if not has_work_dir:
                return record(False)
            return record(self._scan_work_json_dir(folder_path))

        # O(1) check for a newly created manga_translator_work directory (coarse-mtime proof).
        if not has_work_dir:
            work_dir = os.path.join(folder_path, "manga_translator_work")
            try:
                os.stat(work_dir)
                has_work_dir = True
            except (FileNotFoundError, NotADirectoryError):
                has_work_dir = False
            except OSError:
                return record(True)

        if has_work_dir and self._scan_work_json_dir(folder_path):
            return record(True)

        # Also check for newly added root-level legacy *_translations.json regardless of
        # whether manga_translator_work already existed. Re-enumerate only when the folder
        # metadata changed or during the single final supplementary sweep (force_scan=True).
        need_dir_scan = force_scan
        if not need_dir_scan:
            last_version = self._folder_meta_versions.get(folder_key, scanned_version)
            if last_version is None:
                need_dir_scan = True
            else:
                try:
                    current_version = file_version(os.stat(folder_path))
                    need_dir_scan = current_version != last_version
                except OSError:
                    need_dir_scan = True

        if need_dir_scan:
            scandir_work, found_legacy = self._scan_folder_for_json_entries(folder_path, folder_key)
            if found_legacy:
                return record(True)
            if scandir_work and not has_work_dir and self._scan_work_json_dir(folder_path):
                return record(True)

        return record(False)

    @staticmethod
    def _work_source_dir(normalized_image: str) -> str:
        parent = os.path.dirname(normalized_image)
        parent_name = os.path.basename(parent)
        if parent_name == "editor_base" or parent_name == "manga_translator_work":
            return os.path.dirname(resolve_original_image_path(normalized_image))
        return parent

    def _work_subdir_missing_ns(self, normalized_image: str, subdir: str) -> int | None:
        source_dir = self._work_source_dir(normalized_image)
        folder_key = canonical_path_key(source_dir)
        cache_key = (folder_key, subdir)
        if cache_key in self._work_subdir_missing:
            return self._work_subdir_missing[cache_key]
        checked_ns = time.perf_counter_ns()
        try:
            os.stat(os.path.join(source_dir, "manga_translator_work", subdir))
        except (FileNotFoundError, NotADirectoryError):
            self._work_subdir_missing[cache_key] = checked_ns
            self._skipped_work_folders[folder_key] = source_dir
            return checked_ns
        except OSError:
            pass
        self._work_subdir_missing[cache_key] = None
        return None

    def _load_translation_map(self, folder_path: str) -> dict[str, str]:
        folder_key = canonical_path_key(folder_path)
        cached = self._translation_maps.get(folder_key)
        if cached is not None:
            return cached

        result: dict[str, str] = {}
        map_path = os.path.join(folder_path, "translation_map.json")
        if os.path.isfile(map_path):
            try:
                with open(map_path, "r", encoding="utf-8") as handle:
                    raw_map = json.load(handle)
                if isinstance(raw_map, dict):
                    for translated, source in raw_map.items():
                        if isinstance(translated, str) and isinstance(source, str):
                            result[canonical_path_key(translated)] = os.path.abspath(source)
            except (OSError, ValueError) as exc:
                self.warnings.append(f"无法读取 translation_map.json {map_path}: {exc}")
        self._translation_maps[folder_key] = result
        return result

    def _resolve_source_path(
        self,
        image_path: str,
        *,
        file_key: str | None = None,
        parent_dir: str | None = None,
    ) -> str:
        parent = parent_dir if parent_dir is not None else os.path.dirname(image_path)
        tmap = self._load_translation_map(parent)
        if tmap:
            key = file_key if file_key is not None else canonical_path_key(image_path)
            mapped = tmap.get(key)
            if mapped and os.path.isfile(mapped):
                return mapped
        parent_name = os.path.basename(parent)
        if parent_name != "editor_base" and parent_name != "manga_translator_work":
            return image_path
        return os.path.abspath(resolve_original_image_path(image_path))

    @staticmethod
    def _scan_json_subdir(
        directory: str,
    ) -> tuple[dict[str, list[tuple[str, str, tuple[int, ...] | None, bool]]], set[str], bool, bool, tuple[int, ...] | None, bool]:
        """Enumerate non-empty *_translations.json and *.mt-pending entries in one scandir pass."""
        files: dict[str, list[tuple[str, str, tuple[int, ...] | None, bool]]] = {}
        pending: set[str] = set()
        has_by_filename = False
        has_symlinks = False
        dir_ver: tuple[int, ...] | None = None
        try:
            dir_ver = file_version(os.stat(directory))
        except (FileNotFoundError, NotADirectoryError):
            return files, pending, False, False, None, True
        except OSError:
            return files, pending, False, True, None, False
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    name_lower = name.lower()
                    if name_lower == "by_filename":
                        has_by_filename = True
                        continue
                    try:
                        is_link = entry.is_symlink()
                    except OSError:
                        return files, pending, has_by_filename, True, dir_ver, False
                    if is_link:
                        has_symlinks = True
                    if name_lower.endswith(".mt-pending"):
                        pending.add(filename_bucket(name))
                        continue
                    if not name_lower.endswith("_translations.json"):
                        continue
                    try:
                        info = os.stat(entry.path) if is_link else entry.stat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return files, pending, has_by_filename, True, dir_ver, False
                    if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                        ver = file_version(info) if (info.st_ino or os.name != "nt") else None
                        files.setdefault(filename_bucket(name), []).append((name, entry.path, ver, is_link))
        except (FileNotFoundError, NotADirectoryError):
            return files, pending, False, False, None, True
        except OSError:
            return files, pending, has_by_filename, True, dir_ver, False
        return files, pending, has_by_filename, has_symlinks, dir_ver, True

    @staticmethod
    def _select_indexed_json(
        entries: list[tuple[str, str, tuple[int, ...] | None, bool]] | None,
        directory: str,
        target_name: str,
    ) -> tuple[str, tuple[int, ...] | None, bool] | None:
        if not entries:
            return None
        for entry_name, entry_path, ver, is_link in entries:
            if entry_name == target_name:
                return entry_path, ver, is_link
        if os.name == "nt" and len(entries) == 1:
            _, entry_path, ver, is_link = entries[0]
            return entry_path, ver, is_link
        expected = os.path.join(directory, target_name)
        for _entry_name, entry_path, ver, is_link in entries:
            try:
                if os.path.samefile(entry_path, expected):
                    return entry_path, ver, is_link
            except OSError:
                continue
        return None

    def _get_json_dir_index(self, folder_path: str) -> dict[str, Any] | None:
        folder_key = canonical_path_key(folder_path)
        cached = self._json_dir_cache.get(folder_key)
        if cached is not None:
            return cached if cached.get("ok") else None

        json_dir = os.path.join(folder_path, "manga_translator_work", "json")
        std_files, std_pending, has_by_fn, std_links, json_ver, ok = self._scan_json_subdir(json_dir)
        if not ok:
            self._json_dir_cache[folder_key] = {"ok": False}
            return None

        by_fn_dir: str | None = None
        by_fn_ver: tuple[int, ...] | None = None
        distinct_files: dict[str, list[tuple[str, str, tuple[int, ...] | None, bool]]] = {}
        distinct_pending: set[str] = set()
        distinct_links = False
        if has_by_fn:
            by_fn_dir = os.path.join(json_dir, "by_filename")
            distinct_files, distinct_pending, _, distinct_links, by_fn_ver, ok_fn = self._scan_json_subdir(by_fn_dir)
            if not ok_fn:
                self._json_dir_cache[folder_key] = {"ok": False}
                return None

        legacy_files: dict[str, list[tuple[str, str, tuple[int, ...] | None, bool]]] = {}
        legacy_pending: set[str] = set()
        legacy_links = False
        folder_ver: tuple[int, ...] | None = None
        meta = self._scanned_folder_meta.get(folder_key)
        try:
            folder_ver = file_version(os.stat(folder_path))
        except OSError:
            folder_ver = None
        need_legacy_scan = (
            meta is None
            or bool(meta[1])
            or bool(self._folder_meta_versions.get(folder_key))
            or folder_ver != meta[3]
        )
        if need_legacy_scan:
            legacy_files, legacy_pending, _, legacy_links, folder_ver, ok_leg = self._scan_json_subdir(folder_path)
            if not ok_leg:
                self._json_dir_cache[folder_key] = {"ok": False}
                return None

        index = {
            "ok": True,
            "folder_path": folder_path,
            "folder_version": folder_ver,
            "json_dir": json_dir,
            "json_dir_version": json_ver,
            "by_fn_dir": by_fn_dir,
            "by_fn_version": by_fn_ver,
            "std_files": std_files,
            "std_pending": std_pending,
            "std_links": std_links,
            "distinct_files": distinct_files,
            "distinct_pending": distinct_pending,
            "distinct_links": distinct_links,
            "legacy_files": legacy_files,
            "legacy_pending": legacy_pending,
            "legacy_links": legacy_links,
        }
        self._json_dir_cache[folder_key] = index
        return index

    def _is_shared_stem_in_folder(self, source: str, folder_key: str) -> bool:
        dup_stems = self._folder_duplicate_stems.get(folder_key)
        if dup_stems is not None:
            folder, name = os.path.split(source)
            stem, ext = os.path.splitext(name)
            aliases = dup_stems.get(filename_bucket(stem))
            if not aliases:
                return False
            for spelling in aliases:
                try:
                    if stem == spelling or os.path.samefile(
                        source, os.path.join(folder, spelling + ext)
                    ):
                        return True
                except OSError:
                    continue
            return False
        return _shared_stem(source)

    def _find_json_path_indexed(self, source_path: str) -> Optional[str]:
        parent = os.path.dirname(source_path)
        parent_name = os.path.basename(parent)
        source = (
            resolve_original_image_path(source_path)
            if parent_name in {"editor_base", "manga_translator_work"}
            else source_path
        )
        folder, filename = os.path.split(source)
        index = self._get_json_dir_index(folder)
        if index is None:
            return self._find_json_path_fallback(source_path)

        stem = os.path.splitext(filename)[0]
        std_name = f"{stem}_translations.json"
        distinct_name = f"{filename}_translations.json"
        std_bucket = filename_bucket(std_name)
        distinct_bucket = filename_bucket(distinct_name)

        by_fn_dir = index["by_fn_dir"]
        distinct_pending_bucket = filename_bucket(distinct_name + ".mt-pending")

        def _has_distinct_pending() -> bool:
            if not by_fn_dir:
                return False
            if distinct_pending_bucket in index["distinct_pending"]:
                return True
            if index["distinct_links"]:
                return os.path.lexists(pending_project_path(os.path.join(by_fn_dir, distinct_name)))
            return False

        distinct_entry = (
            self._select_indexed_json(index["distinct_files"].get(distinct_bucket), by_fn_dir, distinct_name)
            if by_fn_dir
            else None
        )
        if distinct_entry is not None:
            d_path, _, d_link = distinct_entry
            if (d_link or index["distinct_links"]) and os.path.lexists(pending_project_path(d_path)):
                return None
            if distinct_pending_bucket in index["distinct_pending"]:
                return None
            return d_path

        folder_key = canonical_path_key(folder)
        std_pending_bucket = filename_bucket(std_name + ".mt-pending")
        std_entry = self._select_indexed_json(index["std_files"].get(std_bucket), index["json_dir"], std_name)
        if std_entry is not None:
            s_path, s_ver, s_link = std_entry
            owner = _project_owner(source, s_path, version=s_ver)
            owns_standard = owner is True or (
                owner is None and not self._is_shared_stem_in_folder(source, folder_key)
            )
            if owns_standard:
                if (s_link or index["std_links"]) and os.path.lexists(pending_project_path(s_path)):
                    return None
                if std_pending_bucket in index["std_pending"]:
                    return None
                return s_path
            # Standard project belongs to another page (or is ambiguous across shared stems);
            # this page resolves its current project to by_filename, so block only on a
            # by_filename pending checkpoint and otherwise continue checking the legacy sidecar.
            if _has_distinct_pending():
                return None
        else:
            # Even when the standard project JSON does not exist, a pending checkpoint for
            # this page's active sidecar must still block falling back to an older legacy JSON.
            if self._is_shared_stem_in_folder(source, folder_key):
                if _has_distinct_pending():
                    return None
            else:
                if std_pending_bucket in index["std_pending"]:
                    return None
                if index["std_links"]:
                    std_path = os.path.join(index["json_dir"], std_name)
                    if os.path.lexists(pending_project_path(std_path)):
                        return None

        legacy_entry = self._select_indexed_json(index["legacy_files"].get(std_bucket), folder, std_name)
        if legacy_entry is None:
            return None
        l_path, l_ver, l_link = legacy_entry
        if (l_link or index["legacy_links"]) and os.path.lexists(pending_project_path(l_path)):
            return None
        if std_pending_bucket in index["legacy_pending"]:
            return None
        owner = _project_owner(source, l_path, version=l_ver)
        if owner is True:
            return l_path
        if owner is None and not self._is_shared_stem_in_folder(source, canonical_path_key(folder)):
            return l_path
        return None

    def _find_json_path_fallback(self, source_path: str) -> Optional[str]:
        for candidate in json_path_candidates(source_path):
            if path := self._json_index.find(candidate):
                return path
            try:
                info = os.stat(candidate)
            except OSError:
                continue
            # Only refresh the directory cache for non-empty regular files that
            # OutputFileIndex can index; empty 0-byte placeholders must not trigger
            # repeated full-directory rescans on every page.
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                self._json_index.invalidate_directory(os.path.dirname(candidate))
                if path := self._json_index.find(candidate):
                    return path
        return None

    def _find_json_path(self, source_path: str) -> Optional[str]:
        if not self._folder_has_json_candidates(os.path.dirname(source_path), revalidate=True):
            return None
        if json_path_candidates is _DEFAULT_JSON_PATH_CANDIDATES:
            return self._find_json_path_indexed(source_path)
        return self._find_json_path_fallback(source_path)


def build_file_catalog_snapshot(
    sources: Iterable[str],
    *,
    excluded_folders: Iterable[str] = (),
    excluded_files: Iterable[str] = (),
    generation: int = 0,
    cancel_event: Optional[threading.Event] = None,
    output_folder: Optional[str] = None,
    output_format: Optional[str] = None,
    save_to_source_dir: bool = False,
    workflow_mode: str = "normal",
    on_folders: Callable[[tuple[FileCatalogNode, ...]], None] | None = None,
    on_preliminary: Callable[[FileCatalogSnapshot], None] | None = None,
    on_progress: Callable[[CatalogProgressUpdate], None] | None = None,
) -> FileCatalogSnapshot:
    """同步构建函数，供后台线程和小型确定性测试共同使用。"""
    return _CatalogBuilder(
        generation,
        sources,
        excluded_folders,
        excluded_files,
        cancel_event,
        output_folder=output_folder,
        output_format=output_format,
        save_to_source_dir=save_to_source_dir,
        workflow_mode=workflow_mode,
    ).build(on_folders, on_preliminary, on_progress)


class FileListDataService(QObject):
    """两个常驻线程构建快照；每个频道只接受最新 generation。"""

    loading = pyqtSignal(str, int)
    folders_ready = pyqtSignal(str, int, object)
    preliminary_ready = pyqtSignal(str, int, object)
    progress_ready = pyqtSignal(str, int, object)
    snapshot_ready = pyqtSignal(str, int, object)
    error = pyqtSignal(str, int, str)

    def __init__(self, parent: Optional[QObject] = None, max_workers: int = 2):
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="file_catalog")
        self._lock = threading.Lock()
        self._generations: dict[str, int] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._futures: dict[str, Future] = {}
        self._shutdown = False

    def _emit_if_active(self, signal, channel: str, generation: int, payload: object) -> None:
        with self._lock:
            active = not self._shutdown and self._generations.get(channel) == generation
        if active:
            try:
                signal.emit(channel, generation, payload)
            except RuntimeError:
                pass

    def request_snapshot(
        self,
        channel: str,
        sources: Iterable[str],
        excluded_folders: Iterable[str] = (),
        excluded_files: Iterable[str] = (),
        *,
        output_folder: Optional[str] = None,
        output_format: Optional[str] = None,
        save_to_source_dir: bool = False,
        workflow_mode: str = "normal",
    ) -> int:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("FileListDataService 已关闭")
            generation = self._generations.get(channel, 0) + 1
            self._generations[channel] = generation
            previous = self._cancel_events.get(channel)
            if previous is not None:
                previous.set()
            cancel_event = threading.Event()
            self._cancel_events[channel] = cancel_event

        self.loading.emit(channel, generation)
        future = self._executor.submit(
            build_file_catalog_snapshot,
            tuple(sources),
            excluded_folders=tuple(excluded_folders),
            excluded_files=tuple(excluded_files),
            generation=generation,
            cancel_event=cancel_event,
            output_folder=output_folder,
            output_format=output_format,
            save_to_source_dir=save_to_source_dir,
            workflow_mode=workflow_mode,
            on_folders=lambda roots, ch=channel, gen=generation: self._emit_if_active(
                self.folders_ready, ch, gen, roots
            ),
            on_preliminary=lambda snap, ch=channel, gen=generation: self._emit_if_active(
                self.preliminary_ready, ch, gen, snap
            ),
            on_progress=lambda update, ch=channel, gen=generation: self._emit_if_active(
                self.progress_ready, ch, gen, update
            ),
        )
        with self._lock:
            self._futures[channel] = future
        future.add_done_callback(lambda completed, name=channel, token=generation: self._on_done(name, token, completed))
        return generation

    def _on_done(self, channel: str, generation: int, future: Future) -> None:
        try:
            snapshot = future.result()
        except FileCatalogCancelled:
            return
        except Exception as exc:
            with self._lock:
                current = self._generations.get(channel)
                active = not self._shutdown and current == generation
            if active:
                try:
                    self.error.emit(channel, generation, str(exc))
                except RuntimeError:
                    pass
            return

        with self._lock:
            current = self._generations.get(channel)
            active = not self._shutdown and current == generation
            if self._futures.get(channel) is future:
                self._futures.pop(channel, None)
        if active:
            try:
                self.snapshot_ready.emit(channel, generation, snapshot)
            except RuntimeError:
                pass

    def cancel(self, channel: str) -> None:
        with self._lock:
            self._generations[channel] = self._generations.get(channel, 0) + 1
            cancel_event = self._cancel_events.pop(channel, None)
            future = self._futures.pop(channel, None)
        if cancel_event is not None:
            cancel_event.set()
        if future is not None:
            future.cancel()

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            cancel_events = tuple(self._cancel_events.values())
            self._cancel_events.clear()
            self._futures.clear()
        for cancel_event in cancel_events:
            cancel_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
