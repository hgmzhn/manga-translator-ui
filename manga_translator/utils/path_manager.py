#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
路径管理模块
提供统一的文件路径生成和查找功能，支持新的目录结构和向后兼容
"""

import json
import os
import re
from functools import lru_cache
from typing import Optional, Tuple

from manga_translator.image_formats import SUPPORTED_IMAGE_EXTENSIONS
from manga_translator.output_paths import (
    atomic_write_bytes,
    file_version,
    filename_bucket,
    path_key,
    pending_project_path,
    project_page_key,
    same_path,
)
from manga_translator.utils.translation_template import (
    get_translation_output_format,
    normalize_translation_output_format,
)

# 工作目录名称常量
WORK_DIR_NAME = "manga_translator_work"
JSON_SUBDIR = "json"
BY_FILENAME_SUBDIR = "by_filename"
TRANSLATIONS_SUBDIR = "translations"
ORIGINALS_SUBDIR = "originals"
YOLO_LABELS_SUBDIR = "yolo_labels"
INPAINTED_SUBDIR = "inpainted"
PAINT_OVERLAY_SUBDIR = "paint_overlay"  # 彩色画笔涂鸦图层目录
TRANSLATED_IMAGES_SUBDIR = "translated_images"  # 已翻译图片目录（替换翻译模式使用）
EDITOR_BASE_SUBDIR = "editor_base"
WORK_DIR_RESERVED_NAMES = {
    JSON_SUBDIR,
    TRANSLATIONS_SUBDIR,
    ORIGINALS_SUBDIR,
    YOLO_LABELS_SUBDIR,
    INPAINTED_SUBDIR,
    PAINT_OVERLAY_SUBDIR,
    TRANSLATED_IMAGES_SUBDIR,
    EDITOR_BASE_SUBDIR,
}


def normalize_image_path(image_path: str) -> str:
    """规范化图片路径。"""
    return os.path.abspath(image_path)


def _is_normalized_work_image_path(norm_path: str) -> bool:
    parent_dir = os.path.dirname(norm_path)
    grandparent_dir = os.path.dirname(parent_dir)

    # 新结构：manga_translator_work/editor_base/xxx.png
    if (
        os.path.basename(parent_dir) == EDITOR_BASE_SUBDIR and
        os.path.basename(grandparent_dir) == WORK_DIR_NAME
    ):
        return True

    # 兼容之前已经落在根目录的临时底图
    if os.path.basename(parent_dir) == WORK_DIR_NAME:
        return os.path.basename(norm_path) not in WORK_DIR_RESERVED_NAMES

    return False


def is_work_image_path(image_path: str) -> bool:
    """
    判断路径是否是编辑器专用的上色/超分底图。
    """
    return _is_normalized_work_image_path(normalize_image_path(image_path))


def resolve_original_image_path(image_path: str) -> str:
    """
    将工作目录中的统一底图路径还原为原图路径，其它路径保持原样。
    """
    norm_path = normalize_image_path(image_path)
    if not _is_normalized_work_image_path(norm_path):
        return norm_path

    parent_dir = os.path.dirname(norm_path)
    grandparent_dir = os.path.dirname(parent_dir)

    if (
        os.path.basename(parent_dir) == EDITOR_BASE_SUBDIR and
        os.path.basename(grandparent_dir) == WORK_DIR_NAME
    ):
        source_dir = os.path.dirname(grandparent_dir)
        return os.path.join(source_dir, os.path.basename(norm_path))

    source_dir = os.path.dirname(parent_dir)
    return os.path.join(source_dir, os.path.basename(norm_path))


def get_work_dir(image_path: str) -> str:
    """
    获取图片对应的工作目录路径
    
    Args:
        image_path: 原图片路径
        
    Returns:
        工作目录的绝对路径
    """
    image_dir = os.path.dirname(resolve_original_image_path(image_path))
    return os.path.join(image_dir, WORK_DIR_NAME)


def get_work_image_path(image_path: str, create_dir: bool = True) -> str:
    """
    获取编辑器专用的上色/超分底图路径。
    """
    if is_work_image_path(image_path):
        work_image_path = normalize_image_path(image_path)
        if create_dir:
            os.makedirs(os.path.dirname(work_image_path), exist_ok=True)
        return work_image_path

    original_path = resolve_original_image_path(image_path)
    work_dir = get_work_dir(original_path)
    editor_base_dir = os.path.join(work_dir, EDITOR_BASE_SUBDIR)
    if create_dir:
        os.makedirs(editor_base_dir, exist_ok=True)
    return os.path.join(editor_base_dir, os.path.basename(original_path))


def find_work_image_path(image_path: str) -> Optional[str]:
    """查找编辑器专用的上色/超分底图。"""
    work_image_path = get_work_image_path(image_path, create_dir=False)
    if os.path.exists(work_image_path):
        return work_image_path

    # 兼容之前可能已经落在根目录的底图
    original_path = resolve_original_image_path(image_path)
    legacy_root_work_image = os.path.join(get_work_dir(original_path), os.path.basename(original_path))
    if os.path.exists(legacy_root_work_image):
        return legacy_root_work_image

    return None


def get_legacy_inpainted_path(image_path: str, create_dir: bool = True) -> str:
    """
    获取旧版修复图路径（manga_translator_work/inpainted/*_inpainted.ext）。
    """
    original_path = resolve_original_image_path(image_path)
    work_dir = get_work_dir(original_path)
    inpainted_dir = os.path.join(work_dir, INPAINTED_SUBDIR)

    if create_dir:
        os.makedirs(inpainted_dir, exist_ok=True)

    base_name = os.path.splitext(os.path.basename(original_path))[0]
    ext = os.path.splitext(original_path)[1]
    return os.path.join(inpainted_dir, f"{base_name}_inpainted{ext}")


@lru_cache(maxsize=4096)
def _directory_scanner(directory: str):
    """Keep one version per directory so a coarse timestamp only invalidates its own cache."""
    @lru_cache(maxsize=1)
    def scan(version: tuple[int, ...]):
        return _image_names(directory)

    return scan


def _image_names(directory: str) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    filenames: dict[str, set[str]] = {}
    seen: dict[str, set[str]] = {}
    duplicates: dict[str, set[str]] = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            stem, ext = os.path.splitext(entry.name)
            if ext.lower() not in SUPPORTED_IMAGE_EXTENSIONS or not entry.is_file():
                continue
            # macOS and network volumes can be case insensitive even though
            # normcase() is a no-op. Only the volume can prove a spelling alias.
            filenames.setdefault(filename_bucket(entry.name), set()).add(entry.name)
            names = seen.setdefault(filename_bucket(stem), set())
            for prior in names:
                try:
                    if stem == prior or os.path.samefile(entry.path, os.path.join(directory, prior + ext)):
                        duplicates.setdefault(filename_bucket(stem), set()).update((stem, prior))
                except OSError:
                    continue
            names.add(stem)
    return filenames, duplicates


def _shared_stem(source: str) -> bool:
    directory, name = os.path.split(source)
    try:
        version = file_version(os.stat(directory))
        scan = _directory_scanner(directory)
        filenames, duplicates = scan(version)
        candidates = filenames.get(filename_bucket(name), ())
        if name not in candidates and os.path.isfile(source) and not any(
            same_path(source, os.path.join(directory, spelling)) for spelling in candidates
        ):
            scan.cache_clear()
            _, duplicates = scan(version)
        stem, ext = os.path.splitext(name)
        aliases = duplicates.get(filename_bucket(stem), ())
        for spelling in aliases:
            try:
                if stem == spelling or os.path.samefile(source, os.path.join(directory, spelling + ext)):
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


_FIRST_JSON_KEY_RE = re.compile(r'^\s*\{\s*"((?:[^"\\]|\\.)*)"\s*:')


@lru_cache(maxsize=131072)
def _project_first_key(project: str, version: tuple[int, ...]) -> str | None:
    """Read only the leading top-level JSON key without parsing regions or masks."""
    del version
    with open(project, "rb") as stream:
        raw = stream.read(1024)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    match = _FIRST_JSON_KEY_RE.match(raw.decode("utf-8", errors="ignore"))
    if not match:
        return None
    try:
        key = json.loads(f'"{match.group(1)}"')
    except ValueError:
        return None
    return key if isinstance(key, str) else None


@lru_cache(maxsize=131072)
def _project_keys(project: str, version: tuple[int, ...]) -> tuple[str, ...]:
    # Do not retain potentially large masks, regions or overlay data in the catalog.
    del version
    with open(project, encoding="utf-8-sig") as stream:
        data = json.load(stream)
    return tuple(data) if isinstance(data, dict) else ()


def _project_owner(source: str, project: str, *, version: tuple[int, ...] | None = None) -> bool | None:
    """None means an old unlabelled or unreadable project, not a known different page."""
    try:
        file_ver = version if version is not None else file_version(os.stat(project))
        first_key = _project_first_key(project, file_ver)
        if first_key and path_key(first_key) == path_key(source):
            return True
        keys = _project_keys(project, file_ver)
        if project_page_key(keys, source, sidecar=True) is not None:
            return True
        if any(os.path.splitext(key)[1].lower() in SUPPORTED_IMAGE_EXTENSIONS for key in keys):
            return False
    except (OSError, ValueError):
        pass
    return None


def _sidecar_locations(source: str, subdir: str, suffix: str) -> tuple[str, str]:
    folder, filename = os.path.split(source)
    directory = os.path.join(folder, WORK_DIR_NAME, subdir)
    standard = os.path.join(directory, os.path.splitext(filename)[0] + suffix)
    distinct = os.path.join(directory, BY_FILENAME_SUBDIR, filename + suffix)
    return standard, distinct


def _sidecar_path(image_path: str, subdir: str, suffix: str, create_dir: bool) -> str:
    """Preserve existing names; isolate ambiguous pages even when processed separately."""
    source = resolve_original_image_path(image_path)
    standard, distinct = _sidecar_locations(source, subdir, suffix)
    if os.path.isfile(distinct):
        return distinct
    project = standard if subdir == JSON_SUBDIR else _sidecar_locations(source, JSON_SUBDIR, "_translations.json")[0]
    if not os.path.isfile(project):
        project = get_legacy_json_path(source)
    owner = _project_owner(source, project)
    # A sibling can be added or removed after the user has edited their text.
    # Do not reassign its files, even if the recorded source has since moved.
    separate = owner is False or ((not owner or not os.path.isfile(standard)) and _shared_stem(source))
    path = distinct if separate else standard
    if create_dir:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def get_json_path(image_path: str, create_dir: bool = True) -> str:
    """Return the project file owned by this specific input image."""
    return _sidecar_path(image_path, JSON_SUBDIR, "_translations.json", create_dir)


def _resolve_text_output_format(output_format: Optional[str] = None) -> str:
    if output_format is None:
        return get_translation_output_format()
    return normalize_translation_output_format(output_format)


def get_original_txt_path(
    image_path: str,
    create_dir: bool = True,
    output_format: Optional[str] = None,
) -> str:
    """
    获取原文导出文件的路径。
    
    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录
        
    Returns:
        原文导出文件的绝对路径
    """
    extension = _resolve_text_output_format(output_format)
    return _sidecar_path(image_path, ORIGINALS_SUBDIR, f"_original.{extension}", create_dir)


def get_translated_txt_path(
    image_path: str,
    create_dir: bool = True,
    output_format: Optional[str] = None,
) -> str:
    """
    获取译文导出文件的路径。
    
    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录
        
    Returns:
        译文导出文件的绝对路径
    """
    extension = _resolve_text_output_format(output_format)
    return _sidecar_path(image_path, TRANSLATIONS_SUBDIR, f"_translated.{extension}", create_dir)


def get_yolo_labels_dir(image_path: str, create_dir: bool = True) -> str:
    """
    获取 YOLO 标注目录路径。

    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录

    Returns:
        YOLO 标注目录的绝对路径
    """
    work_dir = get_work_dir(image_path)
    yolo_labels_dir = os.path.join(work_dir, YOLO_LABELS_SUBDIR)

    if create_dir:
        os.makedirs(yolo_labels_dir, exist_ok=True)

    return yolo_labels_dir


def get_yolo_label_path(image_path: str, create_dir: bool = True) -> str:
    """
    获取图片对应的 YOLO 标注文件路径。

    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录

    Returns:
        YOLO 标注文件的绝对路径
    """
    yolo_labels_dir = get_yolo_labels_dir(image_path, create_dir=create_dir)
    base_name = os.path.splitext(os.path.basename(resolve_original_image_path(image_path)))[0]
    return os.path.join(yolo_labels_dir, f"{base_name}.txt")


def find_yolo_label_path(image_path: str) -> Optional[str]:
    """
    查找图片对应的 YOLO 标注文件。

    Args:
        image_path: 原图片路径

    Returns:
        找到的 YOLO 标注文件路径，如果不存在返回 None
    """
    original_path = resolve_original_image_path(image_path)
    yolo_label_path = get_yolo_label_path(original_path, create_dir=False)
    if os.path.exists(yolo_label_path):
        return yolo_label_path

    legacy_yolo_label_path = os.path.splitext(original_path)[0] + ".txt"
    if os.path.exists(legacy_yolo_label_path):
        return legacy_yolo_label_path

    return None


def get_inpainted_path(image_path: str, create_dir: bool = True) -> str:
    """
    获取修复后图片的路径
    
    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录
        
    Returns:
        修复后图片的绝对路径
    """
    return get_legacy_inpainted_path(image_path, create_dir=create_dir)


def get_translated_images_dir(image_path: str, create_dir: bool = True) -> str:
    """
    获取已翻译图片目录的路径
    
    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录
        
    Returns:
        已翻译图片目录的绝对路径
    """
    work_dir = get_work_dir(image_path)
    translated_dir = os.path.join(work_dir, TRANSLATED_IMAGES_SUBDIR)
    
    if create_dir:
        os.makedirs(translated_dir, exist_ok=True)
    
    return translated_dir


def find_translated_source_json(target_image_path: str, translated_dir: str) -> Optional[str]:
    """
    在已翻译图片目录中查找与目标图同名的翻译数据JSON
    
    用于替换翻译模式：根据生肉图的文件名，在已翻译目录中查找同名图片的JSON
    
    Args:
        target_image_path: 目标图片（生肉）的路径
        translated_dir: 已翻译图片所在目录
        
    Returns:
        找到的JSON文件路径，如果不存在返回None
    """
    if not translated_dir or not os.path.isdir(translated_dir):
        return None
    
    # 获取目标图的基础文件名（不含扩展名）
    target_basename = os.path.splitext(os.path.basename(target_image_path))[0]
    
    # 在已翻译目录中查找同名图片
    # 尝试查找 manga_translator_work/json/文件名_translations.json
    translated_work_dir = os.path.join(translated_dir, WORK_DIR_NAME, JSON_SUBDIR)
    if os.path.isdir(translated_work_dir):
        json_path = os.path.join(translated_work_dir, f"{target_basename}_translations.json")
        if os.path.exists(json_path):
            return json_path
    
    # 向后兼容：查找 已翻译目录/文件名_translations.json
    old_json_path = os.path.join(translated_dir, f"{target_basename}_translations.json")
    if os.path.exists(old_json_path):
        return old_json_path
    
    # 尝试匹配任意受支持的图片扩展名
    for ext in SUPPORTED_IMAGE_EXTENSIONS:
        # 构造可能的已翻译图片路径
        possible_translated_image = os.path.join(translated_dir, f"{target_basename}{ext}")
        if os.path.exists(possible_translated_image):
            # 查找该图片对应的JSON
            json_path = find_json_path(possible_translated_image)
            if json_path:
                return json_path
    
    return None


def json_path_candidates(image_path: str):
    """Look up the current project first, then a compatible legacy sidecar."""
    source = resolve_original_image_path(image_path)
    standard, distinct = _sidecar_locations(source, JSON_SUBDIR, "_translations.json")
    legacy = get_legacy_json_path(source)
    # Most newly dropped pages have no project. Avoid resolving missing paths
    # through every parent directory or looking up sibling ownership for them.
    if not (os.path.isfile(standard) or os.path.isfile(distinct) or os.path.isfile(legacy)):
        return
    project = get_json_path(source, create_dir=False)
    # Even an absent current project may have a checkpoint hiding the legacy copy.
    if os.path.lexists(pending_project_path(project)):
        return
    yield project
    if not os.path.isfile(legacy) or os.path.lexists(pending_project_path(legacy)):
        return
    owner = _project_owner(source, legacy)
    if owner is True or (owner is None and not _shared_stem(source)):
        yield legacy


def find_json_path(image_path: str) -> Optional[str]:
    return next((path for path in json_path_candidates(image_path) if os.path.isfile(path)), None)


def project_source_path(project: str, keys: tuple[str, ...] | None = None) -> str | None:
    """Resolve a sidecar to one local owner, without following paths supplied by its JSON."""
    directory, filename = os.path.split(os.path.abspath(project))
    distinct = os.path.basename(directory) == BY_FILENAME_SUBDIR
    parent = os.path.dirname(directory) if distinct else directory
    in_work_dir = parent.endswith(os.path.join(WORK_DIR_NAME, JSON_SUBDIR))
    folder = os.path.dirname(os.path.dirname(parent)) if in_work_dir else directory
    stem = filename.removesuffix("_translations.json")
    try:
        if keys is None:
            keys = _project_keys(project, file_version(os.stat(project)))
        names = {os.path.basename(key.replace("\\", "/")) for key in keys}
        if len(keys) == 1 and not os.path.splitext(keys[0])[1]:
            # Only unlabelled legacy projects may infer a name from local files.
            if distinct and in_work_dir:
                names = {stem}
            else:
                files, _ = _directory_scanner(folder)(file_version(os.stat(folder)))
                names = {name for group in files.values() for name in group if os.path.splitext(name)[0] == stem}

        owners = set()
        for name in names:
            base, extension = os.path.splitext(name)
            if extension.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
                continue
            expected = name if distinct and in_work_dir else base
            if filename_bucket(expected) != filename_bucket(stem):
                continue
            source = os.path.join(folder, name)
            if not os.path.isfile(source) or project_page_key(keys, source, sidecar=True, allow_unlabelled=True) is None:
                continue
            selected = find_json_path(source)
            if selected and same_path(selected, project):
                owners.add(source)
        return next(iter(owners)) if len(owners) == 1 else None
    except (OSError, ValueError):
        return None


def inpaint_cache_marker(image_path: str, *, create_dir: bool = False) -> str:
    # Keep the marker outside the cache directory, which may itself be read-only.
    source = resolve_original_image_path(image_path)
    directory = get_work_dir(source)
    if create_dir:
        os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f".{os.path.basename(source)}.mt-inpaint-stale")


def set_inpaint_cache_valid(image_path: str, valid: bool) -> None:
    """Update the stale flag while the caller holds the work directory lock."""
    marker = inpaint_cache_marker(image_path)
    signature = b"mt-inpaint-stale-v1"
    if valid:
        if not os.path.lexists(marker):
            return
        if os.path.islink(marker) or not os.path.isfile(marker):
            raise OSError(f"Unexpected inpaint marker: {marker}")
        with open(marker, "rb") as stream:
            if stream.read(64) != signature:
                raise OSError(f"Unrecognized inpaint marker: {marker}")
        os.unlink(marker)
    elif not os.path.lexists(marker):
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        atomic_write_bytes(marker, signature)


def find_inpainted_path(image_path: str) -> Optional[str]:
    """
    查找修复后的图片文件
    
    Args:
        image_path: 原图片路径
        
    Returns:
        找到的修复后图片路径，如果不存在返回None
    """
    inpainted_path = get_inpainted_path(image_path, create_dir=False)
    if os.path.isfile(inpainted_path) and not os.path.lexists(inpaint_cache_marker(image_path)):
        return inpainted_path
    
    return None


def get_paint_overlay_path(image_path: str, create_dir: bool = True) -> str:
    """
    获取彩色画笔涂鸦图层（paint overlay）的保存路径。

    存放在 manga_translator_work/paint_overlay/<basename>_overlay.png。
    统一使用 PNG 以保留 alpha 通道。

    Args:
        image_path: 原图片路径
        create_dir: 是否自动创建目录

    Returns:
        paint overlay 图片的绝对路径
    """
    original_path = resolve_original_image_path(image_path)
    work_dir = get_work_dir(original_path)
    overlay_dir = os.path.join(work_dir, PAINT_OVERLAY_SUBDIR)

    if create_dir:
        os.makedirs(overlay_dir, exist_ok=True)

    base_name = os.path.splitext(os.path.basename(original_path))[0]
    return os.path.join(overlay_dir, f"{base_name}_overlay.png")


def find_paint_overlay_path(image_path: str) -> Optional[str]:
    """查找已保存的彩色画笔涂鸦图层文件。"""
    overlay_path = get_paint_overlay_path(image_path, create_dir=False)
    if os.path.exists(overlay_path):
        return overlay_path
    return None


def find_txt_files(
    image_path: str, *, output_format: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    查找当前模板格式的原文和译文导出文件。
    
    Args:
        image_path: 原图片路径
        
    Returns:
        (原文路径, 译文路径)，不存在的返回None
    """
    output_format = _resolve_text_output_format(output_format)
    original_path = get_original_txt_path(image_path, create_dir=False, output_format=output_format)
    translated_path = get_translated_txt_path(image_path, create_dir=False, output_format=output_format)

    original_exists = original_path if os.path.exists(original_path) else None
    translated_exists = translated_path if os.path.exists(translated_path) else None
    
    return original_exists, translated_exists


def get_legacy_json_path(image_path: str) -> str:
    """
    获取旧版JSON文件路径（图片同目录）
    用于向后兼容
    
    Args:
        image_path: 原图片路径
        
    Returns:
        旧版JSON文件路径
    """
    return os.path.splitext(image_path)[0] + '_translations.json'


def migrate_legacy_files(image_path: str, move_files: bool = False) -> dict:
    """
    迁移旧版文件到新目录结构
    
    Args:
        image_path: 原图片路径
        move_files: 是否移动文件（True）还是复制文件（False）
        
    Returns:
        迁移结果字典，包含成功和失败的文件列表
    """
    import shutil
    
    result = {
        'success': [],
        'failed': [],
        'skipped': []
    }
    
    # 检查并迁移JSON文件
    old_json = get_legacy_json_path(image_path)
    if os.path.exists(old_json):
        new_json = get_json_path(image_path, create_dir=True)
        if not os.path.exists(new_json):
            try:
                if move_files:
                    shutil.move(old_json, new_json)
                else:
                    shutil.copy2(old_json, new_json)
                result['success'].append(('json', old_json, new_json))
            except Exception as e:
                result['failed'].append(('json', old_json, str(e)))
        else:
            result['skipped'].append(('json', old_json, 'target exists'))
    
    # 检查并迁移旧版TXT文件
    old_txt = os.path.splitext(image_path)[0] + '_translations.txt'
    if os.path.exists(old_txt):
        new_txt = get_translated_txt_path(image_path, create_dir=True)
        if not os.path.exists(new_txt):
            try:
                if move_files:
                    shutil.move(old_txt, new_txt)
                else:
                    shutil.copy2(old_txt, new_txt)
                result['success'].append(('txt', old_txt, new_txt))
            except Exception as e:
                result['failed'].append(('txt', old_txt, str(e)))
        else:
            result['skipped'].append(('txt', old_txt, 'target exists'))
    
    return result
