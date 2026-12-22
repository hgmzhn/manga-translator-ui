"""高容量文件树：完整后台快照 + 原生 Model/View + 可见缩略图。"""

from __future__ import annotations

import os
import time
import weakref
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Optional

from manga_translator.output_paths import OutputLayout, _readable_image, valid_output
from PyQt6.QtCore import (
    QAbstractItemModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QColor,
    QFontMetrics,
    QImage,
    QImageReader,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)
from qfluentwidgets import FluentIcon as FIF
from qfluentwidgets import StrongBodyLabel, TreeView, isDarkTheme, themeColor

from services.file_list_data_service import (
    KIND_ARCHIVE,
    KIND_FOLDER,
    KIND_IMAGE,
    SUPPORTED_IMAGE_EXTENSIONS,
    CatalogProgressUpdate,
    FileCatalogNode,
    FileCatalogSnapshot,
    FileListDataService,
    canonical_path_key,
    natural_sort_key,
)
from services.task_audit_service import CheckedOutput

PATH_ROLE = int(Qt.ItemDataRole.UserRole)
KIND_ROLE = PATH_ROLE + 1
COUNT_ROLE = PATH_ROLE + 2
NODE_ROLE = PATH_ROLE + 3
THUMBNAIL_ROLE = PATH_ROLE + 4
_THUMBNAIL_LIMIT = 200

_thumbnail_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="thumbnail_loader",
)
_default_catalog_service: Optional[FileListDataService] = None


def _catalog_service() -> FileListDataService:
    global _default_catalog_service
    if _default_catalog_service is None:
        _default_catalog_service = FileListDataService(max_workers=2)
    return _default_catalog_service


def shutdown_thumbnail_executor() -> None:
    """兼容现有退出钩子，同时关闭文件索引与缩略图常驻池。"""
    global _thumbnail_executor, _default_catalog_service
    if _thumbnail_executor is not None:
        _thumbnail_executor.shutdown(wait=False, cancel_futures=True)
        _thumbnail_executor = None
    if _default_catalog_service is not None:
        _default_catalog_service.shutdown()
        _default_catalog_service = None


def _single_shot(msec: int, owner: QObject, slot) -> None:
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.timeout.connect(slot)
    timer.timeout.connect(timer.deleteLater)
    timer.start(msec)


