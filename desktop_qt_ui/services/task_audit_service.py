"""Output-directory comparison, folder-grouped task audit, and failed-file export."""

from __future__ import annotations

import os
import re
import shutil
import textwrap
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from manga_translator.output_paths import (
    OutputFileIndex,
    OutputLayout,
    file_identity,
    file_version,
    normalize_output_format,
    pending_project_path,
    read_project_regions,
    valid_output,
)
from manga_translator.output_paths import (
    is_archive as _is_archive_path,
)
from manga_translator.output_paths import (
    path_key as canonical_path_key,
)
from manga_translator.utils.path_manager import (
    get_json_path,
    get_original_txt_path,
    get_translated_txt_path,
)

_STANDALONE_GROUP_KEY = "__standalone__"
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def resolve_expected_output_path(
    source_path: str,
    *,
    source_root: Optional[str] = None,
    output_folder: Optional[str] = None,
    output_format: Optional[str] = None,
    save_to_source_dir: bool = False,
    workflow_mode: str = "normal",
    layout: OutputLayout | None = None,
    owners: OutputFileIndex | None = None,
) -> Optional[str]:
    """Compute the expected output artifact path matching MangaTranslator._calculate_output_path."""
    if not source_path:
        return None

    norm_source = os.path.abspath(str(source_path))
    if workflow_mode == "export_translation":
        return os.path.abspath(get_translated_txt_path(norm_source, create_dir=False))
    if workflow_mode == "export_original":
        return os.path.abspath(get_original_txt_path(norm_source, create_dir=False))
    if workflow_mode == "translate_json_only":
        return os.path.abspath(get_json_path(norm_source, create_dir=False))

    layout = layout or OutputLayout([source_root] if source_root else ())
    return layout.image_path(
        norm_source, output_folder, output_format, save_to_source_dir,
        root=source_root, owners=owners,
    )


def capture_output_versions(files: Iterable[str], save_info: Mapping[str, Any], workflow_mode: str) -> None:
    """Snapshot before the backend starts writing, never during the final audit."""
    layout = save_info["output_layout"]
    roots = save_info.get("source_roots", {})
    for source in files:
        path = resolve_expected_output_path(
            source, source_root=roots.get(canonical_path_key(source)),
            output_folder=save_info.get("output_folder"), output_format=save_info.get("format"),
            save_to_source_dir=bool(save_info.get("save_to_source_dir")),
            workflow_mode=workflow_mode, layout=layout,
        )
        if path:
            layout.capture_output(path)


