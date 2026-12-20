"""后台构建桌面文件列表所需的完整、不可变快照。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from manga_translator.image_formats import SUPPORTED_IMAGE_EXTENSIONS
from manga_translator.output_paths import (
    SUPPORTED_ARCHIVE_EXTENSIONS,
    OutputFileIndex,
    OutputLayout,
    file_version,
    valid_output,
)
from manga_translator.utils.path_manager import (
    json_path_candidates,
    resolve_original_image_path,
)
from services.task_audit_service import CheckedOutput, OutputDirectoryIndex

SUPPORTED_LIST_EXTENSIONS = frozenset(SUPPORTED_IMAGE_EXTENSIONS) | SUPPORTED_ARCHIVE_EXTENSIONS
KIND_FOLDER = "folder"
KIND_IMAGE = "image"
KIND_ARCHIVE = "archive"


def canonical_path_key(path: str) -> str:
    """Windows 友好的路径身份键；显示路径仍保留规范化后的原大小写。"""
    return os.path.normcase(os.path.abspath(os.path.normpath(path)))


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
    _node_coords_by_key: Optional[dict[str, tuple[tuple[int, ...], ...]]] = field(
        default=None, init=False, repr=False, compare=False
    )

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
        )

    def _node_at(self, coord: tuple[int, ...]) -> FileCatalogNode:
        node = self.roots[coord[0]]
        for row in coord[1:]:
            node = node.children[row]
        return node

    def _with_changes(
        self, changes, *, polling: bool = False, clearing: bool = False, checks=None, verified: bool = False,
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
                        not output_path or (not verified and not valid_output(output_path, text_output=True))
                    ):
                        continue
                    if json_path:
                        new_json[node.path] = json_path
                        if node.source_path:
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
        return result

    def with_file_translated(
        self, source_path: str, *, json_path: Optional[str] = None, output_path: Optional[str] = None,
        output_check: CheckedOutput | None = None,
    ) -> "FileCatalogSnapshot":
        output = os.path.abspath(output_path) if output_path else None
        metadata = os.path.abspath(json_path) if json_path else None
        checks = {output: output_check} if output_check else None
        return self._with_changes([(source_path, (output, metadata, None))], checks=checks)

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
        self.output_folder = (
            os.path.abspath(os.path.normpath(output_folder))
            if output_folder
            else None
        )
        self.output_format = output_format
        self.save_to_source_dir = bool(save_to_source_dir)
        self.workflow_mode = workflow_mode or "normal"
        self._output_index = (
            OutputDirectoryIndex()
            if (self.output_folder or self.save_to_source_dir or self.workflow_mode in {"export_original", "export_translation", "translate_json_only"})
            else None
        )
        self.seen_files: set[str] = set()
        self.visited_folders: set[str] = set()
        self._folder_files: dict[str, list[str]] = {}
        self.files: list[str] = []
        self.image_files: list[str] = []
        self.editor_files: list[str] = []
        self._seen_editor_files: set[str] = set()
        self.file_to_folder: dict[str, Optional[str]] = {}
        self.source_by_file: dict[str, str] = {}
        self.json_by_file: dict[str, str] = {}
        self.warnings: list[str] = []
        self._translation_maps: dict[str, dict[str, str]] = {}
        self._json_index = OutputFileIndex()

    @staticmethod
    def _normalize_unique(paths: Iterable[str]) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[str] = set()
        for path in paths:
            if not path:
                continue
            normalized = os.path.abspath(os.path.normpath(path))
            key = canonical_path_key(normalized)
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
        current = os.path.dirname(path_key)
        while current and current != os.path.dirname(current):
            if current in candidates:
                return True
            current = os.path.dirname(current)
        return current in candidates

    def _is_excluded_folder(self, path: str) -> bool:
        key = canonical_path_key(path)
        return key in self.excluded_folders or self._has_ancestor(key, self.excluded_folders)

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

        folder_keys = {canonical_path_key(path) for path in folders}
        folders = [
            path for path in folders
            if not self._has_ancestor(canonical_path_key(path), folder_keys)
            and not self._is_excluded_folder(path)
        ]
        files = [
            path for path in files
            if not self._has_ancestor(canonical_path_key(path), folder_keys)
            and canonical_path_key(path) not in self.excluded_files
            and not self._is_excluded_folder(os.path.dirname(path))
        ]
        return tuple(sorted(folders, key=natural_sort_key)), tuple(sorted(files, key=natural_sort_key))

    def build(
        self, on_folders: Callable[[tuple[FileCatalogNode, ...]], None] | None = None,
    ) -> FileCatalogSnapshot:
        directories: list[FileCatalogNode] = []
        folders, standalone_files = self._root_sources()
        if self._output_index:
            self._output_index.layout = OutputLayout(folders, standalone_files)
        for folder in folders:
            node = self._scan_folder(folder, folder)
            if node is not None:
                directories.append(node)
        # Do not wait for per-page metadata or pixel decoding to show the tree.
        if on_folders and any(folder.children for folder in directories):
            self._check_cancelled()
            on_folders(tuple(directories))
        roots = [self._populate_folder(folder) for folder in directories]
        for file_path in standalone_files:
            node = self._scan_file(file_path, None)
            if node is not None:
                roots.append(node)

        roots.sort(key=lambda node: natural_sort_key(node.path))
        snapshot = FileCatalogSnapshot(
            generation=self.generation,
            sources=self.sources,
            roots=tuple(roots),
            files=tuple(self.files),
            image_files=tuple(self.image_files),
            editor_files=tuple(self.editor_files),
            file_to_folder=self.file_to_folder,
            source_by_file=self.source_by_file,
            json_by_file=self.json_by_file,
            excluded_folders=self.excluded_folder_paths,
            excluded_files=self.excluded_file_paths,
            warnings=tuple(self.warnings),
        )
        if self.cancel_event is not None:
            # Build the page index in the catalog worker, before the first live GUI update.
            self._check_cancelled()
            snapshot._get_node_coords_by_key()
        return snapshot

    def _scan_folder(self, folder_path: str, source_root: str) -> Optional[FileCatalogNode]:
        self._check_cancelled()
        normalized = os.path.abspath(os.path.normpath(folder_path))
        folder_key = canonical_path_key(normalized)
        if folder_key in self.visited_folders or self._is_excluded_folder(normalized):
            return None
        self.visited_folders.add(folder_key)

        directories: list[str] = []
        files: list[str] = []
        try:
            with os.scandir(normalized) as entries:
                for entry in entries:
                    self._check_cancelled()
                    if entry.name == "manga_translator_work":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            directories.append(os.path.abspath(os.path.normpath(entry.path)))
                        elif entry.is_file(follow_symlinks=False):
                            extension = os.path.splitext(entry.name)[1].lower()
                            if extension in SUPPORTED_LIST_EXTENSIONS:
                                files.append(os.path.abspath(os.path.normpath(entry.path)))
                    except OSError as exc:
                        self.warnings.append(f"无法读取目录项 {entry.path}: {exc}")
        except OSError as exc:
            self.warnings.append(f"无法扫描目录 {normalized}: {exc}")

        self._folder_files[normalized] = files
        children: list[FileCatalogNode] = []
        for directory in sorted(directories, key=natural_sort_key):
            node = self._scan_folder(directory, source_root)
            if node is not None:
                children.append(node)

        mtime_ns = 0
        try:
            mtime_ns = os.stat(normalized, follow_symlinks=False).st_mtime_ns
        except OSError:
            pass
        return FileCatalogNode(
            path=normalized,
            kind=KIND_FOLDER,
            children=tuple(children),
            source_root=source_root,
            mtime_ns=mtime_ns,
        )

    def _populate_folder(self, folder: FileCatalogNode) -> FileCatalogNode:
        self._check_cancelled()
        files = self._folder_files.pop(folder.path)
        if self._output_index:
            self._output_index.layout.register_files(p for p in files if canonical_path_key(p) not in self.excluded_files)
        children = [self._populate_folder(child) for child in folder.children]
        for file_path in sorted(files, key=natural_sort_key):
            node = self._scan_file(file_path, folder.source_root)
            if node is not None:
                children.append(node)
        return replace(
            folder,
            children=tuple(children),
            file_count=sum(child.file_count for child in children),
            translated_count=sum(child.translated_count for child in children),
            failed_count=sum(child.failed_count for child in children),
        )

    def _scan_file(self, file_path: str, source_root: Optional[str]) -> Optional[FileCatalogNode]:
        self._check_cancelled()
        normalized = os.path.abspath(os.path.normpath(file_path))
        file_key = canonical_path_key(normalized)
        extension = os.path.splitext(normalized)[1].lower()
        if (
            extension not in SUPPORTED_LIST_EXTENSIONS
            or file_key in self.seen_files
            or file_key in self.excluded_files
            or self._is_excluded_folder(os.path.dirname(normalized))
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
        json_path: Optional[str] = None
        output_path: Optional[str] = None
        translated_count = 0
        output_mtime_ns = 0
        output_checked_ns = 0
        output = None
        if kind == KIND_IMAGE:
            source_path = self._resolve_source_path(normalized)
            json_path = self._find_json_path(source_path)
            if self._output_index is not None:
                # A scan can straddle many completions. Compare each page with
                # the time this worker actually started its output check.
                output_checked_ns = time.perf_counter_ns()
                output = self._output_index.checked_output(
                    normalized, checked_ns=output_checked_ns,
                    source_root=source_root,
                    output_folder=self.output_folder,
                    output_format=self.output_format,
                    save_to_source_dir=self.save_to_source_dir,
                    workflow_mode=self.workflow_mode,
                )
                if output:
                    output_path = output.output_path
                    output_mtime_ns = output.output_mtime_ns
            # Project JSON is editor metadata, not proof of a completed TXT export.
            if self.workflow_mode in {"export_original", "export_translation", "translate_json_only"}:
                translated_count = int(bool(output_path))
            else:
                translated_count = int(bool(json_path or output_path))
            self.image_files.append(normalized)
            editor_key = canonical_path_key(source_path)
            if editor_key not in self._seen_editor_files:
                self._seen_editor_files.add(editor_key)
                self.editor_files.append(source_path)
            self.source_by_file[normalized] = source_path
            if json_path:
                self.json_by_file[normalized] = json_path
                self.json_by_file.setdefault(source_path, json_path)

        self.files.append(normalized)
        self.file_to_folder[normalized] = source_root
        return FileCatalogNode(
            path=normalized,
            kind=kind,
            file_count=1,
            source_path=source_path,
            json_path=json_path,
            source_root=source_root,
            mtime_ns=mtime_ns,
            size=size,
            output_path=output_path,
            output_mtime_ns=output_mtime_ns,
            output_check=output,
            requires_output=kind == KIND_IMAGE and self.workflow_mode in {
                "export_original", "export_translation", "translate_json_only",
            },
            source_identity=file_version(stat),
            output_checked_ns=output_checked_ns,
            translated_count=translated_count,
        )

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
                            result[canonical_path_key(translated)] = os.path.abspath(os.path.normpath(source))
            except (OSError, ValueError) as exc:
                self.warnings.append(f"无法读取 translation_map.json {map_path}: {exc}")
        self._translation_maps[folder_key] = result
        return result

    def _resolve_source_path(self, image_path: str) -> str:
        mapped = self._load_translation_map(os.path.dirname(image_path)).get(canonical_path_key(image_path))
        if mapped and os.path.isfile(mapped):
            return mapped
        return os.path.abspath(os.path.normpath(resolve_original_image_path(image_path)))

    def _find_json_path(self, source_path: str) -> Optional[str]:
        for candidate in json_path_candidates(source_path):
            if path := self._json_index.find(candidate):
                return path
        return None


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
    ).build(on_folders)


class FileListDataService(QObject):
    """两个常驻线程构建快照；每个频道只接受最新 generation。"""

    loading = pyqtSignal(str, int)
    folders_ready = pyqtSignal(str, int, object)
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
            on_folders=lambda roots: self.folders_ready.emit(channel, generation, roots),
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