def _resolve_thumbnail_source_path(
    file_path: str,
    output_path: Optional[str] = None,
    json_path: Optional[str] = None,
) -> str:
    """若存在已翻译输出图，优先返回已翻译成品图路径用于生成缩略图。"""
    if output_path:
        ext = os.path.splitext(output_path)[1].lower()
        if ext in SUPPORTED_IMAGE_EXTENSIONS and os.path.isfile(output_path):
            return os.path.abspath(os.path.normpath(output_path))

    if json_path:
        if json_path.lower().endswith(".json") and os.path.isfile(json_path):
            try:
                import json

                with open(json_path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                if isinstance(raw, dict) and raw:
                    entry = raw.get(os.path.abspath(file_path)) or next(iter(raw.values()))
                    if isinstance(entry, dict):
                        last_output = entry.get("last_output_path")
                        if (
                            isinstance(last_output, str)
                            and os.path.splitext(last_output)[1].lower() in SUPPORTED_IMAGE_EXTENSIONS
                            and os.path.isfile(last_output)
                        ):
                            return os.path.abspath(os.path.normpath(last_output))
                        last_dir = entry.get("last_export_dir")
                        if isinstance(last_dir, str) and os.path.isdir(last_dir):
                            same_name = os.path.join(last_dir, os.path.basename(file_path))
                            if os.path.isfile(same_name):
                                return os.path.abspath(os.path.normpath(same_name))
                            stem = os.path.splitext(os.path.basename(file_path))[0]
                            for ext in SUPPORTED_IMAGE_EXTENSIONS:
                                candidate = os.path.join(last_dir, f"{stem}{ext}")
                                if os.path.isfile(candidate):
                                    return os.path.abspath(os.path.normpath(candidate))
            except Exception:
                pass

        work_result = os.path.join(
            os.path.dirname(file_path),
            "manga_translator_work",
            "result",
            os.path.basename(file_path),
        )
        if os.path.isfile(work_result):
            return os.path.abspath(os.path.normpath(work_result))

    return file_path


def _read_scaled_qimage(target_path: str, maximum_size: int) -> QImage:
    reader = QImageReader(target_path)
    reader.setAutoTransform(True)
    source_size = reader.size()
    if source_size.isValid():
        source_size.scale(QSize(maximum_size, maximum_size), Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(source_size)
    image = reader.read()
    if not image.isNull():
        return image

    try:
        from PIL import Image, ImageOps

        with Image.open(target_path) as pil_image:
            pil_image = ImageOps.exif_transpose(pil_image)
            pil_image.thumbnail((maximum_size, maximum_size), Image.Resampling.LANCZOS)
            rgba = pil_image.convert("RGBA")
            raw = rgba.tobytes("raw", "RGBA")
            return QImage(
                raw,
                rgba.width,
                rgba.height,
                rgba.width * 4,
                QImage.Format.Format_RGBA8888,
            ).copy()
    except Exception:
        return QImage()


def _load_thumbnail_worker(
    file_path: str,
    maximum_size: int = 40,
    output_path: Optional[str] = None,
    json_path: Optional[str] = None,
    output_check: CheckedOutput | None = None,
) -> tuple[str, QImage]:
    """工作线程只返回 QImage；QPixmap 必须留在 GUI 线程创建。"""
    target_path = _resolve_thumbnail_source_path(
        file_path,
        output_path=output_path,
        json_path=json_path,
    )
    # A file may be replaced in the queue or while Qt is decoding it.
    if output_check and not output_check.still_current():
        target_path = file_path
    image = _read_scaled_qimage(target_path, maximum_size)
    if target_path != file_path and (image.isNull() or (output_check and not output_check.still_current())):
        image = _read_scaled_qimage(file_path, maximum_size)
    return file_path, image


class _ThumbnailBridge(QObject):
    loaded = pyqtSignal(int, object, str, object)


class _CatalogItem:
    __slots__ = (
        "path",
        "kind",
        "file_count",
        "translated_count",
        "failed_count",
        "failed",
        "failure_message",
        "task_status",
        "is_scanning",
        "outputs_checking",
        "scanned_count",
        "checking_count",
        "completed_ns",
        "source_path",
        "json_path",
        "source_root",
        "mtime_ns",
        "size",
        "output_path",
        "output_mtime_ns",
        "output_check",
        "requires_output",
        "parent",
        "children",
        "row",
    )

    def __init__(
        self,
        node: FileCatalogNode,
        parent: Optional["_CatalogItem"] = None,
        row: int = 0,
        *,
        scanning: bool = False,
        outputs_checking: bool = False,
    ):
        self.path = node.path
        self.kind = node.kind
        self.file_count = node.file_count
        self.source_path = node.source_path
        self.json_path = node.json_path
        self.source_root = node.source_root
        self.mtime_ns = node.mtime_ns
        self.size = node.size
        self.requires_output = node.requires_output
        self.output_path = node.output_path
        self.output_mtime_ns = node.output_mtime_ns
        self.output_check = node.output_check
        self.failed = bool(getattr(node, "failed", False))
        self.failure_message = getattr(node, "failure_message", None)
        self.is_scanning = scanning
        self.task_status = "failed" if self.failed else ""
        self.completed_ns = node.output_checked_ns
        self.parent = parent
        self.row = row
        self.children = [
            _CatalogItem(child, self, index, scanning=scanning, outputs_checking=outputs_checking)
            for index, child in enumerate(node.children)
        ]
        if self.kind == KIND_FOLDER:
            self.translated_count = sum(child.translated_count for child in self.children)
            self.failed_count = sum(child.failed_count for child in self.children)
            self.scanned_count = sum(child.scanned_count for child in self.children)
            self.checking_count = sum(child.checking_count for child in self.children)
            self.outputs_checking = bool(outputs_checking) and self.checking_count > 0
        elif self.kind == KIND_IMAGE:
            self.failed_count = 1 if self.failed else 0
            self.translated_count = int(self.is_translated)
            self.outputs_checking = bool(outputs_checking)
            self.checking_count = 1 if self.outputs_checking else 0
            self.scanned_count = 0 if self.outputs_checking else 1
        else:
            self.translated_count = node.translated_count
            self.failed_count = node.failed_count
            self.outputs_checking = False
            self.checking_count = 0
            self.scanned_count = 1

    @property
    def is_translated(self) -> bool:
        if self.kind == KIND_ARCHIVE:
            return self.translated_count > 0
        if self.kind != KIND_IMAGE:
            return False
        if self.failed or self.task_status in {"pending", "failed"}:
            return False
        if self.requires_output:
            return bool(self.output_path)
        if self.task_status == "translated":
            return True
        return bool(self.output_path or (self.json_path and not self.requires_output))

    @property
    def thumbnail_key(self) -> tuple:
        preview_ref = self.output_path or self.json_path or ""
        return (
            canonical_path_key(self.path),
            self.mtime_ns,
            self.size,
            canonical_path_key(preview_ref) if preview_ref else "",
            self.output_mtime_ns,
            self.output_check.version if self.output_check else None,
        )


class FileCatalogModel(QAbstractItemModel):
    """纯内存树模型；reset、导航和删除均不访问磁盘。"""

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._translate = getattr(parent, "_t", lambda key: "files" if key == "web_files" else key)
        self._roots: list[_CatalogItem] = []
        self._path_items: dict[str, _CatalogItem] = {}
        self._source_items: dict[str, list[_CatalogItem]] = {}
        self._image_items: list[_CatalogItem] = []
        self._thumbnails: OrderedDict[str, QPixmap] = OrderedDict()
        self._thumbnail_keys: dict[str, tuple] = {}
        self.snapshot = FileCatalogSnapshot.empty()
        self._task_active = False
        self._task_layout = None
        self._task_workflow = "normal"
        self._finishing_scan: int | None = None
        self._pending_overwrites: set[str] = set()
        self._early_completions: dict[str, CheckedOutput] = {}

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if column != 0 or row < 0:
            return QModelIndex()
        children = parent.internalPointer().children if parent.isValid() else self._roots
        if row >= len(children):
            return QModelIndex()
        return self.createIndex(row, column, children[row])

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        item = index.internalPointer()
        parent = item.parent
        if parent is None:
            return QModelIndex()
        return self.createIndex(parent.row, 0, parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.column() > 0:
            return 0
        return len(parent.internalPointer().children) if parent.isValid() else len(self._roots)

    def columnCount(self, _parent: QModelIndex = QModelIndex()) -> int:
        return 1

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)):
        if not index.isValid():
            return None
        item: _CatalogItem = index.internalPointer()
        if role == int(Qt.ItemDataRole.DisplayRole):
            name = os.path.basename(item.path) or item.path
            if item.kind == KIND_FOLDER:
                if item.is_scanning:
                    return f"{name} · {self._translate('Scanning...')}"
                if item.outputs_checking and item.file_count > 0:
                    if item.scanned_count > 0:
                        return f"{name} ({item.scanned_count}/{item.file_count} · {self._translate('Scanning...')})"
                    return f"{name} ({item.file_count} {self._translate('web_files')} · {self._translate('Scanning...')})"
                if item.translated_count > 0 or item.failed_count > 0:
                    return f"{name} ({item.translated_count}/{item.file_count})"
                return f"{name} ({item.file_count} {self._translate('web_files')})"
            return name
        if role == int(Qt.ItemDataRole.ToolTipRole):
            if item.failed and item.failure_message:
                return f"{item.path}\n{item.failure_message}"
            if item.kind == KIND_FOLDER and item.file_count > 0:
                if item.outputs_checking:
                    scan_label = self._translate("Scanning...").rstrip(".… ")
                    return f"{item.path}\n{scan_label} {item.scanned_count}/{item.file_count} ({item.translated_count})"
                summary = f"{item.path}\n{item.translated_count}/{item.file_count}"
                if item.failed_count > 0:
                    summary += f" ({self._translate('Failed')}: {item.failed_count})"
                return summary
            return item.path
        if role == PATH_ROLE:
            return item.path
        if role == KIND_ROLE:
            return item.kind
        if role == COUNT_ROLE:
            return item.file_count
        if role == NODE_ROLE:
            return item
        if role == THUMBNAIL_ROLE:
            return self._thumbnails.get(canonical_path_key(item.path))
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def show_scanning_folders(
        self, folders: tuple[FileCatalogNode, ...], *, keep_subtrees: bool = False,
    ) -> None:
        """Show new roots immediately without publishing incomplete pages to the editor."""
        roots = [item for item in self._roots if not item.is_scanning]
        # An already expanded child can be a former root when its parent is added.
        # Keep that subtree intact until the final snapshot replaces both roots.
        loaded = {canonical_path_key(item.path) for item in roots}

        def skip_loaded(item):
            item.children = [child for child in item.children if canonical_path_key(child.path) not in loaded]
            for child in item.children:
                skip_loaded(child)

        for node in folders:
            if canonical_path_key(node.path) in loaded:
                continue
            # A new drop initially has only root names. Retain the last known
            # children so a reset cannot discard their expansion or selection.
            known = self.item_for_path(node.path) if keep_subtrees else None
            if known is not None and known.is_scanning:
                roots.append(known)
                continue
            preview = _CatalogItem(node, row=len(roots), scanning=True)
            if loaded:
                skip_loaded(preview)
            roots.append(preview)
        if roots != self._roots:
            self.beginResetModel()
            self._roots = roots
            self._reindex()
            self.endResetModel()

    def set_snapshot(self, snapshot: FileCatalogSnapshot) -> None:
        final = getattr(snapshot, "output_verified", True)
        # A scan requested before a completion may finish after its signal. Keep
        # changes for the active task or the one scan still in flight when stopped.
        completed = {}
        if self._task_active or self._finishing_scan == snapshot.generation:
            # Key canonically so live items always supersede earlier entries even on case-insensitive paths.
            live_completions = dict(self._early_completions)
            for item in self._image_items:
                if item.task_status == "translated" and item.output_check:
                    live_completions[canonical_path_key(item.path)] = item.output_check
            completed = snapshot.unchanged_results(
                self.snapshot,
                live_completions,
                self._task_layout.source_versions if self._task_layout is not None else None,
                completion_time=lambda item: item.completed_ns,
            )
            if completed:
                stale = []
                for path, item in list(completed.items()):
                    if not item.still_current():
                        stale.append(path)
                        del completed[path]
                        if not final:
                            # Retain invalidated completions until the final verified snapshot
                            # arrives so an obsolete scan entry cannot revive a vanished save.
                            self._early_completions[canonical_path_key(path)] = item
                snapshot = snapshot.with_task_completions(completed, invalidated=stale)
        if final:
            self._early_completions.clear()
            self._finishing_scan = None
            if not self._task_active:
                self._task_layout = None
        self.beginResetModel()
        self.snapshot = snapshot
        outputs_checking = not final
        self._roots = [
            _CatalogItem(node, row=index, outputs_checking=outputs_checking)
            for index, node in enumerate(snapshot.roots)
        ]
        self._reindex()
        for path, previous in completed.items():
            item = self.item_for_path(path)
            if item and not item.failed:
                item.task_status = "translated"
                item.completed_ns = previous.completed_ns
                item.output_check = previous
        for key in self._pending_overwrites:
            item = self._path_items.get(key)
            if item and not item.failed:
                item.task_status = "pending"
        if self._pending_overwrites:
            self._recompute_all_folder_counts()
        retained_thumbnails: OrderedDict[str, QPixmap] = OrderedDict()
        retained_keys: dict[str, tuple] = {}
        for key, pixmap in self._thumbnails.items():
            item = self._path_items.get(key)
            if item is not None and self._thumbnail_keys.get(key) == item.thumbnail_key:
                retained_thumbnails[key] = pixmap
                retained_keys[key] = item.thumbnail_key
        self._thumbnails = retained_thumbnails
        self._thumbnail_keys = retained_keys
        self.endResetModel()

    def apply_scan_progress(self, update: CatalogProgressUpdate) -> bool:
        """Apply incremental per-folder/per-page scan results in place without resetting the model."""
        if (
            not isinstance(update, CatalogProgressUpdate)
            or update.generation != self.snapshot.generation
            or getattr(self.snapshot, "output_verified", True)
            or not update.pages
        ):
            return False

        roles = [
            NODE_ROLE,
            COUNT_ROLE,
            THUMBNAIL_ROLE,
            int(Qt.ItemDataRole.DisplayRole),
            int(Qt.ItemDataRole.ToolTipRole),
        ]
        touched_ancestors: set[_CatalogItem] = set()
        rows_by_parent: dict[_CatalogItem | None, list[int]] = {}
        changed_any = False

        for page in update.pages:
            item = self._path_items.get(canonical_path_key(page.path))
            if item is None or item.kind != KIND_IMAGE:
                continue

            was_checking = item.outputs_checking
            old_translated = item.translated_count
            item_changed = was_checking

            item.outputs_checking = False
            item.checking_count = 0
            item.scanned_count = 1

            preserve_live = (
                item.failed
                or item.task_status == "pending"
                or (item.task_status == "translated" and item.completed_ns >= page.output_checked_ns)
            )
            if not preserve_live:
                old_thumb_key = item.thumbnail_key
                if (
                    item.json_path != page.json_path
                    or item.output_path != page.output_path
                    or item.output_mtime_ns != page.output_mtime_ns
                    or item.output_check != page.output_check
                    or item.translated_count != page.translated_count
                ):
                    item_changed = True
                item.json_path = page.json_path
                item.output_path = page.output_path
                item.output_mtime_ns = page.output_mtime_ns
                item.output_check = page.output_check
                item.completed_ns = max(item.completed_ns, page.output_checked_ns)
                item.translated_count = page.translated_count
                if item.thumbnail_key != old_thumb_key:
                    item_key = canonical_path_key(item.path)
                    self._thumbnails.pop(item_key, None)
                    self._thumbnail_keys.pop(item_key, None)

            if not item_changed:
                continue

            changed_any = True
            rows_by_parent.setdefault(item.parent, []).append(item.row)

            delta_trans = item.translated_count - old_translated
            delta_check = -1 if was_checking else 0
            delta_scan = 1 if was_checking else 0
            if delta_trans or delta_check or delta_scan:
                ancestor = item.parent
                while ancestor is not None:
                    ancestor.translated_count += delta_trans
                    ancestor.checking_count = max(0, ancestor.checking_count + delta_check)
                    ancestor.scanned_count = min(ancestor.file_count, ancestor.scanned_count + delta_scan)
                    ancestor.outputs_checking = ancestor.checking_count > 0
                    touched_ancestors.add(ancestor)
                    ancestor = ancestor.parent

        if not changed_any:
            return False

        for parent, rows in rows_by_parent.items():
            rows.sort()
            siblings = parent.children if parent is not None else self._roots
            start = prev = rows[0]
            for row in rows[1:]:
                if row == prev + 1:
                    prev = row
                else:
                    self.dataChanged.emit(
                        self.createIndex(start, 0, siblings[start]),
                        self.createIndex(prev, 0, siblings[prev]),
                        roles,
                    )
                    start = prev = row
            self.dataChanged.emit(
                self.createIndex(start, 0, siblings[start]),
                self.createIndex(prev, 0, siblings[prev]),
                roles,
            )

        for folder in touched_ancestors:
            index = self.createIndex(folder.row, 0, folder)
            self.dataChanged.emit(index, index, roles)
        return True

    def _recompute_all_folder_counts(self) -> None:
        def visit(item: _CatalogItem) -> tuple[int, int]:
            if item.kind == KIND_FOLDER:
                translated = 0
                failed = 0
                for child in item.children:
                    c_trans, c_fail = visit(child)
                    translated += c_trans
                    failed += c_fail
                item.translated_count = translated
                item.failed_count = failed
                return translated, failed
            if item.kind == KIND_IMAGE:
                item.failed_count = 1 if item.failed else 0
                item.translated_count = 1 if item.is_translated else 0
                return item.translated_count, item.failed_count
            return item.translated_count, item.failed_count

        for root in self._roots:
            visit(root)

    def _emit_changes(self, items: list[_CatalogItem]) -> None:
        """Recalculate each touched folder once, from children towards roots."""
        if not items:
            return
        ancestors = {}
        for item in items:
            parent = item.parent
            depth = 0
            while parent is not None:
                if ancestors.get(parent, -1) >= depth:
                    break
                ancestors[parent] = depth
                depth += 1
                parent = parent.parent
        for parent in sorted(ancestors, key=ancestors.get):
            parent.translated_count = sum(child.translated_count for child in parent.children)
            parent.failed_count = sum(child.failed_count for child in parent.children)
        roles = [
            NODE_ROLE,
            COUNT_ROLE,
            THUMBNAIL_ROLE,
            int(Qt.ItemDataRole.DisplayRole),
            int(Qt.ItemDataRole.ToolTipRole),
        ]
        by_parent: dict[Optional[_CatalogItem], list[_CatalogItem]] = {}
        for node in (*items, *ancestors):
            by_parent.setdefault(node.parent, []).append(node)
        for group in by_parent.values():
            group.sort(key=lambda item: item.row)
            run_start = group[0]
            run_end = group[0]
            for node in group[1:]:
                if node.row == run_end.row:
                    continue
                if node.row == run_end.row + 1:
                    run_end = node
                    continue
                self.dataChanged.emit(
                    self.createIndex(run_start.row, 0, run_start),
                    self.createIndex(run_end.row, 0, run_end),
                    roles,
                )
                run_start = run_end = node
            self.dataChanged.emit(
                self.createIndex(run_start.row, 0, run_start),
                self.createIndex(run_end.row, 0, run_end),
                roles,
            )

    def _matching_items(self, path: str) -> list[_CatalogItem]:
        key = canonical_path_key(path)
        matches = list(self._source_items.get(key, ()))
        direct = self._path_items.get(key)
        if direct and direct.kind == KIND_IMAGE and direct not in matches:
            matches.append(direct)
        return matches

    @staticmethod
    def _same_optional_path(left: Optional[str], right: Optional[str]) -> bool:
        if left == right:
            return True
        if not left or not right:
            return False
        return canonical_path_key(left) == canonical_path_key(right)

    def _is_already_matching_translated(
        self,
        item: _CatalogItem,
        *,
        item_key: str,
        norm_output: Optional[str],
        norm_json: Optional[str],
        checked: CheckedOutput | None,
    ) -> bool:
        """Return True when applying this completion would be a strict no-op."""
        if (
            item.failed
            or item.outputs_checking
            or item.task_status == "pending"
            or item_key in self._pending_overwrites
        ):
            return False
        if not item.is_translated or item.translated_count != 1:
            return False
        if norm_output and not self._same_optional_path(item.output_path, norm_output):
            return False
        if norm_json and not self._same_optional_path(item.json_path, norm_json):
            return False
        if checked is None or item.output_check is None:
            return False
        if item.output_check.version != checked.version:
            return False
        if norm_output and item.output_mtime_ns != checked.output_mtime_ns:
            return False
        return True

    def mark_files_translated(
        self,
        entries: list[dict],
        *,
        snapshot: Optional[FileCatalogSnapshot] = None,
        evicted_thumbnail_keys: Optional[list[tuple]] = None,
    ) -> tuple[str, ...]:
        """批量增量更新匹配图片的已翻译路径、输出时间戳及父文件夹进度。"""
        if not entries:
            return ()
        text_export = self._task_workflow in {"export_original", "export_translation"}
        is_json_only = self._task_workflow == "translate_json_only"
        snapshot_entries: list[tuple[str, Optional[str], Optional[str], CheckedOutput | None]] = []
        changed_items: list[_CatalogItem] = []
        updated_paths: list[str] = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            source_path = entry.get("source_path")
            if not source_path:
                continue
            output_path = entry.get("output_path")
            json_path = entry.get("json_path")
            provided_check = entry.get("output_check")
            norm_json = os.path.abspath(json_path) if json_path else None
            norm_output = os.path.abspath(output_path) if output_path else None
            candidates = self._matching_items(source_path)
            requires_output = text_export or is_json_only or any(
                item.requires_output for item in candidates
            )
            if requires_output and not norm_output:
                continue

            is_skipped = bool(entry.get("skipped"))
            check_matches_paths = (
                isinstance(provided_check, CheckedOutput)
                and self._same_optional_path(provided_check.output_path, norm_output)
                and (
                    self._same_optional_path(provided_check.json_path, norm_json)
                    if not norm_output
                    else (
                        provided_check.json_path is None
                        or self._same_optional_path(provided_check.json_path, norm_json)
                    )
                )
            )
            # Memory-only no-op shortcut for incremental-skip notifications when worker
            # already captured a versioned CheckedOutput and every catalog item already
            # matches that exact translated state.
            if (
                is_skipped
                and candidates
                and check_matches_paths
                and all(
                    self._is_already_matching_translated(
                        item,
                        item_key=canonical_path_key(item.path),
                        norm_output=norm_output,
                        norm_json=norm_json,
                        checked=provided_check,
                    )
                    for item in candidates
                )
            ):
                continue

            has_usable_check = (
                isinstance(provided_check, CheckedOutput)
                and self._same_optional_path(provided_check.output_path, norm_output)
                and self._same_optional_path(provided_check.json_path, norm_json)
                and (
                    provided_check.project == (is_json_only or not norm_output)
                    if self._task_active
                    else (provided_check.project if not norm_output else True)
                )
            )
            if has_usable_check:
                checked = provided_check
                if norm_output:
                    effective_text = (
                        text_export
                        or checked.project
                        or (not self._task_active and requires_output)
                    )
                    is_image_output = (
                        not effective_text
                        and os.path.splitext(norm_output)[1].lower() in SUPPORTED_IMAGE_EXTENSIONS
                    )
                    if self._task_layout is not None:
                        if is_image_output:
                            if self._task_layout.verified_images.get(canonical_path_key(norm_output)) != checked.version:
                                if not valid_output(
                                    norm_output,
                                    text_output=False,
                                    layout=self._task_layout,
                                    verified_only=True,
                                ):
                                    continue
                        elif getattr(self._task_layout, "_before", None):
                            if not valid_output(
                                norm_output,
                                text_output=effective_text,
                                layout=self._task_layout,
                                verified_only=True,
                            ):
                                continue
                    elif is_image_output:
                        cached_ok = _readable_image.peek(norm_output, checked.version)
                        if cached_ok is False:
                            continue
                        if cached_ok is None and not valid_output(
                            norm_output,
                            text_output=False,
                            fast_image_check=True,
                        ):
                            continue
                if not checked.still_current():
                    continue
            else:
                checked = CheckedOutput.capture(
                    norm_output,
                    time.perf_counter_ns(),
                    json_path=norm_json,
                    project=is_json_only,
                )
                if norm_output and not valid_output(
                    norm_output,
                    text_output=text_export or (not self._task_active and requires_output),
                    layout=self._task_layout,
                    verified_only=self._task_layout is not None,
                ):
                    continue
                if (norm_output or norm_json) and (not checked or not checked.still_current()):
                    continue

            if is_skipped and candidates and all(
                self._is_already_matching_translated(
                    item,
                    item_key=canonical_path_key(item.path),
                    norm_output=norm_output,
                    norm_json=norm_json,
                    checked=checked,
                )
                for item in candidates
            ):
                continue

            if not candidates and self._task_active and self._task_layout is not None:
                # A task can start and save pages before the first catalog arrives.
                key = canonical_path_key(source_path)
                if key in self._task_layout.source_versions and checked:
                    self._early_completions[key] = checked
                    self._pending_overwrites.discard(key)
                    updated_paths.append(source_path)
                continue

            item_updated = False
            for item in candidates:
                item_key = canonical_path_key(item.path)
                if is_skipped and self._is_already_matching_translated(
                    item,
                    item_key=item_key,
                    norm_output=norm_output,
                    norm_json=norm_json,
                    checked=checked,
                ):
                    continue
                if evicted_thumbnail_keys is not None:
                    evicted_thumbnail_keys.append(item.thumbnail_key)
                if norm_json:
                    item.json_path = norm_json
                if norm_output:
                    item.output_path = norm_output
                    item.output_mtime_ns = checked.output_mtime_ns
                item.output_check = checked
                item.failed = False
                item.failure_message = None
                item.failed_count = 0
                self._thumbnails.pop(item_key, None)
                self._thumbnail_keys.pop(item_key, None)
                self._early_completions.pop(item_key, None)
                item.task_status = "translated"
                item.completed_ns = checked.completed_ns if checked else time.perf_counter_ns()
                item.translated_count = 1
                self._pending_overwrites.discard(item_key)
                updated_paths.append(item.path)
                changed_items.append(item)
                item_updated = True
            if item_updated:
                self._early_completions.pop(canonical_path_key(source_path), None)
                snapshot_entries.append((source_path, norm_output, norm_json, checked))

        if changed_items:
            self._emit_changes(changed_items)
        if snapshot is not None:
            self.snapshot = snapshot
        elif snapshot_entries:
            self.snapshot = self.snapshot.with_files_translated(
                snapshot_entries,
                skip_output_check=True,
            )
        return tuple(updated_paths)

    def mark_file_translated(
        self,
        source_path: str,
        *,
        output_path: Optional[str] = None,
        json_path: Optional[str] = None,
        snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        """增量更新模型中匹配图片的已翻译路径、输出时间戳及父文件夹进度。"""
        if not source_path:
            return ()
        return self.mark_files_translated(
            [
                {
                    "source_path": source_path,
                    "output_path": output_path,
                    "json_path": json_path,
                }
            ],
            snapshot=snapshot,
        )

    def mark_file_failed(
        self,
        source_path: str,
        error_message: Optional[str] = None,
        *,
        snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        return self.mark_failures({source_path: error_message or ""}, snapshot=snapshot)

    def mark_failures(
        self, failures: dict[str, str], *, snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        changed = []
        for path, message in failures.items():
            if not path:
                continue
            self._early_completions.pop(canonical_path_key(path), None)
            for item in self._matching_items(path):
                item.failed = True
                item.failure_message = message.strip() or None
                item.failed_count = 1
                item.task_status = "failed"
                item.translated_count = 0
                changed.append(item)
        self.snapshot = snapshot if snapshot is not None else self.snapshot.with_failures(failures)
        self._emit_changes(changed)
        return tuple(item.path for item in changed)

    def clear_failure_states(self) -> None:
        """清除列表中所有失败状态标记。"""
        changed_items: list[_CatalogItem] = []
        for item in self._image_items:
            if item.failed or item.task_status == "failed":
                item.failed = False
                item.failure_message = None
                item.failed_count = 0
                if item.task_status == "failed":
                    item.task_status = ""
                item.translated_count = 1 if item.is_translated else 0
                changed_items.append(item)
        self.snapshot = self.snapshot.without_failures(item.path for item in changed_items)
        self._emit_changes(changed_items)

    def prepare_for_task_run(
        self,
        source_paths: Optional[list[str]] = None,
        *,
        overwrite: bool = False,
        output_layout: OutputLayout | None = None,
        workflow_mode: str = "normal",
    ) -> None:
        """新任务启动时清理旧失败状态；若覆盖输出，将本轮待处理文件置为进行中待翻译状态。"""
        self._task_active = True
        self._task_layout = output_layout
        self._task_workflow = workflow_mode
        self._finishing_scan = None
        self._early_completions.clear()
        self._pending_overwrites = {
            canonical_path_key(path) for path in (source_paths or self.image_paths()) if path
        } if overwrite else set()
        changed_items: list[_CatalogItem] = []
        cleared = []
        for item in self._image_items:
            item_changed = False
            if item.failed or item.task_status == "failed":
                item.failed = False
                item.failure_message = None
                item.failed_count = 0
                item.task_status = ""
                cleared.append(item.path)
                item_changed = True
            if overwrite and canonical_path_key(item.path) in self._pending_overwrites:
                if item.task_status != "pending":
                    item.task_status = "pending"
                    item_changed = True
            elif item.task_status in {"pending", "translated"}:
                item.task_status = ""
                item_changed = True

            new_trans = 1 if item.is_translated else 0
            if new_trans != item.translated_count:
                item.translated_count = new_trans
                item_changed = True
            if item_changed:
                changed_items.append(item)

        if cleared:
            self.snapshot = self.snapshot.without_failures(cleared)
        self._emit_changes(changed_items)

    def finish_task_run(self, *, scan_generation: int | None = None) -> None:
        """Release pending pages, keeping saves only for a scan already in progress."""
        self._task_active = False
        self._task_workflow = "normal"
        self._finishing_scan = scan_generation
        if scan_generation is None:
            self._task_layout = None
            self._early_completions.clear()
        self._pending_overwrites.clear()
        changed = []
        for item in self._image_items:
            if item.task_status == "pending":
                item.task_status = ""
                item.translated_count = int(item.is_translated)
                changed.append(item)
        self._emit_changes(changed)

    def sync_output_paths(self, output_by_source: dict[str, str | CheckedOutput]) -> tuple[str, ...]:
        """Only confirmed backend success may supersede a failure, never a disk poll."""
        accepted = {}
        changed = []
        for source, output in output_by_source.items():
            if not source or not output:
                continue
            candidates = [item for item in self._matching_items(source) if not item.failed]
            if not candidates:
                continue
            if isinstance(output, CheckedOutput):
                checked = output
            else:
                checked = CheckedOutput.capture(os.path.abspath(output), time.perf_counter_ns())
                if not checked or not valid_output(
                    output, text_output=any(item.requires_output for item in candidates),
                    layout=self._task_layout, verified_only=self._task_layout is not None,
                ):
                    continue
            target = checked.output_path
            if not target:
                continue
            # Only new state needs a final version check. Never decode pixels on the UI thread.
            candidates = [
                item for item in candidates if item.completed_ns <= checked.completed_ns
                and not (
                    item.is_translated and item.output_path == target
                    and item.output_check and item.output_check.version == checked.version
                )
            ]
            if not candidates or not checked.still_current():
                continue
            for item in candidates:
                item.output_path = target
                item.output_mtime_ns = checked.output_mtime_ns
                item.output_check = checked
                item_key = canonical_path_key(item.path)
                self._thumbnails.pop(item_key, None)
                self._thumbnail_keys.pop(item_key, None)
                self._early_completions.pop(item_key, None)
                item.task_status = "translated"
                item.completed_ns = checked.completed_ns
                item.translated_count = 1
                self._pending_overwrites.discard(item_key)
                accepted[item.path] = checked
                changed.append(item)
        if accepted:
            self.snapshot = self.snapshot.with_task_completions(accepted)
            self._emit_changes(changed)
        return tuple(item.path for item in changed)

    def clear(self) -> None:
        self.set_snapshot(FileCatalogSnapshot.empty(self.snapshot.generation + 1))

    def _reindex(self) -> None:
        self._path_items.clear()
        self._source_items.clear()
        self._image_items.clear()

        def visit(item: _CatalogItem) -> None:
            key = canonical_path_key(item.path)
            self._path_items[key] = item
            if item.kind == KIND_IMAGE:
                self._image_items.append(item)
                if item.source_path:
                    src_key = key if item.source_path == item.path else canonical_path_key(item.source_path)
                    self._source_items.setdefault(src_key, []).append(item)
            for row, child in enumerate(item.children):
                child.parent = item
                child.row = row
                visit(child)

        for row, root in enumerate(self._roots):
            root.parent = None
            root.row = row
            visit(root)

    def item_for_path(self, path: str) -> Optional[_CatalogItem]:
        return self._path_items.get(canonical_path_key(path))

    def index_for_path(self, path: str) -> QModelIndex:
        item = self.item_for_path(path)
        return self.createIndex(item.row, 0, item) if item is not None else QModelIndex()

    def image_paths(self) -> tuple[str, ...]:
        return tuple(item.path for item in self._image_items)

    def visible_paths(self, expanded: set[str] | None = None) -> tuple[str, ...]:
        """按树顺序返回可见路径，只访问已展开文件夹的子项。"""
        expanded = expanded or set()
        paths: list[str] = []

        def visit(item: _CatalogItem) -> None:
            paths.append(item.path)
            if item.kind == KIND_FOLDER and canonical_path_key(item.path) in expanded:
                for child in item.children:
                    visit(child)

        for root in self._roots:
            visit(root)
        return tuple(paths)

    def set_thumbnail(
        self,
        path: str,
        pixmap: QPixmap,
        expected_key: Optional[tuple] = None,
    ) -> bool:
        item = self.item_for_path(path)
        if item is None:
            return False
        if expected_key is not None and item.thumbnail_key != expected_key:
            return False
        key = canonical_path_key(path)
        if self._thumbnails.get(key) is pixmap:
            self._thumbnail_keys[key] = item.thumbnail_key
            self._thumbnails.move_to_end(key)
            return True
        # Do not retain every pixmap ever viewed after the shared cache evicts it.
        self._thumbnails[key] = pixmap
        self._thumbnail_keys[key] = item.thumbnail_key
        self._thumbnails.move_to_end(key)
        if len(self._thumbnails) > _THUMBNAIL_LIMIT:
            evicted_key, _ = self._thumbnails.popitem(last=False)
            self._thumbnail_keys.pop(evicted_key, None)
        index = self.createIndex(item.row, 0, item)
        self.dataChanged.emit(index, index, [THUMBNAIL_ROLE])
        return True

    def remove_path(self, path: str) -> tuple[str, ...]:
        target = self.item_for_path(path)
        if target is None:
            return ()

        # 连同删除后变空的祖先一起移除，保留其余节点的索引和展开状态。
        # 扫描中所有预览节点的页数都为 0，不能据此判定父文件夹已空。
        while (
            target.parent is not None
            and not target.is_scanning
            and target.parent.file_count == target.file_count
        ):
            target = target.parent

        removed: list[str] = []

        def collect(item: _CatalogItem) -> None:
            removed.append(item.path)
            for child in item.children:
                collect(child)

        collect(target)
        parent = target.parent
        siblings = parent.children if parent is not None else self._roots
        parent_index = self.createIndex(parent.row, 0, parent) if parent is not None else QModelIndex()
        self.beginRemoveRows(parent_index, target.row, target.row)
        siblings.pop(target.row)
        ancestor = parent
        while ancestor is not None:
            ancestor.file_count -= target.file_count
            ancestor.translated_count = sum(child.translated_count for child in ancestor.children)
            ancestor.failed_count = sum(child.failed_count for child in ancestor.children)
            ancestor.scanned_count = sum(child.scanned_count for child in ancestor.children)
            ancestor.checking_count = sum(child.checking_count for child in ancestor.children)
            ancestor.outputs_checking = ancestor.checking_count > 0
            ancestor = ancestor.parent
        for removed_path in removed:
            removed_key = canonical_path_key(removed_path)
            self._thumbnails.pop(removed_key, None)
            self._thumbnail_keys.pop(removed_key, None)
        self._reindex()
        self.endRemoveRows()
        while parent is not None:
            index = self.createIndex(parent.row, 0, parent)
            self.dataChanged.emit(index, index, [int(Qt.ItemDataRole.DisplayRole), COUNT_ROLE])
            parent = parent.parent
        return tuple(removed)


class FileCatalogDelegate(QStyledItemDelegate):
    remove_requested = pyqtSignal(str)
    ROW_HEIGHT = 56
    ICON_SIZE = 40
    CLOSE_SIZE = 28

    def __init__(self, parent: Optional[QObject] = None, translate=None):
        super().__init__(parent)
        self._translate = translate or (lambda key: key)
        self._remove_enabled = True

    def set_remove_enabled(self, enabled: bool) -> None:
        self._remove_enabled = bool(enabled)
        parent = self.parent()
        if parent is not None and hasattr(parent, "viewport"):
            parent.viewport().update()

    def sizeHint(self, _option: QStyleOptionViewItem, _index: QModelIndex) -> QSize:
        return QSize(120, self.ROW_HEIGHT)

    @classmethod
    def _close_rect(cls, rect: QRect) -> QRect:
        return QRect(
            rect.right() - cls.CLOSE_SIZE - 8,
            rect.center().y() - cls.CLOSE_SIZE // 2,
            cls.CLOSE_SIZE,
            cls.CLOSE_SIZE,
        )

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        rect = option.rect.adjusted(4, 3, -4, -3)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            color = themeColor() if selected else QColor(127, 127, 127)
            color.setAlpha(40 if selected else 14)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 8, 8)

        kind = index.data(KIND_ROLE)
        pixmap = index.data(THUMBNAIL_ROLE)
        icon_rect = QRect(rect.left() + 8, rect.center().y() - 20, self.ICON_SIZE, self.ICON_SIZE)
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            pixmap = pixmap.scaled(icon_rect.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            target = QRect(
                icon_rect.center().x() - pixmap.width() // 2,
                icon_rect.center().y() - pixmap.height() // 2,
                pixmap.width(),
                pixmap.height(),
            )
            painter.drawPixmap(target, pixmap)
        else:
            if kind == KIND_FOLDER:
                icon = FIF.FOLDER
            elif kind == KIND_ARCHIVE:
                icon = FIF.ZIP_FOLDER
            else:
                icon = FIF.DOCUMENT
            icon.render(
                painter,
                QRect(icon_rect.center().x() - 16, icon_rect.center().y() - 16, 32, 32),
            )

        close_rect = self._close_rect(rect)
        text_rect = QRect(
            icon_rect.right() + 10,
            rect.top(),
            max(1, close_rect.left() - icon_rect.right() - 18),
            rect.height(),
        )
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        metrics = QFontMetrics(option.font)
        painter.setFont(option.font)
        dark = isDarkTheme()
        painter.setPen(QColor(255, 255, 255) if dark else QColor(31, 31, 31))
        node = index.data(NODE_ROLE)
        if kind in {KIND_IMAGE, KIND_ARCHIVE} and node is not None:
            title_rect = QRect(text_rect.left(), rect.top(), text_rect.width(), 22)
            painter.drawText(
                title_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, title_rect.width()),
            )
            if node.failed:
                status = "Failed"
                status_color = QColor("#F87171" if dark else "#DC2626")
            elif node.is_translated:
                status = "Translated"
                status_color = QColor("#6BCB77" if dark else "#0F9D58")
            elif getattr(node, "outputs_checking", False):
                status = "Scanning..."
                status_color = QColor(255, 255, 255, 150) if dark else QColor(0, 0, 0, 130)
            else:
                status = "Untranslated"
                status_color = QColor(255, 255, 255, 150) if dark else QColor(0, 0, 0, 130)
            status_rect = QRect(text_rect.left(), rect.top() + 23, text_rect.width(), 18)
            dot_rect = QRect(status_rect.left(), status_rect.center().y() - 3, 6, 6)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(status_color)
            painter.drawEllipse(dot_rect)
            painter.setPen(status_color)
            painter.drawText(
                status_rect.adjusted(12, 0, 0, 0),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self._translate(status),
            )
        else:
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, text_rect.width()),
            )

        painter.save()
        if not self._remove_enabled:
            painter.setOpacity(0.35)
        if hovered or selected:
            FIF.CLOSE.render(
                painter,
                QRect(close_rect.center().x() - 8, close_rect.center().y() - 8, 16, 16),
            )
        painter.restore()
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        if event.type() not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            return False
        if not isinstance(event, QMouseEvent) or event.button() != Qt.MouseButton.LeftButton:
            return False
        rect = option.rect.adjusted(4, 3, -4, -3)
        if not self._close_rect(rect).contains(event.position().toPoint()):
            return False
        if not self._remove_enabled:
            return True
        if event.type() == QEvent.Type.MouseButtonRelease:
            path = index.data(PATH_ROLE)
            if isinstance(path, str):
                self.remove_requested.emit(path)
        return True


class FileListView(TreeView):
    """主页和编辑器共用的虚拟化文件树。"""

    file_remove_requested = pyqtSignal(str)
    file_selected = pyqtSignal(str)
    files_dropped = pyqtSignal(list)
    _THUMBNAIL_CACHE_SIZE = _THUMBNAIL_LIMIT
    _UI_COALESCE_MS = 16
    _thumbnail_cache: OrderedDict[tuple, QPixmap] = OrderedDict()

    def __init__(
        self,
        model=None,
        parent=None,
        *,
        data_service: Optional[FileListDataService] = None,
        thumbnail_size: int = 40,
    ):
        super().__init__(parent)
        self._emit_selection_on_click = True
        self.legacy_model = model
        self.catalog_model = model if isinstance(model, FileCatalogModel) else FileCatalogModel(self)
        self.setModel(self.catalog_model)
        self._delegate = FileCatalogDelegate(self, self._t)
        self.setItemDelegate(self._delegate)

        self.setHeaderHidden(True)
        self.setIndentation(12)
        self.setRootIsDecorated(True)
        self.setAnimated(False)
        self.setUniformRowHeights(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(TreeView.ScrollMode.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self.setDragEnabled(False)

        self._data_service = data_service or _catalog_service()
        self._thumbnail_size = thumbnail_size
        self._channel = f"file-list-view-{id(self)}"
        self._expected_catalog_generation = 0
        self._applied_final_generation: Optional[int] = None
        self._view_generation = 0
        self._sources: list[str] = []
        self._source_keys: set[str] = set()
        self._excluded_folders: set[str] = set()
        self._excluded_files: set[str] = set()
        self._expanded_keys: set[str] = set()
        self._restore_selected_path: Optional[str] = None
        self._restore_selected_paths: list[str] = []
        self._restore_top_path: Optional[str] = None
        self._restore_top_offset = 0
        self._restore_scroll_value = 0
        self._thumbnail_update_scheduled = False
        self._thumbnail_pending: set[tuple[int, tuple]] = set()
        self._thumbnail_bridge = _ThumbnailBridge(self)

        self.empty_hint_label = StrongBodyLabel(self._empty_state_text(), self.viewport())
        self.empty_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint_label.setWordWrap(True)
        self.empty_hint_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._set_empty_hint_color()
        self._state = "empty"

        self._delegate.remove_requested.connect(self.file_remove_requested)
        self.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnail_loads)
        self.expanded.connect(self._schedule_visible_thumbnail_loads)
        self.collapsed.connect(self._schedule_visible_thumbnail_loads)
        self._thumbnail_bridge.loaded.connect(
            self._on_thumbnail_loaded,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._data_service.loading.connect(
            self._on_catalog_loading,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._data_service.preliminary_ready.connect(
            self._on_catalog_preliminary,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._data_service.progress_ready.connect(
            self._on_catalog_progress,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._data_service.snapshot_ready.connect(
            self._on_catalog_ready,
            type=Qt.ConnectionType.QueuedConnection,
        )
        self._data_service.error.connect(
            self._on_catalog_error,
            type=Qt.ConnectionType.QueuedConnection,
        )
        service = self._data_service
        channel = self._channel
        self.destroyed.connect(lambda _obj=None: service.cancel(channel))
        self._sync_empty_state_overlay()

    def set_remove_enabled(self, enabled: bool) -> None:
        """Enable or disable the per-item remove affordance without disabling selection."""
        self._delegate.set_remove_enabled(enabled)

    def _t(self, key: str, **kwargs) -> str:
        try:
            from services import get_i18n_manager

            manager = get_i18n_manager()
            if manager is not None:
                return manager.translate(key, **kwargs)
        except Exception:
            pass
        return key

    def _empty_state_text(self) -> str:
        return self._t("Drag and drop files or folders here\nor click the buttons above to add")

    def _set_empty_hint_color(self, *, error: bool = False) -> None:
        if error:
            self.empty_hint_label.setTextColor(QColor("#D13438"), QColor("#FF7B7B"))
            return
        self.empty_hint_label.setTextColor(
            QColor(0, 0, 0, 130),
            QColor(255, 255, 255, 150),
        )

    def refresh_empty_state_text(self) -> None:
        if self._state == "empty":
            self.empty_hint_label.setText(self._empty_state_text())
        self._sync_empty_state_overlay()
        self.viewport().update()

    def _capture_view_state(self) -> None:
        self._expanded_keys = set()

        def visit(parent: QModelIndex = QModelIndex()) -> None:
            for row in range(self.catalog_model.rowCount(parent)):
                index = self.catalog_model.index(row, 0, parent)
                if self.isExpanded(index):
                    path = index.data(PATH_ROLE)
                    if isinstance(path, str):
                        self._expanded_keys.add(canonical_path_key(path))
                visit(index)

        visit()
        current_path = self.currentIndex().data(PATH_ROLE)
        self._restore_selected_path = current_path if isinstance(current_path, str) else None
        self._restore_selected_paths = [
            index.data(PATH_ROLE) for index in self.selectionModel().selectedRows()
            if isinstance(index.data(PATH_ROLE), str)
        ]
        self._capture_scroll_position()

    def _capture_scroll_position(self) -> None:
        top_index = self.indexAt(QPoint(self.viewport().width() // 2, 0))
        top_path = top_index.data(PATH_ROLE)
        self._restore_top_path = top_path if isinstance(top_path, str) else None
        self._restore_top_offset = self.visualRect(top_index).top() if top_index.isValid() else 0
        self._restore_scroll_value = self.verticalScrollBar().value()

    def _restore_scroll_position(self) -> None:
        # 先更新布局和滚动范围，避免重置模型后的旧范围把位置截成 0。
        self.doItemsLayout()
        scroll_bar = self.verticalScrollBar()
        top_index = (
            self.catalog_model.index_for_path(self._restore_top_path)
            if self._restore_top_path else QModelIndex()
        )
        if top_index.isValid() and self.visualRect(top_index).isValid():
            scroll_bar.setValue(
                scroll_bar.value() + self.visualRect(top_index).top() - self._restore_top_offset
            )
        else:
            # 顶部项目恰好被移除时，留在原来的滚动位置（末尾由 Qt 自动限位）。
            scroll_bar.setValue(self._restore_scroll_value)

    def _restore_view_state(self) -> None:
        for key in self._expanded_keys:
            item = self.catalog_model._path_items.get(key)
            if item is not None:
                self.expand(self.catalog_model.createIndex(item.row, 0, item))
        with QSignalBlocker(self.selectionModel()):
            for path in self._restore_selected_paths:
                index = self.catalog_model.index_for_path(path)
                if index.isValid():
                    self.selectionModel().select(index, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        if self._restore_selected_path:
            index = self.catalog_model.index_for_path(self._restore_selected_path)
            if index.isValid():
                # 恢复选择不应再次触发打开编辑器，也不应滚回远处的选中项。
                with QSignalBlocker(self.selectionModel()):
                    self.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._restore_scroll_position()

    def set_loading(self, text: Optional[str] = None, *, keep_items: bool = False) -> None:
        if self._state != "loading" or self.catalog_model.rowCount():
            self._capture_view_state()
        self._view_generation += 1
        self._thumbnail_pending.clear()
        if not keep_items:
            self.catalog_model.clear()
        self._state = "loading"
        self._set_empty_hint_color()
        self.empty_hint_label.setText(text or self._t("正在加载文件列表..."))
        self._sync_empty_state_overlay()

    def set_snapshot(self, snapshot: FileCatalogSnapshot) -> None:
        if self.catalog_model.rowCount():
            self._capture_view_state()
        self._view_generation += 1
        self._thumbnail_pending.clear()
        self.catalog_model.set_snapshot(snapshot)
        self._sources = list(snapshot.sources)
        self._source_keys = {canonical_path_key(path) for path in self._sources}
        self._excluded_folders = {canonical_path_key(path) for path in snapshot.excluded_folders}
        self._excluded_files = {canonical_path_key(path) for path in snapshot.excluded_files}
        self.setRootIsDecorated(any(node.kind == KIND_FOLDER for node in snapshot.roots))
        self._state = "empty" if not snapshot.roots else "ready"
        self._set_empty_hint_color()
        self.empty_hint_label.setText(self._empty_state_text())
        self._restore_view_state()
        self._sync_empty_state_overlay()
        self._schedule_visible_thumbnail_loads()

    def set_error(self, message: str) -> None:
        self._view_generation += 1
        self._thumbnail_pending.clear()
        self.catalog_model.clear()
        self._state = "error"
        self._set_empty_hint_color(error=True)
        self.empty_hint_label.setText(message)
        self._sync_empty_state_overlay()

    @pyqtSlot(str, int)
    def _on_catalog_loading(self, channel: str, generation: int) -> None:
        if channel != self._channel or generation < self._expected_catalog_generation:
            return
        self._expected_catalog_generation = generation
        self.set_loading()

    def apply_scan_progress(self, update: object) -> bool:
        if not self.catalog_model.apply_scan_progress(update):
            return False
        self._schedule_visible_thumbnail_loads()
        self.viewport().update()
        return True

    @pyqtSlot(str, int, object)
    def _on_catalog_preliminary(self, channel: str, generation: int, snapshot: object) -> None:
        if (
            channel == self._channel
            and generation == self._expected_catalog_generation
            and self._applied_final_generation != generation
        ):
            self.set_snapshot(snapshot)

    @pyqtSlot(str, int, object)
    def _on_catalog_progress(self, channel: str, generation: int, update: object) -> None:
        if (
            channel == self._channel
            and generation == self._expected_catalog_generation
            and self._applied_final_generation != generation
        ):
            self.apply_scan_progress(update)

    @pyqtSlot(str, int, object)
    def _on_catalog_ready(self, channel: str, generation: int, snapshot: object) -> None:
        if channel == self._channel and generation == self._expected_catalog_generation:
            self._applied_final_generation = generation
            self.set_snapshot(snapshot)

    @pyqtSlot(str, int, str)
    def _on_catalog_error(self, channel: str, generation: int, message: str) -> None:
        if channel == self._channel and generation == self._expected_catalog_generation:
            self.set_error(message)

    def _request_snapshot(self) -> None:
        self._expected_catalog_generation = self._data_service.request_snapshot(
            self._channel,
            tuple(self._sources),
            tuple(self._excluded_folders),
            tuple(self._excluded_files),
        )

    def add_files(self, file_paths: list[str]) -> None:
        changed = False
        for path in file_paths:
            if not path:
                continue
            normalized = os.path.abspath(os.path.normpath(path))
            key = canonical_path_key(normalized)
            if key in self._source_keys:
                continue
            self._source_keys.add(key)
            self._sources.append(normalized)
            changed = True
        if changed:
            self._request_snapshot()

    def add_files_from_tree(self, folder_tree: dict) -> None:
        """旧接口适配：只取树根并交给后台全量扫描；新调用应直接 set_snapshot。"""
        if not folder_tree:
            self.set_snapshot(FileCatalogSnapshot.empty())
            return
        folders = {canonical_path_key(path): os.path.abspath(os.path.normpath(path)) for path in folder_tree}
        roots = []
        for key, path in folders.items():
            parent = os.path.dirname(key)
            is_root = True
            while parent and parent != os.path.dirname(parent):
                if parent in folders:
                    is_root = False
                    break
                parent = os.path.dirname(parent)
            if is_root:
                roots.append(path)
        self._sources = sorted(roots, key=natural_sort_key)
        self._source_keys = {canonical_path_key(path) for path in self._sources}
        self._request_snapshot()

    def add_files_with_tree(self, file_paths: list[str], folder_map: Optional[dict] = None) -> None:
        del folder_map
        self.add_files(file_paths)

    def remove_file(self, file_path: str) -> None:
        item = self.catalog_model.item_for_path(file_path)
        kind = item.kind if item is not None else None
        key = canonical_path_key(file_path)
        if key in self._source_keys:
            self._source_keys.remove(key)
            self._sources = [path for path in self._sources if canonical_path_key(path) != key]
            if kind == KIND_FOLDER:
                self._excluded_folders = {
                    excluded for excluded in self._excluded_folders
                    if not (excluded == key or excluded.startswith(key + os.sep))
                }
                self._excluded_files = {
                    excluded for excluded in self._excluded_files
                    if not excluded.startswith(key + os.sep)
                }
        elif kind == KIND_FOLDER:
            self._excluded_folders.add(key)
        else:
            self._excluded_files.add(key)

        self._capture_scroll_position()
        with QSignalBlocker(self.selectionModel()):
            removed = self.catalog_model.remove_path(file_path)
        self._restore_scroll_position()
        removed_keys = {canonical_path_key(path) for path in removed}
        for cache_key in tuple(self._thumbnail_cache):
            if cache_key[0] in removed_keys:
                self._thumbnail_cache.pop(cache_key, None)
        self._sync_empty_state_overlay()
        self._schedule_visible_thumbnail_loads()

    def clear(self, clear_cache: bool = False) -> None:
        self._data_service.cancel(self._channel)
        self._expected_catalog_generation += 1
        self._applied_final_generation = None
        self._view_generation += 1
        self._sources.clear()
        self._source_keys.clear()
        self._excluded_folders.clear()
        self._excluded_files.clear()
        self._thumbnail_pending.clear()
        self._expanded_keys.clear()
        self._restore_selected_path = None
        self._restore_selected_paths.clear()
        self._restore_top_path = None
        self._restore_top_offset = 0
        self._restore_scroll_value = 0
        self.catalog_model.clear()
        if clear_cache:
            self._thumbnail_cache.clear()
        self._state = "empty"
        self._set_empty_hint_color()
        self.empty_hint_label.setText(self._empty_state_text())
        self._sync_empty_state_overlay()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_empty_state_overlay()
        self._schedule_visible_thumbnail_loads()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._schedule_visible_thumbnail_loads()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.catalog_model.rowCount() != 0:
            return
        painter = QPainter(self.viewport())
        pen = QPen(QColor(127, 127, 127, 105), 1.5, Qt.PenStyle.DashLine)
        pen.setDashPattern([6, 4])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(self.viewport().rect().adjusted(16, 16, -16, -16), 12, 12)

    def _sync_empty_state_overlay(self) -> None:
        empty = self.catalog_model.rowCount() == 0
        self.empty_hint_label.setVisible(empty)
        if empty:
            self.empty_hint_label.setGeometry(self.viewport().rect().adjusted(20, 20, -20, -20))
            self.empty_hint_label.raise_()
        self.viewport().update()

    def _on_selection_changed(self, *_args) -> None:
        if not self._emit_selection_on_click:
            return
        index = self.currentIndex()
        if index.isValid() and index.data(KIND_ROLE) == KIND_IMAGE:
            path = index.data(PATH_ROLE)
            if isinstance(path, str):
                self.file_selected.emit(path)

    def _schedule_visible_thumbnail_loads(self, *_args) -> None:
        if self._thumbnail_update_scheduled:
            return
        self._thumbnail_update_scheduled = True
        _single_shot(self._UI_COALESCE_MS, self, self._load_visible_thumbnails)

    def _load_visible_thumbnails(self) -> None:
        self._thumbnail_update_scheduled = False
        if not self.isVisible() or self.catalog_model.rowCount() == 0:
            return
        index = self.indexAt(QPoint(4, 1))
        if not index.isValid():
            index = self.catalog_model.index(0, 0)
        while index.isValid():
            rect = self.visualRect(index)
            if rect.top() > self.viewport().height():
                break
            if rect.bottom() >= 0 and index.data(KIND_ROLE) == KIND_IMAGE:
                self._request_thumbnail(index)
            index = self.indexBelow(index)

    def _request_thumbnail(self, index: QModelIndex) -> None:
        global _thumbnail_executor
        item = index.data(NODE_ROLE)
        if not isinstance(item, _CatalogItem) or _thumbnail_executor is None:
            return
        cache_key = (*item.thumbnail_key, self._thumbnail_size)
        cached = self._thumbnail_cache.get(cache_key)
        if cached is not None:
            self._thumbnail_cache.move_to_end(cache_key)
            self.catalog_model.set_thumbnail(item.path, cached)
            return
        pending_key = (self._view_generation, cache_key)
        if pending_key in self._thumbnail_pending:
            return
        self._thumbnail_pending.add(pending_key)

        bridge_ref = weakref.ref(self._thumbnail_bridge)
        generation = self._view_generation
        future = _thumbnail_executor.submit(
            _load_thumbnail_worker,
            item.path,
            self._thumbnail_size,
            item.output_path,
            item.json_path,
            item.output_check,
        )

        def done(completed: Future, token=generation, key=cache_key, path=item.path) -> None:
            try:
                _loaded_path, image = completed.result()
            except Exception:
                image = QImage()
            bridge = bridge_ref()
            if bridge is not None:
                try:
                    bridge.loaded.emit(token, key, path, image)
                except RuntimeError:
                    pass

        future.add_done_callback(done)

    @pyqtSlot(int, object, str, object)
    def _on_thumbnail_loaded(self, generation: int, cache_key: object, path: str, image: object) -> None:
        pending_key = (generation, cache_key)
        self._thumbnail_pending.discard(pending_key)
        if generation != self._view_generation or not isinstance(image, QImage) or image.isNull():
            return
        item = self.catalog_model.item_for_path(path)
        if item is None or (*item.thumbnail_key, self._thumbnail_size) != cache_key:
            return
        pixmap = QPixmap.fromImage(image)
        self._thumbnail_cache[cache_key] = pixmap
        self._thumbnail_cache.move_to_end(cache_key)
        while len(self._thumbnail_cache) > self._THUMBNAIL_CACHE_SIZE:
            self._thumbnail_cache.popitem(last=False)
        self.catalog_model.set_thumbnail(path, pixmap, expected_key=item.thumbnail_key)

    def mark_files_translated(
        self,
        entries: list[dict],
        *,
        snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        """批量将对应源图片标记为已翻译，并在确实发生变更时一次性刷新缩略图与视图。"""
        if not entries:
            return ()
        track_evictions = bool(self._thumbnail_cache or self._thumbnail_pending)
        evicted_thumb_keys: list[tuple] | None = [] if track_evictions else None
        updated_paths = self.catalog_model.mark_files_translated(
            entries,
            snapshot=snapshot,
            evicted_thumbnail_keys=evicted_thumb_keys,
        )
        if not updated_paths:
            return ()
        if evicted_thumb_keys:
            thumb_size = self._thumbnail_size
            for old_thumb_key in evicted_thumb_keys:
                old_cache_key = (*old_thumb_key, thumb_size)
                self._thumbnail_pending.discard((self._view_generation, old_cache_key))
                self._thumbnail_cache.pop(old_cache_key, None)
        self._schedule_visible_thumbnail_loads()
        self.viewport().update()
        return updated_paths

    def mark_file_translated(
        self,
        source_path: str,
        output_path: Optional[str] = None,
        json_path: Optional[str] = None,
        *,
        snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        """将列表中对应源图片标记为已翻译并重新请求缩略图。"""
        if not source_path:
            return ()
        return self.mark_files_translated(
            [
                {
                    "source_path": source_path,
                    "output_path": output_path,
                    "json_path": json_path,
                }
            ],
            snapshot=snapshot,
        )

    def mark_file_failed(
        self,
        source_path: str,
        error_message: Optional[str] = None,
        *,
        snapshot: Optional[FileCatalogSnapshot] = None,
    ) -> tuple[str, ...]:
        updated_paths = self.catalog_model.mark_file_failed(
            source_path,
            error_message=error_message,
            snapshot=snapshot,
        )
        if updated_paths:
            self.viewport().update()
        return updated_paths

    def prepare_for_task_run(
        self,
        source_paths: Optional[list[str]] = None,
        *,
        overwrite: bool = False,
        output_layout: OutputLayout | None = None,
        workflow_mode: str = "normal",
    ) -> None:
        self.catalog_model.prepare_for_task_run(
            source_paths, overwrite=overwrite, output_layout=output_layout, workflow_mode=workflow_mode,
        )
        self.viewport().update()

    def clear_failure_states(self) -> None:
        self.catalog_model.clear_failure_states()
        self.viewport().update()

    def sync_output_paths(self, output_by_source: dict[str, str | CheckedOutput]) -> tuple[str, ...]:
        updated_paths = self.catalog_model.sync_output_paths(output_by_source)
        if not updated_paths:
            return ()
        self._schedule_visible_thumbnail_loads()
        self.viewport().update()
        return updated_paths

    def _select_path(self, path: str, *, emit_if_missing: bool = True) -> bool:
        index = self.catalog_model.index_for_path(path)
        if not index.isValid():
            return False if emit_if_missing else False
        parent = index.parent()
        ancestors = []
        while parent.isValid():
            ancestors.append(parent)
            parent = parent.parent()
        for ancestor in reversed(ancestors):
            self.expand(ancestor)
        self.setCurrentIndex(index)
        self.scrollTo(index, TreeView.ScrollHint.EnsureVisible)
        return True

    def select_next_image(self) -> None:
        paths = self.catalog_model.image_paths()
        if not paths:
            return
        current = self.currentIndex().data(PATH_ROLE)
        keys = [canonical_path_key(path) for path in paths]
        if not isinstance(current, str) or canonical_path_key(current) not in keys:
            self._select_path(paths[0])
            return
        next_index = keys.index(canonical_path_key(current)) + 1
        if next_index < len(paths):
            self._select_path(paths[next_index])

    def select_prev_image(self) -> None:
        paths = self.catalog_model.image_paths()
        current = self.currentIndex().data(PATH_ROLE)
        if not paths or not isinstance(current, str):
            return
        keys = [canonical_path_key(path) for path in paths]
        current_key = canonical_path_key(current)
        if current_key not in keys:
            return
        previous_index = keys.index(current_key) - 1
        if previous_index >= 0:
            self._select_path(paths[previous_index])

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
        event.acceptProposedAction()

    # --- 剪贴板粘贴：与拖放共用 files_dropped 通道 ---

    @staticmethod
    def clipboard_local_paths() -> list[str]:
        """系统剪贴板里的本地文件/文件夹路径（去重、保持顺序）。"""
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData() if clipboard is not None else None
        if mime is None or not mime.hasUrls():
            return []
        paths: list[str] = []
        seen: set[str] = set()
        for url in mime.urls():
            path = url.toLocalFile()
            if not path or not os.path.exists(path):
                continue
            key = canonical_path_key(path)
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def paste_paths_from_clipboard(self) -> bool:
        """把剪贴板里的文件/文件夹追加进列表；没有可粘贴路径时返回 False。"""
        paths = self.clipboard_local_paths()
        if not paths:
            return False
        self.files_dropped.emit(paths)
        return True

    def keyPressEvent(self, event) -> None:
        if (
            event.matches(QKeySequence.StandardKey.Paste)
            and self.state() != QAbstractItemView.State.EditingState
            and self.paste_paths_from_clipboard()
        ):
            event.accept()
            return
        super().keyPressEvent(event)
