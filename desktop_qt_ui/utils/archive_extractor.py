"""
压缩包/文档格式图片提取工具
支持 PDF、EPUB、CBZ 格式
"""
import hashlib
import json
import os
import posixpath
import re
import shutil
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from typing import Callable, List, Optional, Tuple

from manga_translator.image_formats import SUPPORTED_IMAGE_EXTENSIONS
from manga_translator.output_paths import file_version

# 支持的压缩包/文档格式
ARCHIVE_EXTENSIONS = {'.pdf', '.epub', '.cbz', '.cbr', '.zip'}

# 支持的图片格式
IMAGE_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS

ORIGINAL_IMAGE_DIRNAME = 'original_images'
ARCHIVE_SOURCE_MARKER_FILENAME = '.archive_source.txt'
EXTRACT_META_FILENAME = '.extract_meta.json'


def is_archive_file(file_path: str) -> bool:
    """检查文件是否是支持的压缩包/文档格式"""
    ext = os.path.splitext(file_path)[1].lower()
    return ext in ARCHIVE_EXTENSIONS


def get_output_extract_dir(output_base_dir: str, archive_path: str) -> str:
    """获取解压到输出目录下的目录：<输出目录>/<文件名>/original_images"""
    archive_name = os.path.splitext(os.path.basename(archive_path))[0]
    return os.path.join(output_base_dir, archive_name, ORIGINAL_IMAGE_DIRNAME)

def get_output_extract_root(output_base_dir: str, archive_path: str) -> str:
    """获取解压根目录：<输出目录>/<文件名>"""
    archive_name = os.path.splitext(os.path.basename(archive_path))[0]
    return os.path.join(output_base_dir, archive_name)

def get_output_extract_marker_path(output_base_dir: str, archive_path: str) -> str:
    """获取压缩包来源标记文件路径。"""
    return os.path.join(
        get_output_extract_root(output_base_dir, archive_path),
        ARCHIVE_SOURCE_MARKER_FILENAME
    )

def _normalize_abs_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))

