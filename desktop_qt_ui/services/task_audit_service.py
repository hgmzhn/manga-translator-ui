"""Output-directory comparison, folder-grouped task audit, and failed-file export."""

from __future__ import annotations

import os
import re
import shutil
import textwrap
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from manga_translator.image_formats import SUPPORTED_IMAGE_EXTENSIONS
from manga_translator.utils.path_manager import (
    get_json_path,
    get_original_txt_path,
    get_translated_txt_path,
)

SUPPORTED_ARCHIVE_EXTENSIONS = frozenset({".pdf", ".epub", ".cbz", ".cbr", ".zip"})
_DISABLED_FORMAT_VALUES = frozenset({"", "none", "不指定", "not specified"})
_STANDALONE_GROUP_KEY = "__standalone__"
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def canonical_path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def normalize_output_format(output_format: Optional[str]) -> Optional[str]:
    text = str(output_format or "").strip()
    if text.lower() in _DISABLED_FORMAT_VALUES:
        return None
    normalized = text.lstrip(".").lower()
    return normalized or None


def _is_archive_path(path: Optional[str]) -> bool:
    if not path:
        return False
    return os.path.splitext(str(path))[1].lower() in SUPPORTED_ARCHIVE_EXTENSIONS


def _resolve_archive_output_dir(image_path: str, output_folder: str) -> Optional[str]:
    if not image_path or not output_folder:
        return None
    image_parent = os.path.normpath(os.path.dirname(image_path))
    if os.path.basename(image_parent).lower() != "original_images":
        return None
    archive_output_dir = os.path.normpath(os.path.dirname(image_parent))
    try:
        output_root_abs = os.path.normcase(os.path.abspath(output_folder))
        archive_output_abs = os.path.normcase(os.path.abspath(archive_output_dir))
        if os.path.commonpath([output_root_abs, archive_output_abs]) != output_root_abs:
            return None
    except ValueError:
        return None
    return archive_output_dir


def resolve_expected_output_path(
    source_path: str,
    *,
    source_root: Optional[str] = None,
    output_folder: Optional[str] = None,
    output_format: Optional[str] = None,
    save_to_source_dir: bool = False,
    workflow_mode: str = "normal",
) -> Optional[str]:
    """Compute the expected output artifact path matching MangaTranslator._calculate_output_path."""
    if not source_path:
        return None

    norm_source = os.path.abspath(os.path.normpath(str(source_path)))
    if workflow_mode == "export_translation":
        return os.path.abspath(os.path.normpath(get_translated_txt_path(norm_source, create_dir=False)))
    if workflow_mode == "export_original":
        return os.path.abspath(os.path.normpath(get_original_txt_path(norm_source, create_dir=False)))
    if workflow_mode == "translate_json_only":
        return os.path.abspath(os.path.normpath(get_json_path(norm_source, create_dir=False)))

    parent_dir = os.path.normpath(os.path.dirname(norm_source))
    if save_to_source_dir:
        final_output_dir = os.path.join(parent_dir, "manga_translator_work", "result")
    else:
        if not output_folder:
            return None
        norm_output_folder = os.path.abspath(os.path.normpath(str(output_folder)))
        final_output_dir = norm_output_folder

        archive_dir = _resolve_archive_output_dir(norm_source, norm_output_folder)
        if archive_dir:
            final_output_dir = archive_dir
        elif source_root:
            if _is_archive_path(source_root):
                archive_name = os.path.splitext(os.path.basename(str(source_root)))[0]
                final_output_dir = os.path.join(norm_output_folder, archive_name)
            else:
                norm_root = os.path.abspath(os.path.normpath(str(source_root)))
                try:
                    if os.path.commonpath(
                        [os.path.normcase(parent_dir), os.path.normcase(norm_root)]
                    ) == os.path.normcase(norm_root):
                        rel_dir = os.path.relpath(parent_dir, norm_root)
                        root_name = os.path.basename(norm_root)
                        if rel_dir == ".":
                            final_output_dir = os.path.join(norm_output_folder, root_name)
                        else:
                            final_output_dir = os.path.join(norm_output_folder, root_name, rel_dir)
                except ValueError:
                    pass
        final_output_dir = os.path.normpath(final_output_dir)

    base_filename = os.path.basename(norm_source)
    stem, _ = os.path.splitext(base_filename)
    fmt = normalize_output_format(output_format)
    output_filename = f"{stem}.{fmt}" if fmt else base_filename
    return os.path.abspath(os.path.normpath(os.path.join(final_output_dir, output_filename)))