class OutputDirectoryIndex(OutputFileIndex):
    """Resolve workflow-specific artifacts against a single task's directory cache."""

    def __init__(self, layout: OutputLayout | None = None, *, snapshot_cache: bool = False):
        super().__init__(snapshot_cache=snapshot_cache)
        self.layout = layout
        self.last_checked_ns: int | None = None

    def candidate_image_output(
        self,
        source_path: str,
        *,
        source_root: Optional[str] = None,
        output_folder: Optional[str] = None,
        output_format: Optional[str] = None,
        save_to_source_dir: bool = False,
        workflow_mode: str = "normal",
    ) -> Optional[str]:
        """Resolve the candidate image output path for parallel decode prefetching."""
        if workflow_mode in {"export_translation", "export_original", "translate_json_only"}:
            return None
        expected = resolve_expected_output_path(
            source_path,
            source_root=source_root,
            output_folder=output_folder,
            output_format=output_format,
            save_to_source_dir=save_to_source_dir,
            workflow_mode=workflow_mode,
            layout=self.layout,
            owners=self,
        )
        if not expected:
            return None
        allow_alternate = (
            self.layout.allow_other_format(source_path, output_format)
            if self.layout else normalize_output_format(output_format) is None
        )
        return self.candidate_image_for_find(expected, source=source_path, allow_alternate=allow_alternate)

    def valid_reported_output(self, output, source, mode, minimum=0) -> bool:
        """Use the same checks for live completions, incremental skips and the final report."""
        text = mode in {"export_original", "export_translation"}
        if not valid_output(output, minimum, text_output=text, layout=self.layout):
            return False
        if mode == "translate_json_only":
            expected = get_json_path(source, create_dir=False)
            sidecar = canonical_path_key(output) == canonical_path_key(expected)
            return read_project_regions(output, source, sidecar=sidecar) is not None
        return text or self.belongs_to(output, source)

    def find_existing_output(self, source_path: str, **options) -> Optional[str]:
        checked = self.checked_output(source_path, checked_ns=time.perf_counter_ns(), **options)
        return checked.output_path if checked else None

    def checked_output(
        self,
        source_path: str,
        *,
        checked_ns: int,
        source_root: Optional[str] = None,
        output_folder: Optional[str] = None,
        output_format: Optional[str] = None,
        save_to_source_dir: bool = False,
        workflow_mode: str = "normal",
        min_mtime_ns: int = 0,
        expected: Optional[str] = None,
        fast_image_check: bool = False,
    ) -> CheckedOutput | None:
        """Associate the result with the exact version validated by this worker."""
        self.last_checked_ns = checked_ns
        if expected is None:
            expected = resolve_expected_output_path(
                source_path,
                source_root=source_root,
                output_folder=output_folder,
                output_format=output_format,
                save_to_source_dir=save_to_source_dir,
                workflow_mode=workflow_mode,
                layout=self.layout,
                owners=self,
            )
        if not expected:
            return None
        if workflow_mode in {"export_translation", "export_original", "translate_json_only"}:
            checked = CheckedOutput.capture(expected, checked_ns, project=workflow_mode == "translate_json_only")
            if not checked or not self.valid_reported_output(expected, source_path, workflow_mode, min_mtime_ns or 0):
                return None
            return checked if checked.still_current() else None
        allow_alternate = (
            self.layout.allow_other_format(source_path, output_format)
            if self.layout else normalize_output_format(output_format) is None
        )
        layout = self.layout or OutputLayout()
        output = self.find(
            expected, source=source_path, allow_alternate=allow_alternate,
            layout=layout, min_mtime_ns=min_mtime_ns or 0,
            fast_image_check=fast_image_check,
        )
        if output is None:
            cached_ns = self.dir_checked_ns(os.path.dirname(expected))
            if cached_ns is not None:
                self.last_checked_ns = min(checked_ns, cached_ns)
            return None
        checked = CheckedOutput.capture(output, checked_ns)
        if checked:
            out_key = canonical_path_key(output)
            if layout.verified_images.get(out_key) == checked.version or (
                fast_image_check and layout._verified_headers.get(out_key) == checked.version
            ):
                return checked
        return None


@dataclass(frozen=True, slots=True)
class CheckedOutput:
    output_path: str | None
    output_mtime_ns: int
    completed_ns: int
    version: tuple[int, ...]
    json_path: str | None = None
    project: bool = False

    @classmethod
    def capture(
        cls, output_path: str | None, checked_ns: int, *, json_path: str | None = None, project: bool = False,
    ) -> CheckedOutput | None:
        path = output_path or json_path
        if not path:
            return None
        try:
            info = os.stat(path)
        except OSError:
            return None
        return cls(
            output_path, info.st_mtime_ns if output_path else 0, checked_ns,
            file_version(info), json_path, project or not output_path,
        )

    def still_current(self) -> bool:
        """Reject replacements, interrupted projects and invalidated blank exports."""
        path = self.output_path or self.json_path
        try:
            if not path:
                return False
            info = os.stat(path)
            if file_version(info) != self.version:
                return False
            if self.project:
                return not os.path.lexists(pending_project_path(path))
            return info.st_size > 0 or valid_output(path, text_output=True)
        except OSError:
            return False


class TaskOutputPoller:
    """Bound the disk fallback per tick. Completion hooks still report every page immediately."""

    def __init__(self, info: Mapping[str, Any], *, chunk_size: int = 128):
        self.task_id = int(info.get("task_id") or 0)
        self._files = tuple(info.get("files") or ())
        self._roots = info.get("file_to_folder_map") or {}
        self._layout = info.get("output_layout")
        self._options = {
            "output_folder": str(info.get("output_folder") or ""),
            "output_format": info.get("output_format"),
            "save_to_source_dir": bool(info.get("save_to_source_dir", False)),
            "workflow_mode": str(info.get("workflow_mode") or "normal"),
            "min_mtime_ns": int(info.get("started_at_ns") or 0) if info.get("overwrite", True) else 0,
        }
        self._offset = 0
        self._chunk_size = max(1, chunk_size)
        self._cancelled = threading.Event()
        self._index = None

    def cancel(self) -> None:
        self._cancelled.set()

    def scan_next(self) -> dict[str, CheckedOutput]:
        """Called serially by the worker. Rebuild the directory index once per sweep."""
        if not self._files or self._cancelled.is_set():
            return {}
        if self._layout is None:
            self._layout = OutputLayout.from_sources({src: self._roots.get(src) for src in self._files})
        if not self._offset:
            self._index = OutputDirectoryIndex(self._layout)
        start = self._offset
        end = min(start + self._chunk_size, len(self._files))
        self._offset = end % len(self._files)
        found = {}
        for src in self._files[start:end]:
            if self._cancelled.is_set():
                return {}
            output = self._index.checked_output(
                src, source_root=self._roots.get(src), checked_ns=time.perf_counter_ns(), **self._options,
            )
            if output:
                found[src] = output
        return found