def archive_digest(archive_path: str, cancelled: Optional[Callable[[], bool]] = None) -> str:
    """Windows can retain all stat fields across an in-place archive rewrite."""
    before = file_version(os.stat(archive_path))
    digest = hashlib.sha256()
    with open(archive_path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if cancelled and cancelled():
                raise InterruptedError("Archive scan cancelled")
            digest.update(chunk)
    if file_version(os.stat(archive_path)) != before:
        raise OSError(f"Archive changed during scan: {archive_path}")
    return digest.hexdigest()


def _build_extract_meta(archive_path: str, digest: Optional[str] = None) -> dict:
    digest = digest or archive_digest(archive_path)
    info = os.stat(archive_path)
    # Keep the directory name short even on Windows. A changed timestamp
    # still selects a new cache when the extracted pages belong to a report.
    version = hashlib.sha256(f"{file_version(info)}:{digest}".encode("ascii")).hexdigest()[:20]
    return {
        "archive_path": _normalize_abs_path(archive_path),
        "archive_mtime": int(info.st_mtime),
        "archive_size": info.st_size,
        "archive_version": version,
    }


def _cached_images(output_dir: str, expected: dict) -> Optional[List[str]]:
    """Return a complete cache, or None if a fresh extraction is required."""
    cached = _read_extract_meta(output_dir)
    if not cached:
        return None
    names = cached.pop("image_names", None)
    if "archive_version" not in cached:
        # Legacy extractions recorded only the path, whole seconds and size.
        expected = {k: v for k, v in expected.items() if k != "archive_version"}
    if cached != expected:
        return None
    with os.scandir(output_dir) as entries:
        actual = sorted(
            entry.name for entry in entries
            if os.path.splitext(entry.name)[1].lower() in IMAGE_EXTENSIONS and entry.is_file(follow_symlinks=False)
        )
    # Compare against the names we actually extracted. Never use paths read
    # from metadata as inputs. A legacy cache must contain at least one image.
    if (names is None and not actual) or (names is not None and names != actual):
        return None
    return [os.path.join(output_dir, name) for name in actual]


def _get_extract_meta_path(output_dir: str) -> str:
    return os.path.join(output_dir, EXTRACT_META_FILENAME)

def _read_extract_meta(output_dir: str) -> Optional[dict]:
    meta_path = _get_extract_meta_path(output_dir)
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None

def _write_extract_meta(output_dir: str, metadata: dict) -> None:
    os.makedirs(output_dir, exist_ok=True)
    meta_path = _get_extract_meta_path(output_dir)
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump(metadata, f, ensure_ascii=False, indent=2)

def _clear_extract_output_dir(output_dir: str) -> None:
    if os.path.exists(output_dir):
        shutil.rmtree(output_dir, ignore_errors=True)
    os.makedirs(output_dir, exist_ok=True)

def check_output_extract_conflict(
    output_base_dir: str, archive_path: str, *, digest: Optional[str] = None,
) -> bool:
    """Keep extracted originals available to earlier reports after an archive changes."""
    root_dir = get_output_extract_root(output_base_dir, archive_path)
    if not os.path.isdir(root_dir):
        return False

    marker_path = get_output_extract_marker_path(output_base_dir, archive_path)
    extract_dir = get_output_extract_dir(output_base_dir, archive_path)
    try:
        if os.path.exists(marker_path):
            with open(marker_path, encoding="utf-8") as stream:
                recorded = stream.read().strip()
            if not recorded or _normalize_abs_path(recorded) != _normalize_abs_path(archive_path):
                return True
            if not os.path.exists(extract_dir):
                return False
        # Older folders may only have extraction metadata. An archive at the
        # same path can be a different edition, even with a preserved mtime.
        return _cached_images(extract_dir, _build_extract_meta(archive_path, digest)) is None
    except (OSError, ValueError):
        return True


def clear_output_extract_root(output_base_dir: str, archive_path: str) -> None:
    """删除同名解压根目录（用于覆盖模式下的冲突处理）。"""
    root_dir = get_output_extract_root(output_base_dir, archive_path)
    if os.path.exists(root_dir):
        shutil.rmtree(root_dir, ignore_errors=True)

def write_output_extract_marker(output_base_dir: str, archive_path: str) -> None:
    """写入压缩包来源标记，用于识别同名目录冲突。"""
    marker_path = get_output_extract_marker_path(output_base_dir, archive_path)
    os.makedirs(os.path.dirname(marker_path), exist_ok=True)
    with open(marker_path, 'w', encoding='utf-8') as f:
        f.write(_normalize_abs_path(archive_path))


def _archive_cache_id(archive_path: str) -> str:
    source = os.path.normcase(os.path.abspath(archive_path))
    return hashlib.sha256(os.fsencode(source)).hexdigest()[:20]


def get_temp_extract_dir(archive_path: str, *, digest: Optional[str] = None) -> str:
    """获取压缩包的临时解压目录"""
    # 使用系统临时目录下的固定子目录，便于管理
    base_temp = os.path.join(tempfile.gettempdir(), 'manga_translator_archives')
    os.makedirs(base_temp, exist_ok=True)
    
    # Identical archive names and timestamps are common across different series.
    # Keep each source in its own extraction cache, even on case-sensitive filesystems.
    identity = _archive_cache_id(archive_path)
    try:
        meta = _build_extract_meta(archive_path, digest)
    except FileNotFoundError:
        return os.path.join(base_temp, f"{identity}_missing")

    # A report may still need the remaining pages of an incomplete cache.
    base = os.path.join(base_temp, f"{identity}_{meta['archive_version']}")
    candidate = base
    suffix = 1
    while os.path.lexists(candidate):
        if (
            os.path.isdir(candidate) and not os.path.islink(candidate) and not os.path.isjunction(candidate)
            and _cached_images(candidate, meta) is not None
        ):
            return candidate
        suffix += 1
        candidate = f"{base}_{suffix}"
    return candidate


def extract_images_from_pdf(pdf_path: str, output_dir: str) -> List[str]:
    """从 PDF 文件中提取图片（优先提取嵌入原图，无嵌入图时回退渲染）"""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise ImportError("需要安装 PyMuPDF: pip install PyMuPDF")

    os.makedirs(output_dir, exist_ok=True)
    extracted_images = []
    img_count = 0

    doc = None
    try:
        doc = fitz.open(pdf_path)
        for page in doc:
            imgs = page.get_images(full=True)
            if imgs:
                # 提取页面内所有嵌入图片
                for img in imgs:
                    xref = img[0]
                    try:
                        base = doc.extract_image(xref)
                        img_count += 1
                        image_path = os.path.join(output_dir, f"page_{img_count:04d}.{base['ext']}")
                        with open(image_path, 'wb') as f:
                            f.write(base['image'])
                        extracted_images.append(image_path)
                    except Exception:
                        pass
            else:
                # 无嵌入图（纯文字/矢量页），回退渲染为 PNG
                try:
                    mat = fitz.Matrix(2.0, 2.0)
                    pix = page.get_pixmap(matrix=mat)
                    img_count += 1
                    image_path = os.path.join(output_dir, f"page_{img_count:04d}.png")
                    pix.save(image_path)
                    extracted_images.append(image_path)
                    pix = None
                except Exception:
                    pass
    finally:
        if doc is not None:
            doc.close()

    return sorted(extracted_images)


def extract_images_from_epub(epub_path: str, output_dir: str) -> List[str]:
    """
    从 EPUB 文件中按书籍实际阅读顺序提取图片。
    1. 解析 EPUB 清单文件（<spine> + <manifest>），保证严格按阅读顺序排列；
    2. 优先直接提取每页引用的原始高清图片（零损耗保留原图分辨率与格式）；
    3. 若页面为纯文字/SVG/无独立原图页，回退使用 PyMuPDF (fitz) 渲染当前页为 PNG；
    4. 统一命名为 page_{count:04d}.{ext}，与 PDF 处理逻辑完全对齐；
    5. 异常情况自动兜底处理，确保绝对不漏页、不乱序。
    """
    os.makedirs(output_dir, exist_ok=True)
    extracted_images = []
    img_count = 0

    fitz_doc = None
    try:
        import fitz
        try:
            fitz_doc = fitz.open(epub_path)
        except Exception:
            fitz_doc = None
    except ImportError:
        fitz_doc = None

    try:
        with zipfile.ZipFile(epub_path, 'r') as zf:
            namelist = zf.namelist()
            lower_map = {name.lower(): name for name in namelist}

            # 1. 定位 OPF 清单路径
            opf_path = None
            try:
                container = ET.fromstring(zf.read('META-INF/container.xml'))
                rootfile = container.find('.//{*}rootfile')
                if rootfile is not None and rootfile.get('full-path'):
                    fp = rootfile.get('full-path')
                    opf_path = lower_map.get(fp.lower(), fp)
            except Exception:
                pass

            if not opf_path:
                opf_path = next((name for name in namelist if name.lower().endswith('.opf')), None)

            # 2. 解析 OPF 清单与阅读顺序
            ordered_targets = []
            if opf_path and opf_path in namelist:
                try:
                    opf_dir = posixpath.dirname(opf_path)
                    opf = ET.fromstring(zf.read(opf_path))
                    manifest = {
                        item.get('id'): item.get('href', '')
                        for item in opf.findall('.//{*}item')
                        if item.get('id')
                    }
                    spine_ids = [ref.get('idref') for ref in opf.findall('.//{*}itemref') if ref.get('idref')]

                    img_pattern = re.compile(
                        r'(?:src|href)=["\']([^"\']+\.(?:' + '|'.join(e.lstrip('.') for e in IMAGE_EXTENSIONS) + r'))',
                        re.IGNORECASE
                    )

                    seen_in_spine = set()
                    for sid in spine_ids:
                        href = manifest.get(sid)
                        if not href:
                            continue
                        target = posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(href)))
                        ext = os.path.splitext(target)[1].lower()

                        if ext in IMAGE_EXTENSIONS:
                            real_p = lower_map.get(target.lower())
                            if real_p and real_p not in seen_in_spine:
                                seen_in_spine.add(real_p)
                                ordered_targets.append((real_p, None))
                        else:
                            real_html = lower_map.get(target.lower())
                            found = False
                            if real_html:
                                html_text = zf.read(real_html).decode('utf-8', errors='replace')
                                for match in img_pattern.findall(html_text):
                                    img_ref = urllib.parse.unquote(match.split('?')[0].split('#')[0])
                                    img_full = posixpath.normpath(posixpath.join(posixpath.dirname(real_html), img_ref))
                                    real_img = lower_map.get(img_full.lower())
                                    if real_img and real_img not in seen_in_spine:
                                        seen_in_spine.add(real_img)
                                        ordered_targets.append((real_img, None))
                                        found = True
                            if not found:
                                # 纯文本/SVG/无独立原图页，记录其在 spine 中的页码以供 fitz 渲染
                                ordered_targets.append((None, len(ordered_targets)))
                except Exception:
                    ordered_targets.clear()

            # 3. 按阅读顺序提取原始高清图片（或回退渲染）
            extracted_paths = set()
            for zip_rel, spine_page_idx in ordered_targets:
                if zip_rel:
                    ext = os.path.splitext(zip_rel)[1].lower() or '.png'
                    img_count += 1
                    out_path = os.path.join(output_dir, f"page_{img_count:04d}{ext}")
                    with zf.open(zip_rel) as src, open(out_path, 'wb') as dst:
                        dst.write(src.read())
                    extracted_images.append(out_path)
                    extracted_paths.add(zip_rel)
                elif fitz_doc is not None and spine_page_idx is not None and spine_page_idx < len(fitz_doc):
                    try:
                        mat = fitz.Matrix(2.0, 2.0)
                        pix = fitz_doc[spine_page_idx].get_pixmap(matrix=mat)
                        img_count += 1
                        out_path = os.path.join(output_dir, f"page_{img_count:04d}.png")
                        pix.save(out_path)
                        extracted_images.append(out_path)
                    except Exception:
                        pass

            # 4. 追加未在 spine 显式引用的剩余图片（确保绝对不漏页）
            remaining = [
                name for name in namelist
                if name not in extracted_paths and os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS
            ]
            remaining.sort(key=natural_sort_key)
            for rem in remaining:
                ext = os.path.splitext(rem)[1].lower() or '.png'
                img_count += 1
                out_path = os.path.join(output_dir, f"page_{img_count:04d}{ext}")
                with zf.open(rem) as src, open(out_path, 'wb') as dst:
                    dst.write(src.read())
                extracted_images.append(out_path)

            # 5. 若未提取出任何图片，通过 fitz 全书渲染兜底
            if not extracted_images and fitz_doc is not None:
                for fitz_page in fitz_doc:
                    try:
                        mat = fitz.Matrix(2.0, 2.0)
                        pix = fitz_page.get_pixmap(matrix=mat)
                        img_count += 1
                        out_path = os.path.join(output_dir, f"page_{img_count:04d}.png")
                        pix.save(out_path)
                        extracted_images.append(out_path)
                    except Exception:
                        pass
    finally:
        if fitz_doc is not None:
            fitz_doc.close()

    return sorted(extracted_images)


