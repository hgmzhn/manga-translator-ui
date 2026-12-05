"""Qt 字体数据库共享 helper。

系统字体和应用字体按具体 family/style 展示，同一物理字体的多个入口合并。
项目 ``fonts/`` 中的文件注册进 Qt，编辑器保存明确的家族和样式。

注册统一走 ``text_render.register_font_file``：家族名以 ``[`` 开头的字体
（如 "[工具箱]xxx-简繁"）会被 Qt 的 "Family [Foundry]" 语法解析成空家族名，
QFont 匹配固定落到同一字体；注册层会自动改写为去掉方括号的内存副本。
"""

import hashlib
import logging
import os
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from manga_translator.rendering.text_render import (
    font_registry_revision,
    qt_family_is_ambiguous,
    register_font_file,
    strip_qt_foundry_brackets,
    unregister_font_file,
)
from PyQt6.QtGui import (
    QFont,
    QFontDatabase,
    QGuiApplication,
    QRawFont,
)

from .resource_helper import resource_path

logger = logging.getLogger("manga_translator")

FONT_FILE_EXTENSIONS = (".ttf", ".otf", ".ttc")
FONT_STYLE_SEPARATOR = "::"
_REGISTERED_FONT_FAMILIES: dict[str, list[str]] = {}
_ORIGINAL_FONT_DISPLAY_NAMES: dict[str, str] = {}
_SYSTEM_FONTS_ENABLED = True
_FONT_CATALOG_LISTENERS: list[Callable[[bool], None]] = []
_FONT_DIRECTORY_SIGNATURE: tuple | None = None
_FONT_FILE_SIGNATURES: dict[str, tuple] = {}
_FONT_REGISTRY_REVISION = -1
_FONT_DATABASE_APP = None
_FONT_FILE_LIST_CACHE: tuple[tuple[str, str], ...] = ()
_FONT_FAMILY_CACHE: dict[bool, tuple[str, ...]] = {}


def is_system_fonts_enabled() -> bool:
    """Return whether system fonts are currently included in font catalogs."""
    return _SYSTEM_FONTS_ENABLED


def register_font_catalog_listener(callback: Callable[[bool], None]) -> None:
    """Register a callback notified when font catalog visibility settings change."""
    if callback not in _FONT_CATALOG_LISTENERS:
        _FONT_CATALOG_LISTENERS.append(callback)


def unregister_font_catalog_listener(callback: Callable[[bool], None]) -> None:
    """Unregister a previously registered font catalog listener."""
    try:
        _FONT_CATALOG_LISTENERS.remove(callback)
    except ValueError:
        pass


def _clear_font_catalog_caches() -> None:
    _FONT_FAMILY_CACHE.clear()
    _font_name_records.cache_clear()
    _font_family_name_records.cache_clear()
    _font_candidate_key.cache_clear()
    _resolved_font_identity.cache_clear()
    localized_font_family.cache_clear()
    _font_styles.cache_clear()
    _list_font_style_entries_cached.cache_clear()
    _resolve_catalog_value.cache_clear()
    _cached_qfont_for_value.cache_clear()


def fonts_directory() -> str:
    """字体目录绝对路径（打包后位于 app.exe 同级）。"""
    return resource_path("fonts")