@dataclass(frozen=True, slots=True)
class TaskFailureEntry:
    source_path: str
    source_root: Optional[str]
    group_key: str
    group_label: str
    export_subdir: str
    relative_path: str
    expected_output_path: Optional[str]
    reason_kind: str  # "failed" | "missing"
    error: str
    summary: str
    source_version: tuple[int, ...] | None = None

    def check_source(self, stream) -> None:
        if self.source_version is None:
            return
        info = os.stat(self.source_path)
        if file_version(info) != self.source_version or file_identity(os.fstat(stream.fileno())) != file_identity(info):
            raise OSError("Source file changed since the task ran")


@dataclass(frozen=True, slots=True)
class FolderFailureGroup:
    group_key: str
    group_label: str
    export_subdir: str
    source_root: Optional[str]
    total_files: int
    succeeded_count: int
    skipped_count: int
    failed_entries: tuple[TaskFailureEntry, ...]
    unavailable_count: int = 0

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.failed_entries if item.reason_kind == "failed")

    @property
    def missing_count(self) -> int:
        return sum(1 for item in self.failed_entries if item.reason_kind == "missing")


@dataclass(frozen=True, slots=True)
class TaskAuditReport:
    total_files: int
    succeeded_count: int
    skipped_count: int
    failed_count: int
    missing_count: int
    groups: tuple[FolderFailureGroup, ...]
    all_groups: tuple[FolderFailureGroup, ...]
    all_issue_entries: tuple[TaskFailureEntry, ...]
    saved_files: tuple[str, ...]
    output_folder: str
    saved_source_map: tuple[tuple[str, str], ...] = ()

    @property
    def archive_results(self) -> dict[str, str | None]:
        """One catalog item per archive, even when several extracted pages failed."""
        return {
            group.source_root: group.failed_entries[0].summary if group.failed_entries else None
            for group in self.all_groups
            if group.source_root and _is_archive_path(group.source_root) and (group.failed_entries or not group.unavailable_count)
        }

    @property
    def total_issue_count(self) -> int:
        return len(self.all_issue_entries)

    @property
    def has_issues(self) -> bool:
        return bool(self.all_issue_entries)


@dataclass(frozen=True, slots=True)
class FolderExecutionUnit:
    """Ordered execution unit corresponding to one source folder (or standalone files)."""

    group_key: str
    group_label: str
    source_root: Optional[str]
    files: tuple[str, ...]
    is_folder: bool


@dataclass(frozen=True, slots=True)
class FailedExportResult:
    destination_dir: str
    copied_files: tuple[tuple[str, str], ...]
    missing_sources: tuple[str, ...]
    skipped_same_path: tuple[str, ...]
    errors: tuple[tuple[str, str], ...]

    @property
    def copied_count(self) -> int:
        return len(self.copied_files)


def _summarize_error(message: str, limit: int = 160) -> str:
    raw = str(message or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in raw.split("\n") if line.strip()]
    summary = lines[0] if lines else "No error details recorded"
    return textwrap.shorten(summary, width=limit, placeholder="...")


def _sanitize_folder_segment(name: str, fallback: str = "folder") -> str:
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", str(name or "").strip()).strip(". ")
    return cleaned or fallback