def extract_images_from_cbz(cbz_path: str, output_dir: str) -> List[str]:
    """从 CBZ (Comic Book ZIP) 文件中提取图片"""
    os.makedirs(output_dir, exist_ok=True)
    extracted_images = []
    
    with zipfile.ZipFile(cbz_path, 'r') as zf:
        # 获取所有图片文件并排序
        image_files = []
        for file_info in zf.infolist():
            if file_info.is_dir():
                continue
            ext = os.path.splitext(file_info.filename)[1].lower()
            if ext in IMAGE_EXTENSIONS:
                image_files.append(file_info)
        
        # 按文件名自然排序
        image_files.sort(key=lambda x: natural_sort_key(x.filename))
        
        for idx, file_info in enumerate(image_files):
            base_name = os.path.basename(file_info.filename)
            # 添加序号前缀以保持顺序
            new_name = f"{idx:04d}_{base_name}"
            output_path = os.path.join(output_dir, new_name)
            
            with zf.open(file_info) as src, open(output_path, 'wb') as dst:
                dst.write(src.read())
            extracted_images.append(output_path)
    
    return extracted_images


def extract_images_from_cbr(cbr_path: str, output_dir: str) -> List[str]:
    """从 CBR (Comic Book RAR) 文件中提取图片"""
    try:
        import rarfile
    except ImportError:
        raise ImportError("需要安装 rarfile: pip install rarfile")
    
    os.makedirs(output_dir, exist_ok=True)
    extracted_images = []
    
    with rarfile.RarFile(cbr_path, 'r') as rf:
        image_files = []
        for file_info in rf.infolist():
            if file_info.is_dir():
                continue
            ext = os.path.splitext(file_info.filename)[1].lower()
            if ext in IMAGE_EXTENSIONS:
                image_files.append(file_info)
        
        image_files.sort(key=lambda x: natural_sort_key(x.filename))
        
        for idx, file_info in enumerate(image_files):
            base_name = os.path.basename(file_info.filename)
            new_name = f"{idx:04d}_{base_name}"
            output_path = os.path.join(output_dir, new_name)
            
            with rf.open(file_info) as src, open(output_path, 'wb') as dst:
                dst.write(src.read())
            extracted_images.append(output_path)
    
    return extracted_images