def list_font_files() -> list[tuple[str, str]]:
    """Refresh file registrations, including deletion and in-place replacement."""
    global _FONT_DIRECTORY_SIGNATURE, _FONT_FILE_LIST_CACHE
    global _FONT_REGISTRY_REVISION, _FONT_DATABASE_APP
    fonts_dir = fonts_directory()
    signatures = {}
    font_files = []
    try:
        with os.scandir(fonts_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(FONT_FILE_EXTENSIONS):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except FileNotFoundError:
                    continue  # A file may disappear while the directory is scanned.
                path = os.path.normcase(os.path.abspath(entry.path))
                signatures[path] = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                font_files.append((os.path.splitext(entry.name)[0], entry.name))
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Failed to scan font directory: %s", exc)
        return list(_FONT_FILE_LIST_CACHE)
    signature = tuple(sorted(signatures.items()))
    files_changed = signature != _FONT_DIRECTORY_SIGNATURE
    if files_changed:
        _FONT_FILE_LIST_CACHE = tuple(
            sorted(font_files, key=lambda item: (item[0].casefold(), item[1]))
        )
        _FONT_DIRECTORY_SIGNATURE = signature

    app = QGuiApplication.instance()
    if app is not None:
        if _FONT_DATABASE_APP is not app:
            app.fontDatabaseChanged.connect(_clear_font_catalog_caches)
            _FONT_DATABASE_APP = app
        for path in set(_REGISTERED_FONT_FAMILIES) - signatures.keys():
            if unregister_font_file(path):
                _REGISTERED_FONT_FAMILIES.pop(path, None)
                _FONT_FILE_SIGNATURES.pop(path, None)
        for _stem, filename in _FONT_FILE_LIST_CACHE:
            path = os.path.normcase(os.path.abspath(os.path.join(fonts_dir, filename)))
            if (
                _FONT_FILE_SIGNATURES.get(path) == signatures[path]
                and _REGISTERED_FONT_FAMILIES.get(path)
            ):
                continue
            _REGISTERED_FONT_FAMILIES[path] = register_font_file(path)
            _FONT_FILE_SIGNATURES[path] = signatures[path]
        revision = font_registry_revision()
        if files_changed or revision != _FONT_REGISTRY_REVISION:
            _ORIGINAL_FONT_DISPLAY_NAMES.clear()
            for path in _REGISTERED_FONT_FAMILIES:
                _remember_original_font_names(path)
            _clear_font_catalog_caches()
            _FONT_REGISTRY_REVISION = revision
    return list(_FONT_FILE_LIST_CACHE)


def list_font_families(include_system: bool | None = None) -> list[str]:
    """Return the scalable project and optional system font families."""
    if QGuiApplication.instance() is None:
        return []
    list_font_files()
    if include_system is None:
        include_system = _SYSTEM_FONTS_ENABLED
    include_system = bool(include_system)
    cached = _FONT_FAMILY_CACHE.get(include_system)
    if cached is not None:
        return list(cached)
    families = {
        name
        for name in QFontDatabase.families()
        if name and not qt_family_is_ambiguous(name) and QFontDatabase.isScalable(name)
    }
    if not include_system:
        project_families = {
            family
            for families_for_file in _REGISTERED_FONT_FAMILIES.values()
            for family in families_for_file
        }
        families.intersection_update(project_families)
    result = tuple(sorted(families, key=str.casefold))
    _FONT_FAMILY_CACHE[include_system] = result
    return list(result)


def _search_key(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _remember_original_font_names(path: str) -> None:
    """Remember bracketed names that registration sanitizes for safe Qt use."""
    if not path.lower().endswith((".ttf", ".otf")):
        return
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(path, lazy=True)
        try:
            for record in font["name"].names:
                if record.nameID not in (1, 16, 21):
                    continue
                try:
                    original = record.toUnicode().strip()
                except UnicodeDecodeError:
                    continue
                sanitized = strip_qt_foundry_brackets(original)
                if original and sanitized != original:
                    _ORIGINAL_FONT_DISPLAY_NAMES.setdefault(
                        _search_key(sanitized), original
                    )
        finally:
            font.close()
    except Exception as exc:
        logger.debug("Failed to read original font name for %s: %s", path, exc)


def _original_font_display_name(name: str) -> str:
    return _ORIGINAL_FONT_DISPLAY_NAMES.get(_search_key(name), name)


@lru_cache(maxsize=None)
def _font_name_records(family: str, style: str = "") -> tuple[tuple[int, str, str], ...]:
    """Return ``(name id, language tag, value)`` records from Qt's font face."""
    records: list[tuple[int, str, str]] = []
    try:
        from fontTools.ttLib import TTFont, newTable
        from fontTools.ttLib.tables._n_a_m_e import _MAC_LANGUAGES, _WINDOWS_LANGUAGES

        data = bytes(_raw_font_for_selection(family, style).fontTable("name"))
        if data:
            table = newTable("name")
            table.decompile(data, TTFont())
            for record in table.names:
                if record.nameID not in (1, 2, 4, 6, 16, 17, 21, 22):
                    continue
                try:
                    value = record.toUnicode().strip()
                except UnicodeDecodeError:
                    continue
                if not value:
                    continue
                if record.platformID == 3:
                    language = _WINDOWS_LANGUAGES.get(record.langID, "")
                elif record.platformID == 1:
                    language = _MAC_LANGUAGES.get(record.langID, "")
                elif record.platformID == 0 and record.langID >= 0x8000:
                    tags = getattr(table, "langTagRecord", ())
                    tag_index = record.langID - 0x8000
                    language = (
                        tags[tag_index].toUnicode() if tag_index < len(tags) else ""
                    )
                else:
                    language = ""
                records.append((record.nameID, language, value))
    except Exception as exc:
        logger.debug("Failed to read localized font name for %s: %s", family, exc)
    return tuple(dict.fromkeys(records))


@lru_cache(maxsize=None)
def _font_family_name_records(
    family: str, style: str = ""
) -> tuple[tuple[int, str, str], ...]:
    return tuple(
        record for record in _font_name_records(family, style)
        if record[0] in (1, 16, 21)
    )


def _raw_font_for_selection(family: str, style: str = "") -> QRawFont:
    font = QFontDatabase.font(family, style, 12) if style else QFont(family, 12)
    return QRawFont.fromFont(font)


# Compare inexpensive metadata before reading large outline/layout tables. Equal
# names or equal weight/style attributes alone never establish face identity.
_FONT_METADATA_TABLES = ("name", "head", "OS/2", "maxp")
_FONT_RENDER_TABLES = (
    "cmap", "hhea", "hmtx", "loca", "glyf", "CFF ", "CFF2", "post",
    "vhea", "vmtx", "VORG", "cvt ", "fpgm", "prep", "gasp",
    "GSUB", "GPOS", "GDEF", "BASE", "JSTF", "MATH", "kern",
    "COLR", "CPAL", "CBDT", "CBLC", "EBDT", "EBLC", "EBSC", "sbix", "SVG ",
    "fvar", "gvar", "avar", "cvar", "HVAR", "VVAR", "MVAR", "STAT",
    "morx", "mort", "kerx", "ankr", "trak", "bsln", "just", "lcar", "opbd", "prop", "feat",
    "Silf", "Glat", "Gloc", "Feat", "Sill",
)


def _font_tables_digest(raw: QRawFont, tags: tuple[str, ...]) -> bytes:
    digest = hashlib.sha256()
    for tag in tags:
        data = bytes(raw.fontTable(tag))
        digest.update(tag.encode("ascii"))
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.digest()


@lru_cache(maxsize=None)
def _font_candidate_key(family: str, style: str = "") -> tuple:
    try:
        raw = _raw_font_for_selection(family, style)
        if not raw.isValid() or not raw.fontTable("name") or not raw.fontTable("head"):
            return ()
        # QRawFont does not expose resolved variation coordinates. Never merge
        # variable-font instances on the strength of their shared SFNT tables.
        if raw.fontTable("fvar"):
            return ()
        # A failed Qt match may silently return the default font. Such entries
        # must not be deduplicated with that unrelated fallback family.
        names = {
            name.casefold()
            for _id, _lang, name in _font_family_name_records(family, style)
        }
        if family.casefold() not in names:
            return ()
        # QRawFont.weight() can report the requested 400 even when a legacy
        # family selects a physical Heavy face. The file's OS/2 is in the digest.
        return (_font_tables_digest(raw, _FONT_METADATA_TABLES), raw.style().value)
    except Exception as exc:
        logger.debug("Failed to read font identity for %s (%s): %s", family, style, exc)
        return ()


@lru_cache(maxsize=None)
def _resolved_font_identity(family: str, style: str = "") -> tuple:
    candidate = _font_candidate_key(family, style)
    if not candidate:
        return ()
    try:
        raw = _raw_font_for_selection(family, style)
        if not any(raw.fontTable(tag) for tag in ("glyf", "CFF ", "CFF2")):
            return ()
        return (*candidate, _font_tables_digest(raw, _FONT_RENDER_TABLES))
    except Exception as exc:
        logger.debug("Failed to compare font contents for %s (%s): %s", family, style, exc)
        return ()


def _language_score(language: str, locale_code: str) -> int:
    language = str(language or "").replace("_", "-").casefold()
    locale_code = str(locale_code or "").replace("_", "-").casefold()
    locale_language = locale_code.split("-", 1)[0]
    if language == locale_code:
        return 5
    if locale_code.startswith("zh-cn") and language in {
        "zh",
        "zh-cn",
        "zh-hans",
        "zh-sg",
    }:
        return 5
    if locale_code.startswith("zh-tw") and language in {
        "zh-tw",
        "zh-hant",
        "zh-hk",
        "zh-mo",
    }:
        return 5
    if language.split("-", 1)[0] == locale_language:
        return 4
    if language.split("-", 1)[0] == "en":
        return 2
    return 1 if not language else 0


@lru_cache(maxsize=None)
def localized_font_family(
    family: str, locale_code: str, style: str = ""
) -> tuple[str, tuple[str, ...]]:
    """Return the localized display family and all searchable aliases."""
    records = _font_family_name_records(family, style)
    if not records:
        return family, (family,)

    family_key = _search_key(family)
    matching_name_ids = {
        name_id
        for name_id, _language, value in records
        if _search_key(value) == family_key
    }
    if not matching_name_ids:
        return family, (family,)
    candidates = [
        record
        for record in records
        if record[0] in matching_name_ids
    ]
    name_id_score = {16: 3, 21: 2, 1: 1}
    best = max(
        candidates,
        key=lambda record: (
            _language_score(record[1], locale_code),
            name_id_score.get(record[0], 0),
        ),
    )
    candidate_names = [record[2] for record in candidates]
    aliases = tuple(
        dict.fromkeys(
            [
                family,
                *candidate_names,
                *(_original_font_display_name(name) for name in candidate_names),
            ]
        )
    )
    return _original_font_display_name(best[2]), aliases


@lru_cache(maxsize=None)
def _font_styles(family: str) -> list[str]:
    """Return all Qt styles in stable display order, without inferring a default."""
    try:
        styles = [str(style) for style in QFontDatabase.styles(family) if str(style)]
    except Exception:
        styles = []
    if not styles:
        return [""]
    return sorted(
        styles,
        key=lambda style: (
            style.casefold() not in {"regular", "normal"},
            style.casefold(),
        ),
    )


def font_value(family: str, style: str = "") -> str:
    """Serialize a Qt selection, preserving every explicit style including Regular."""
    if not style:
        return family
    return f"{family}{FONT_STYLE_SEPARATOR}{style}"


def split_font_value(value: str) -> tuple[str, str]:
    """Return the family and optional style represented by ``font_value``."""
    family, separator, style = str(value or "").rpartition(FONT_STYLE_SEPARATOR)
    if separator and family and style:
        return family, style
    return str(value or ""), ""


@dataclass(frozen=True)
class _FontCatalogEntry:
    display: str
    value: str
    search_aliases: tuple[str, ...]
    selection_aliases: tuple[str, ...]
    candidate_key: tuple


def _canonical_font_rank(entry: _FontCatalogEntry) -> tuple:
    family, style = split_font_value(entry.value)
    records = _font_family_name_records(family, style)
    priority = min(
        (
            {16: 0, 21: 1, 1: 2}[name_id]
            for name_id, _language, name in records
            if name.casefold() == family.casefold()
        ),
        default=3,
    )
    return (
        priority, not family.isascii(), len(family),
        family.casefold(), style.casefold(), entry.value,
    )


@lru_cache(maxsize=None)
def _list_font_style_entries_cached(
    locale_code: str,
    include_system: bool,
) -> tuple[_FontCatalogEntry, ...]:
    """Merge equivalent physical faces only after enumerating every style.

    Search names are deliberately separate from the verified Qt selectors used
    to restore saved values. Neither translated names nor a shared weight imply
    that a saved selector can be redirected to another entry.
    """
    candidates: dict[tuple, list[_FontCatalogEntry]] = {}
    for family in list_font_families(include_system=include_system):
        styles = _font_styles(family)
        for style in styles:
            display, family_aliases = localized_font_family(family, locale_code, style)
            value = font_value(family, style)
            search_aliases = tuple(dict.fromkeys(
                (
                    value, *family_aliases,
                    *(name for _id, _language, name in _font_name_records(family, style)),
                    *(f"{alias} {style}" for alias in family_aliases if style),
                )
            ))
            candidate = _font_candidate_key(family, style)
            entry = _FontCatalogEntry(
                f"{display} - {style}" if style and len(styles) > 1 else display,
                value, search_aliases, (value,), candidate,
            )
            key = ("candidate", candidate) if candidate else ("entry", value)
            candidates.setdefault(key, []).append(entry)

    merged = []
    for entries in candidates.values():
        groups: dict[tuple, list[_FontCatalogEntry]] = {}
        for entry in entries:
            identity = (
                _resolved_font_identity(*split_font_value(entry.value))
                if len(entries) > 1 else ()
            )
            key = ("face", identity) if identity else ("entry", entry.value)
            groups.setdefault(key, []).append(entry)
        for group in groups.values():
            canonical = min(group, key=_canonical_font_rank)
            merged.append(_FontCatalogEntry(
                canonical.display, canonical.value,
                tuple(sorted({alias for item in group for alias in item.search_aliases})),
                tuple(sorted({alias for item in group for alias in item.selection_aliases})),
                canonical.candidate_key,
            ))

    counts = Counter(_search_key(entry.display) for entry in merged)
    return tuple(sorted((
        _FontCatalogEntry(
            f"{entry.display} ({entry.value})"
            if counts[_search_key(entry.display)] > 1 else entry.display,
            entry.value, entry.search_aliases, entry.selection_aliases, entry.candidate_key,
        )
        for entry in merged
    ), key=lambda entry: (_search_key(entry.display), entry.value)))


def _selection_key(value: str) -> str:
    # Qt names are case insensitive; search-only NFKC folding must not collapse
    # distinct persisted font names (e.g. full-width and ASCII characters).
    return str(value or "").casefold()


@lru_cache(maxsize=4096)
def _resolve_catalog_value(value: str, locale_code: str, include_system: bool) -> str:
    entries = _list_font_style_entries_cached(locale_code, include_system)
    key = _selection_key(value)
    exact = {
        entry.value for entry in entries
        if any(_selection_key(alias) == key for alias in entry.selection_aliases)
    }
    if exact:
        return next(iter(exact)) if len(exact) == 1 else value

    # Resolve legacy bare-family values through Qt's actual default, never the
    # first enumerated/sorted style. Unavailable or invalid selectors stay intact.
    family, style = split_font_value(value)
    families = {_selection_key(name): name for name in list_font_families(include_system)}
    family = families.get(_selection_key(family)) or families.get(
        _selection_key(strip_qt_foundry_brackets(family))
    )
    if not family or (style and style not in _font_styles(family)):
        return value
    candidate = _font_candidate_key(family, style)
    if not candidate:
        return value
    matches = [entry for entry in entries if entry.candidate_key == candidate]
    if not matches:
        return value
    identity = _resolved_font_identity(family, style)
    if not identity:
        return value
    values = {
        entry.value for entry in matches
        if _resolved_font_identity(*split_font_value(entry.value)) == identity
    }
    return next(iter(values)) if len(values) == 1 else value


@lru_cache(maxsize=4096)
def _cached_qfont_for_value(value: str) -> QFont:
    family, style = split_font_value(value)
    return QFontDatabase.font(family, style, 12) if style else QFont(family)


def qfont_for_value(value: str) -> QFont:
    """Build a preview font from a persisted family/style selection."""
    return QFont(_cached_qfont_for_value(str(value or "")))


def populate_font_combo(
    combo, current: str | None = None, locale_code: str = "en_US"
) -> None:
    """清空并填充字体下拉框：显示本地化名称，userData 保留 family/style。

    ``current`` 传当前 font value 时选中对应条目；
    条目不在列表里则追加一条（userData 保留原值）再选中。
    """
    combo.clear()
    combo._font_search_terms = {}
    list_font_files()
    include_system = getattr(combo, "_include_system_fonts", _SYSTEM_FONTS_ENABLED)
    for entry in _list_font_style_entries_cached(locale_code, include_system):
        display, value, aliases = entry.display, entry.value, entry.search_aliases
        combo.addItem(display, userData=value)
        combo._font_search_terms[value] = _search_key(" ".join((display, *aliases)))
    if not current:
        return
    current = _resolve_catalog_value(current, locale_code, include_system)
    for index in range(combo.count()):
        item_data = combo.itemData(index)
        if item_data == current:
            combo.setCurrentIndex(index)
            return
    family, style = split_font_value(current)
    display, aliases = localized_font_family(family, locale_code)
    if style:
        display = f"{display} - {style}"
    combo.addItem(display, userData=current)
    combo._font_search_terms[current] = _search_key(" ".join((display, *aliases)))
    combo.setCurrentIndex(combo.count() - 1)


def set_system_fonts_enabled(enabled: bool) -> None:
    """Update the shared font source policy and notify registered listeners."""
    global _SYSTEM_FONTS_ENABLED
    enabled = bool(enabled)
    _SYSTEM_FONTS_ENABLED = enabled
    for callback in list(_FONT_CATALOG_LISTENERS):
        try:
            callback(enabled)
        except Exception as exc:
            logger.debug("Font catalog listener error: %s", exc)


def __getattr__(name: str):
    """为历史 `utils.font_list.FontComboBox` 导入路径提供延迟兼容导出。"""
    if name == "FontComboBox":
        from importlib import import_module

        combo_cls = import_module("ui.widgets.font_combo_box").FontComboBox
        globals()[name] = combo_cls
        return combo_cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