class OutputDirectoryIndex:
    """Per-directory cached os.scandir index for fast input-vs-output matching."""

    def __init__(self) -> None:
        self._dir_cache: dict[
            str,
            tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]],
        ] = {}

    def clear(self) -> None:
        self._dir_cache.clear()

    def _scan_dir(
        self, directory: str
    ) -> tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]]:
        dir_key = canonical_path_key(directory)
        cached = self._dir_cache.get(dir_key)
        if cached is not None:
            return cached

        exact_map: dict[str, tuple[str, int]] = {}
        stem_map: dict[str, tuple[str, int]] = {}
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat_info = entry.stat(follow_symlinks=False)
                        if stat_info.st_size <= 0:
                            continue
                        full_path = os.path.abspath(os.path.normpath(entry.path))
                        mtime_ns = stat_info.st_mtime_ns
                    except OSError:
                        continue
                    name_key = entry.name.casefold()
                    exact_map[name_key] = (full_path, mtime_ns)
                    stem, ext = os.path.splitext(entry.name)
                    if ext.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                        stem_key = stem.casefold()
                        existing = stem_map.get(stem_key)
                        if existing is None or mtime_ns > existing[1]:
                            stem_map[stem_key] = (full_path, mtime_ns)
        except OSError:
            pass

        result = (exact_map, stem_map)
        self._dir_cache[dir_key] = result
        return result

    def find_existing_output(
        self,
        source_path: str,
        *,
        source_root: Optional[str] = None,
        output_folder: Optional[str] = None,
        output_format: Optional[str] = None,
        save_to_source_dir: bool = False,
        workflow_mode: str = "normal",
        min_mtime_ns: int = 0,
    ) -> Optional[str]:
        expected = resolve_expected_output_path(
            source_path,
            source_root=source_root,
            output_folder=output_folder,
            output_format=output_format,
            save_to_source_dir=save_to_source_dir,
            workflow_mode=workflow_mode,
        )
        if not expected:
            return None

        target_dir = os.path.dirname(expected)
        exact_map, stem_map = self._scan_dir(target_dir)
        expected_name = os.path.basename(expected).casefold()
        hit = exact_map.get(expected_name)
        if hit is not None:
            path, mtime_ns = hit
            if min_mtime_ns <= 0 or mtime_ns >= min_mtime_ns:
                return path

        is_image_mode = workflow_mode not in {
            "export_translation",
            "export_original",
            "translate_json_only",
        }
        if is_image_mode and normalize_output_format(output_format) is None:
            stem_key = os.path.splitext(os.path.basename(source_path))[0].casefold()
            stem_hit = stem_map.get(stem_key)
            if stem_hit is not None:
                path, mtime_ns = stem_hit
                if min_mtime_ns <= 0 or mtime_ns >= min_mtime_ns:
                    return path
        return None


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
    min_output_mtime_ns: Optional[int] = None,
) -> TaskAuditReport:
    """Audit task results against submitted files and actual output folder contents."""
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
    for res in results_list:
        orig = res.get("original_path")
        if not orig or str(orig) == "Unknown":
            continue
        norm = os.path.abspath(os.path.normpath(str(orig)))
        key = canonical_path_key(norm)
        if key not in seen_file_keys:
            seen_file_keys.add(key)
            ordered_files.append(norm)

    source_roots = [folder_map_by_key.get(canonical_path_key(p)) for p in ordered_files]
    group_meta = _build_group_metadata(source_roots, standalone_label)

    index = output_index or OutputDirectoryIndex()
    group_order: list[str] = []
    group_totals: dict[str, int] = {}
    group_succeeded: dict[str, int] = {}
    group_skipped: dict[str, int] = {}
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

    for source_path in ordered_files:
        key = canonical_path_key(source_path)
        source_root = folder_map_by_key.get(key)
        group_key = canonical_path_key(source_root) if source_root else _STANDALONE_GROUP_KEY
        group_label, export_subdir, resolved_root = group_meta[group_key]
        ensure_group(group_key)
        group_totals[group_key] += 1

        rel_path = _compute_relative_path(source_path, resolved_root)
        expected_out = resolve_expected_output_path(
            source_path,
            source_root=resolved_root,
            output_folder=output_folder,
            output_format=output_format,
            save_to_source_dir=save_to_source_dir,
            workflow_mode=workflow_mode,
        )
        res = result_by_key.get(key)

        if res is not None and res.get("skipped"):
            skipped_total += 1
            group_skipped[group_key] += 1
            continue

        if res is not None and not res.get("success"):
            raw_error = str(res.get("error") or "").strip() or fallback_error_reason
            entry = TaskFailureEntry(
                source_path=source_path,
                source_root=resolved_root,
                group_key=group_key,
                group_label=group_label,
                export_subdir=export_subdir,
                relative_path=rel_path,
                expected_output_path=expected_out,
                reason_kind="failed",
                error=raw_error,
                summary=_summarize_error(raw_error),
            )
            failed_total += 1
            group_failures[group_key].append(entry)
            all_issues.append(entry)
            continue

        reported_output = res.get("output_path") if res is not None else None
        resolved_existing_output: Optional[str] = None
        if reported_output:
            norm_reported = os.path.abspath(os.path.normpath(str(reported_output)))
            if not verify_disk_outputs:
                resolved_existing_output = norm_reported
            else:
                try:
                    if os.path.isfile(norm_reported) and os.path.getsize(norm_reported) > 0:
                        resolved_existing_output = norm_reported
                except OSError:
                    pass

        if resolved_existing_output is None and verify_disk_outputs:
            resolved_existing_output = index.find_existing_output(
                source_path,
                source_root=resolved_root,
                output_folder=output_folder,
                output_format=output_format,
                save_to_source_dir=save_to_source_dir,
                workflow_mode=workflow_mode,
                min_mtime_ns=min_output_mtime_ns,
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
        if res.get("success") and res.get("output_path"):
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
    os.makedirs(norm_dest, exist_ok=True)

    has_folder_entries = any(bool(entry.export_subdir) for entry in entries)
    copied: list[tuple[str, str]] = []
    missing_sources: list[str] = []
    skipped_same: list[str] = []
    errors: list[tuple[str, str]] = []
    used_dest_keys: set[str] = set()

    for entry in entries:
        src_path = entry.source_path
        if not src_path or src_path == "Unknown" or not os.path.isfile(src_path):
            missing_sources.append(src_path)
            continue

        if entry.export_subdir:
            rel_parts = [
                part for part in entry.relative_path.replace("\\", "/").split("/")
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
        dest_key = canonical_path_key(target_path)
        if dest_key in used_dest_keys:
            stem, ext = os.path.splitext(target_path)
            suffix = 2
            while canonical_path_key(f"{stem}_{suffix}{ext}") in used_dest_keys:
                suffix += 1
            target_path = f"{stem}_{suffix}{ext}"
            dest_key = canonical_path_key(target_path)

        if canonical_path_key(src_path) == dest_key:
            skipped_same.append(src_path)
            continue

        try:
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            shutil.copy2(src_path, target_path)
            used_dest_keys.add(dest_key)
            copied.append((src_path, target_path))
        except Exception as exc:
            errors.append((src_path, str(exc)))

    return FailedExportResult(
        destination_dir=norm_dest,
        copied_files=tuple(copied),
        missing_sources=tuple(missing_sources),
        skipped_same_path=tuple(skipped_same),
        errors=tuple(errors),
    )