def _build_group_metadata(
    source_roots: Sequence[Optional[str]],
    standalone_label: str,
) -> dict[str, tuple[str, str, Optional[str]]]:
    """Map group_key -> (group_label, export_subdir, source_root) with duplicate-name disambiguation."""
    ordered_roots: list[str] = []
    seen_root_keys: set[str] = set()
    for root in source_roots:
        if not root:
            continue
        norm_root = os.path.abspath(os.path.normpath(str(root)))
        key = canonical_path_key(norm_root)
        if key not in seen_root_keys:
            seen_root_keys.add(key)
            ordered_roots.append(norm_root)

    base_names: dict[str, str] = {}
    base_counts: dict[str, int] = {}
    for root in ordered_roots:
        if _is_archive_path(root):
            base = os.path.splitext(os.path.basename(root))[0] or os.path.basename(root)
        else:
            base = os.path.basename(root) or root
        base_names[root] = base
        base_counts[base.casefold()] = base_counts.get(base.casefold(), 0) + 1

    meta: dict[str, tuple[str, str, Optional[str]]] = {
        _STANDALONE_GROUP_KEY: (standalone_label, "", None),
    }
    used_subdirs: set[str] = set()

    for root in ordered_roots:
        key = canonical_path_key(root)
        base = base_names[root]
        if base_counts[base.casefold()] == 1:
            label = os.path.basename(root) if _is_archive_path(root) else base
            candidate_subdir = _sanitize_folder_segment(base)
        else:
            parent_name = os.path.basename(os.path.dirname(root))
            display_base = os.path.basename(root) if _is_archive_path(root) else base
            label = f"{display_base} ({parent_name})" if parent_name else f"{display_base} ({root})"
            prefix = f"{parent_name}_{base}" if parent_name else base
            candidate_subdir = _sanitize_folder_segment(prefix)

        subdir = candidate_subdir
        suffix = 2
        while subdir.casefold() in used_subdirs:
            subdir = f"{candidate_subdir}_{suffix}"
            suffix += 1
        used_subdirs.add(subdir.casefold())
        meta[key] = (label, subdir, root)

    return meta


def _compute_relative_path(source_path: str, source_root: Optional[str]) -> str:
    if not source_path:
        return "Unknown"
    norm_source = os.path.abspath(os.path.normpath(str(source_path)))
    if not source_root or _is_archive_path(source_root):
        return os.path.basename(norm_source) or norm_source
    norm_root = os.path.abspath(os.path.normpath(str(source_root)))
    try:
        if os.path.commonpath(
            [os.path.normcase(norm_source), os.path.normcase(norm_root)]
        ) == os.path.normcase(norm_root):
            rel = os.path.relpath(norm_source, norm_root)
            if rel and rel != ".":
                return rel
    except ValueError:
        pass
    return os.path.basename(norm_source) or norm_source


def partition_files_for_folder_execution(
    submitted_files: Sequence[str],
    file_to_folder_map: Mapping[str, Optional[str]] | None,
    *,
    standalone_label: str = "Standalone Files",
) -> list[FolderExecutionUnit]:
    """Partition submitted files into sequential folder units while preserving order."""
    folder_map_by_key: dict[str, Optional[str]] = {}
    for file_path, root in (file_to_folder_map or {}).items():
        if file_path:
            folder_map_by_key[canonical_path_key(file_path)] = (
                os.path.abspath(os.path.normpath(str(root))) if root else None
            )

    ordered_entries: list[tuple[str, Optional[str]]] = []
    seen_keys: set[str] = set()
    for raw_path in submitted_files or ():
        if not raw_path:
            continue
        file_str = str(raw_path)
        key = canonical_path_key(file_str)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ordered_entries.append((file_str, folder_map_by_key.get(key)))

    if not ordered_entries:
        return []

    group_meta = _build_group_metadata(
        [root for _, root in ordered_entries],
        standalone_label,
    )
    unit_order: list[str] = []
    unit_files: dict[str, list[str]] = {}
    for file_str, source_root in ordered_entries:
        gkey = canonical_path_key(source_root) if source_root else _STANDALONE_GROUP_KEY
        if gkey not in unit_files:
            unit_order.append(gkey)
            unit_files[gkey] = []
        unit_files[gkey].append(file_str)

    units: list[FolderExecutionUnit] = []
    for gkey in unit_order:
        group_label, _export_subdir, resolved_root = group_meta[gkey]
        units.append(
            FolderExecutionUnit(
                group_key=gkey,
                group_label=group_label,
                source_root=resolved_root,
                files=tuple(unit_files[gkey]),
                is_folder=resolved_root is not None,
            )
        )
    return units