def natural_sort_key(s: str):
    """自然排序键，支持数字排序"""
    import re
    return [int(text) if text.isdigit() else text.lower() 
            for text in re.split(r'(\d+)', s)]


def extract_images_from_archive(
    archive_path: str, output_dir: Optional[str] = None, *, preserve_existing: bool = False,
    digest: Optional[str] = None, cancelled: Optional[Callable[[], bool]] = None,
) -> Tuple[List[str], str]:
    """
    从压缩包/文档中提取图片
    
    Args:
        archive_path: 压缩包/文档路径
        output_dir: 输出目录，如果为 None 则使用临时目录
        preserve_existing: 保护输出目录中的旧版解包文件，避免并发变更时清空旧报告的来源
        digest: 当前扫描读取的归档内容摘要，在同一次查找和解包中复用
        cancelled: 检查后台扫描是否已取消
    
    Returns:
        (提取的图片路径列表, 输出目录)
    """
    digest = digest or archive_digest(archive_path, cancelled)
    if output_dir is None:
        output_dir = get_temp_extract_dir(archive_path, digest=digest)
    expected_meta = _build_extract_meta(archive_path, digest)

    # 如果目录已存在且缓存元数据一致，直接返回缓存结果
    if os.path.exists(output_dir):
        existing_images = _cached_images(output_dir, expected_meta)
        if existing_images is not None:
            return existing_images, output_dir
        if os.listdir(output_dir):
            if preserve_existing:
                # The source or cache may have changed since selecting a directory.
                raise FileExistsError(f"Archive extraction directory changed: {output_dir}")
            _clear_extract_output_dir(output_dir)
    else:
        os.makedirs(output_dir, exist_ok=True)
    
    ext = os.path.splitext(archive_path)[1].lower()
    
    if ext == '.pdf':
        images = extract_images_from_pdf(archive_path, output_dir)
    elif ext == '.epub':
        images = extract_images_from_epub(archive_path, output_dir)
    elif ext in {'.cbz', '.zip'}:
        images = extract_images_from_cbz(archive_path, output_dir)
    elif ext == '.cbr':
        images = extract_images_from_cbr(archive_path, output_dir)
    else:
        raise ValueError(f"不支持的文件格式: {ext}")

    if _build_extract_meta(archive_path, archive_digest(archive_path, cancelled)) != expected_meta:
        raise OSError(f"Archive changed during extraction: {archive_path}")
    expected_meta["image_names"] = sorted(os.path.basename(path) for path in images)
    _write_extract_meta(output_dir, expected_meta)
    return images, output_dir


def cleanup_temp_archives():
    """清理所有临时解压目录"""
    base_temp = os.path.join(tempfile.gettempdir(), 'manga_translator_archives')
    if os.path.exists(base_temp):
        shutil.rmtree(base_temp, ignore_errors=True)


def cleanup_archive_temp(archive_path: str, *, extracted_dir: Optional[str] = None):
    """Use the captured extraction directory even after the source changes."""
    temp_dir = os.path.abspath(extracted_dir or get_temp_extract_dir(archive_path))
    root = os.path.join(tempfile.gettempdir(), "manga_translator_archives")
    expected = _archive_cache_id(archive_path)
    if (
        os.path.realpath(os.path.dirname(temp_dir)) != os.path.realpath(root)
        or not re.fullmatch(rf"{expected}_(?:[0-9a-f]{{20}}(?:_[1-9][0-9]*)?|missing)", os.path.basename(temp_dir))
        or os.path.islink(temp_dir) or os.path.isjunction(temp_dir)
    ):
        raise ValueError("Unexpected archive cache path")
    if os.path.isdir(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)
