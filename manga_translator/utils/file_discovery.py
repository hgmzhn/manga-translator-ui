"""纯 Python 文件发现与自然排序工具，供 CLI 与桌面服务层共用。"""

from __future__ import annotations

import logging
import os
import re
from typing import Iterable, List, Optional, Sequence, Tuple

from ..image_formats import SUPPORTED_IMAGE_EXTENSIONS

logger = logging.getLogger(__name__)

DEFAULT_ARCHIVE_EXTENSIONS = frozenset({".pdf", ".epub", ".cbz", ".cbr", ".zip"})
DEFAULT_IGNORED_DIRS = frozenset({"manga_translator_work"})


def natural_sort_key(path: str) -> List[Tuple[bool, int | str]]:
    """生成路径级自然排序键，确保数字片段按数值升序且永不跨类型比较。"""
    normalized_path = str(path).replace("\\", "/")
    parts: List[Tuple[bool, int | str]] = []
    for part in re.split(r"(\d+)", normalized_path):
        if part.isdigit():
            parts.append((False, int(part)))
        elif part:
            parts.append((True, part.lower()))
    return parts


def collect_supported_files_from_folder(
    folder_path: str,
    *,
    image_extensions: Iterable[str] = SUPPORTED_IMAGE_EXTENSIONS,
    archive_extensions: Iterable[str] = DEFAULT_ARCHIVE_EXTENSIONS,
    recursive: bool = True,
    ignored_dirs: Iterable[str] = DEFAULT_IGNORED_DIRS,
    logger_instance: Optional[logging.Logger] = None,
) -> Tuple[List[str], List[str]]:
    """一次目录遍历返回自然排序后的图片与压缩包列表。"""
    image_exts = {ext.lower() for ext in image_extensions}
    archive_exts = {ext.lower() for ext in archive_extensions}
    ignored = set(ignored_dirs)
    log = logger_instance or logger

    image_files: List[str] = []
    archive_files: List[str] = []
    try:
        if not os.path.isdir(folder_path):
            return image_files, archive_files

        entries = (
            os.walk(folder_path)
            if recursive
            else [(folder_path, [], os.listdir(folder_path))]
        )
        for root, dirs, files in entries:
            if ignored:
                dirs[:] = [d for d in dirs if d not in ignored]
            dirs.sort(key=natural_sort_key)

            current_images: List[str] = []
            current_archives: List[str] = []
            for file in files:
                file_path = os.path.join(root, file)
                ext = os.path.splitext(file)[1].lower()
                if ext in image_exts and os.path.isfile(file_path):
                    current_images.append(file_path)
                elif ext in archive_exts and os.path.isfile(file_path):
                    current_archives.append(file_path)

            current_images.sort(key=natural_sort_key)
            current_archives.sort(key=natural_sort_key)
            image_files.extend(current_images)
            archive_files.extend(current_archives)
    except Exception as exc:
        log.error(f"Failed to list supported files in folder {folder_path}: {exc}")

    return image_files, archive_files


def collect_image_files(
    input_paths: Sequence[str],
    *,
    image_extensions: Iterable[str] = SUPPORTED_IMAGE_EXTENSIONS,
    recursive: bool = True,
) -> List[str]:
    """按自然顺序从混合的文件/文件夹参数中收集所有图片路径。"""
    folders: List[str] = []
    individual_files: List[str] = []
    for raw_path in input_paths:
        abs_path = os.path.abspath(raw_path)
        if os.path.isfile(abs_path):
            individual_files.append(abs_path)
        elif os.path.isdir(abs_path):
            folders.append(abs_path)

    folders.sort(key=natural_sort_key)
    all_files: List[str] = []
    for folder in folders:
        folder_files, _ = collect_supported_files_from_folder(
            folder,
            image_extensions=image_extensions,
            archive_extensions=(),
            recursive=recursive,
        )
        all_files.extend(folder_files)

    individual_files.sort(key=natural_sort_key)
    all_files.extend(individual_files)
    return all_files