def build_task_audit_report(
    submitted_files: Sequence[str],
    file_to_folder_map: Mapping[str, Optional[str]] | None,
    results: Sequence[Mapping[str, Any]] | None,
    *,
    output_folder: str = "",
    output_format: Optional[str] = None,
    save_to_source_dir: bool = False,
    workflow_mode: str = "normal",
    standalone_label: str = "Standalone Files",
    missing_output_reason: str = "Output file was not found in the output directory",
    fallback_error_reason: str = "Translation failed",
    output_index: Optional[OutputDirectoryIndex] = None,
    verify_disk_outputs: bool = True,
    min_output_mtime_ns: int | None = None,
    archive_errors: Mapping[str, str] | None = None,
) -> TaskAuditReport:
    """Audit task results against submitted files and actual output folder contents."""
    minimum = min_output_mtime_ns or 0
    folder_map_by_key: dict[str, Optional[str]] = {}
    for file_path, root in (file_to_folder_map or {}).items():
        if file_path:
            folder_map_by_key[canonical_path_key(file_path)] = (
                os.path.abspath(os.path.normpath(str(root))) if root else None
            )

    results_list = [r for r in (results or []) if isinstance(r, Mapping)]
    result_by_key: dict[str, Mapping[str, Any]] = {}
    unknown_results: list[Mapping[str, Any]] = []
    for res in results_list:
        orig = res.get("original_path")
        if orig and str(orig) != "Unknown":
            result_by_key[canonical_path_key(str(orig))] = res
        else:
            unknown_results.append(res)

    ordered_files: list[str] = []
    seen_file_keys: set[str] = set()
    for path in submitted_files or ():
        if not path:
            continue
        norm = os.path.abspath(os.path.normpath(str(path)))
        key = canonical_path_key(norm)
        if key not in seen_file_keys:
            seen_file_keys.add(key)
            ordered_files.append(norm)
    # A result from outside the task must not expand its scope (especially on retry).
    if ordered_files:
        unknown_results.clear()
    for res in (() if ordered_files else results_list):
        orig = res.get("original_path")
        if not orig or str(orig) == "Unknown":
            continue
        norm = os.path.abspath(os.path.normpath(str(orig)))
        key = canonical_path_key(norm)
        if key not in seen_file_keys:
            seen_file_keys.add(key)
            ordered_files.append(norm)

    # A book that failed to extract is one failed input. Its partial pages
    # must not be sent to the translator or counted as a successful archive.
    for archive, reason in (archive_errors or {}).items():
        key = canonical_path_key(archive)
        folder_map_by_key[key] = archive
        ordered_files.append(archive)
        result_by_key[key] = {"success": False, "error": reason}

    source_roots = [folder_map_by_key.get(canonical_path_key(p)) for p in ordered_files]
    group_meta = _build_group_metadata(source_roots, standalone_label)

    index = output_index or OutputDirectoryIndex(OutputLayout.from_sources({
        path: folder_map_by_key.get(canonical_path_key(path)) for path in ordered_files
    }))
    group_order: list[str] = []
    group_totals: dict[str, int] = {}
    group_succeeded: dict[str, int] = {}
    group_skipped: dict[str, int] = {}
    unavailable: dict[str, int] = {}
    text_export = workflow_mode in {"export_translation", "export_original"}
    group_failures: dict[str, list[TaskFailureEntry]] = {}

    def ensure_group(group_key: str) -> None:
        if group_key not in group_totals:
            group_order.append(group_key)
            group_totals[group_key] = 0
            group_succeeded[group_key] = 0
            group_skipped[group_key] = 0
            group_failures[group_key] = []

    saved_files: list[str] = []
    saved_source_pairs: list[tuple[str, str]] = []
    succeeded_total = 0
    skipped_total = 0
    failed_total = 0
    missing_total = 0
    all_issues: list[TaskFailureEntry] = []

    def source_version(path):
        key = canonical_path_key(path)
        if index.layout and key in index.layout.source_versions:
            return index.layout.source_versions[key] or ()
        try:
            return file_version(os.stat(path))
        except OSError:
            return ()  # A later file at an unreadable path cannot be attributed to this report.

    for source_path in ordered_files:
        key = canonical_path_key(source_path)
        source_root = folder_map_by_key.get(key)
        group_key = canonical_path_key(source_root) if source_root else _STANDALONE_GROUP_KEY
        group_label, export_subdir, resolved_root = group_meta[group_key]
        ensure_group(group_key)
        group_totals[group_key] += 1

        rel_path = _compute_relative_path(source_path, resolved_root)
        expected_out = None if archive_errors and source_path in archive_errors else resolve_expected_output_path(
            source_path,
            source_root=resolved_root,
            output_folder=output_folder,
            output_format=output_format,
            save_to_source_dir=save_to_source_dir,
            workflow_mode=workflow_mode,
            layout=index.layout,
        )
        res = result_by_key.get(key)

        if res is not None and res.get("skipped"):
            # A deliberately reused file may predate this run. It must still be
            # readable and owned by this page when the folder finishes.
            output = res.get("output_path")
            if not output or not verify_disk_outputs or index.valid_reported_output(output, source_path, workflow_mode):
                skipped_total += 1
                group_skipped[group_key] += 1
                if source_root and _is_archive_path(source_root) and (
                    not output or res.get("skip_reason") == "missing_required_original_text"
                ):
                    unavailable[group_key] = unavailable.get(group_key, 0) + 1
                continue
            res = {"success": False, "reason_kind": "missing", "error": missing_output_reason}

        if res is not None and not res.get("success"):
            # A failed retry may have left an artifact from a previous round. Keep
            # the per-round verdict when the task-wide audit uses an earlier start time.
            missing = res.get("reason_kind") == "missing"
            raw_error = str(res.get("error") or "").strip() or (missing_output_reason if missing else fallback_error_reason)
            entry = TaskFailureEntry(
                source_path=source_path,
                source_root=resolved_root,
                source_version=source_version(source_path),
                group_key=group_key,
                group_label=group_label,
                export_subdir=export_subdir,
                relative_path=rel_path,
                expected_output_path=expected_out,
                reason_kind="missing" if missing else "failed",
                error=raw_error,
                summary=_summarize_error(raw_error),
            )
            if missing:
                missing_total += 1
            else:
                failed_total += 1
            group_failures[group_key].append(entry)
            all_issues.append(entry)
            continue

        reported_output = res.get("output_path") if res is not None else None
        resolved_existing_output: Optional[str] = None
        if reported_output:
            norm_reported = os.path.abspath(os.path.normpath(str(reported_output)))
            if not verify_disk_outputs or index.valid_reported_output(
                norm_reported, source_path, workflow_mode, minimum,
            ):
                resolved_existing_output = norm_reported

        if resolved_existing_output is None and verify_disk_outputs:
            resolved_existing_output = index.find_existing_output(
                source_path,
                source_root=resolved_root,
                output_folder=output_folder,
                output_format=output_format,
                save_to_source_dir=save_to_source_dir,
                workflow_mode=workflow_mode,
                min_mtime_ns=minimum,
            )

        if resolved_existing_output is not None:
            succeeded_total += 1
            group_succeeded[group_key] += 1
            norm_out = os.path.normpath(resolved_existing_output)
            saved_files.append(norm_out)
            saved_source_pairs.append((norm_out, source_path))
        else:
            raw_error = (
                str(res.get("error") or "").strip()
                if res is not None and res.get("error")
                else missing_output_reason
            )
            entry = TaskFailureEntry(
                source_path=source_path,
                source_root=resolved_root,
                source_version=source_version(source_path),
                group_key=group_key,
                group_label=group_label,
                export_subdir=export_subdir,
                relative_path=rel_path,
                expected_output_path=expected_out,
                reason_kind="missing",
                error=raw_error,
                summary=_summarize_error(raw_error),
            )
            missing_total += 1
            group_failures[group_key].append(entry)
            all_issues.append(entry)

    for res in unknown_results:
        if res.get("skipped"):
            skipped_total += 1
            continue
        if res.get("success") and res.get("output_path") and (
            not verify_disk_outputs or valid_output(str(res["output_path"]), minimum, text_output=text_export)
        ):
            succeeded_total += 1
            saved_files.append(os.path.normpath(str(res["output_path"])))
            continue
        ensure_group(_STANDALONE_GROUP_KEY)
        group_totals[_STANDALONE_GROUP_KEY] += 1
        raw_error = str(res.get("error") or "").strip() or fallback_error_reason
        entry = TaskFailureEntry(
            source_path=str(res.get("original_path") or "Unknown"),
            source_root=None,
            group_key=_STANDALONE_GROUP_KEY,
            group_label=standalone_label,
            export_subdir="",
            relative_path=str(res.get("original_path") or "Unknown"),
            expected_output_path=None,
            reason_kind="failed",
            error=raw_error,
            summary=_summarize_error(raw_error),
        )
        failed_total += 1
        group_failures[_STANDALONE_GROUP_KEY].append(entry)
        all_issues.append(entry)

    all_groups_list: list[FolderFailureGroup] = []
    issue_groups_list: list[FolderFailureGroup] = []
    for gkey in group_order:
        glabel, gsubdir, groot = group_meta[gkey]
        group_obj = FolderFailureGroup(
            group_key=gkey,
            group_label=glabel,
            export_subdir=gsubdir,
            source_root=groot,
            total_files=group_totals[gkey],
            succeeded_count=group_succeeded[gkey],
            skipped_count=group_skipped[gkey],
            failed_entries=tuple(group_failures[gkey]),
            unavailable_count=unavailable.get(gkey, 0),
        )
        all_groups_list.append(group_obj)
        if group_obj.failed_entries:
            issue_groups_list.append(group_obj)

    return TaskAuditReport(
        total_files=len(ordered_files) + len(unknown_results),
        succeeded_count=succeeded_total,
        skipped_count=skipped_total,
        failed_count=failed_total,
        missing_count=missing_total,
        groups=tuple(issue_groups_list),
        all_groups=tuple(all_groups_list),
        all_issue_entries=tuple(all_issues),
        saved_files=tuple(saved_files),
        output_folder=os.path.normpath(output_folder) if output_folder else "",
        saved_source_map=tuple(saved_source_pairs),
    )


def export_failed_files(
    source: TaskAuditReport | Iterable[TaskFailureEntry],
    destination_dir: str,
    *,
    standalone_subdir: str = "standalone_files",
) -> FailedExportResult:
    """Copy failed/missing source images to destination_dir while preserving folder hierarchy."""
    entries = (
        list(source.all_issue_entries)
        if isinstance(source, TaskAuditReport) or hasattr(source, "all_issue_entries")
        else list(source)
    )
    norm_dest = os.path.abspath(os.path.normpath(str(destination_dir)))

    has_folder_entries = any(bool(entry.export_subdir) for entry in entries)
    copied: list[tuple[str, str]] = []
    missing_sources: list[str] = []
    skipped_same: list[str] = []
    errors: list[tuple[str, str]] = []
    try:
        os.makedirs(norm_dest, exist_ok=True)
    except OSError as exc:
        return FailedExportResult(norm_dest, (), (), (), ((norm_dest, str(exc)),))
    dest_root = canonical_path_key(os.path.realpath(norm_dest))

    for entry in entries:
        src_path = entry.source_path
        if not src_path or src_path == "Unknown" or not os.path.isfile(src_path):
            missing_sources.append(src_path)
            continue

        if entry.export_subdir:
            rel_parts = [
                part for part in entry.relative_path.split(os.sep)
                if part and part not in {".", ".."}
            ]
            if not rel_parts:
                rel_parts = [os.path.basename(src_path)]
            target_path = os.path.join(norm_dest, entry.export_subdir, *rel_parts)
        else:
            file_name = os.path.basename(src_path)
            if has_folder_entries:
                target_path = os.path.join(norm_dest, _sanitize_folder_segment(standalone_subdir), file_name)
            else:
                target_path = os.path.join(norm_dest, file_name)

        target_path = os.path.abspath(os.path.normpath(target_path))
        if canonical_path_key(src_path) == canonical_path_key(target_path):
            skipped_same.append(src_path)
            continue

        try:
            parent = os.path.dirname(target_path)
            # A pre-existing directory symlink must not redirect exports outside the selection.
            if os.path.commonpath((dest_root, canonical_path_key(os.path.realpath(parent)))) != dest_root:
                raise ValueError("Export path is outside the destination directory")
            os.makedirs(parent, exist_ok=True)
            stem, ext = os.path.splitext(target_path)
            suffix = 1
            with open(src_path, "rb") as source_file:
                entry.check_source(source_file)
                while True:
                    try:
                        destination = open(target_path, "xb")
                        break
                    except FileExistsError:
                        suffix += 1
                        target_path = f"{stem}_{suffix}{ext}"
                try:
                    with destination:
                        shutil.copyfileobj(source_file, destination)
                        entry.check_source(source_file)
                except OSError:
                    os.unlink(target_path)
                    raise
            copied.append((src_path, target_path))
        except (OSError, ValueError) as exc:
            errors.append((src_path, str(exc)))

    return FailedExportResult(
        destination_dir=norm_dest,
        copied_files=tuple(copied),
        missing_sources=tuple(missing_sources),
        skipped_same_path=tuple(skipped_same),
        errors=tuple(errors),
    )
