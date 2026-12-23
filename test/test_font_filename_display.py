import _bootstrap  # noqa: F401

import gc
import json
import os
from pathlib import Path

import pytest
from fontTools.ttLib import TTCollection, TTFont
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication

from core.config_models import RenderSettings
from manga_translator.rendering.text_render import unregister_font_file
from ui.qfluentwidgets_patches import install_qfluentwidgets_safety_patches
from ui.widgets.widget_cleanup import delete_widget
from utils import font_list

ROOT = _bootstrap.ROOT
SOURCE_FONT = ROOT / "fonts" / "anime_ace_3.ttf"
LOCALE_DIR = ROOT / "desktop_qt_ui" / "locales"
EXPECTED_LOCALES = ("en_US", "es_ES", "fr_FR", "ja_JP", "ko_KR", "zh_CN", "zh_TW")


_APP: QApplication | None = None


def _ensure_qapp() -> QApplication:
    global _APP
    app = QApplication.instance()
    if app is None:
        _APP = QApplication([])
        app = _APP
    install_qfluentwidgets_safety_patches()
    return app


def _flush_deferred_deletes(app: QApplication) -> None:
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    gc.collect()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _make_variant_font(
    dest: Path,
    family: str,
    subfamily: str = "Regular",
    *,
    localized_zh_family: str | None = None,
    weight_class: int = 400,
    is_bold: bool = False,
) -> Path:
    """Clone a small bundled TTF with custom family/subfamily/weight metadata."""
    font = TTFont(str(SOURCE_FONT))
    try:
        name_table = font["name"]
        full_name = family if subfamily == "Regular" else f"{family} {subfamily}"
        ps_name = f"{family}-{subfamily}".replace(" ", "").replace("[", "").replace("]", "")
        # Clear existing family/subfamily/full/typographic records to keep tests deterministic
        name_table.names = [
            rec for rec in name_table.names if rec.nameID not in (1, 2, 4, 6, 16, 17, 21, 22)
        ]
        # Windows Unicode BMP (en-US)
        name_table.setName(family, 1, 3, 1, 0x0409)
        name_table.setName(subfamily, 2, 3, 1, 0x0409)
        name_table.setName(full_name, 4, 3, 1, 0x0409)
        name_table.setName(ps_name, 6, 3, 1, 0x0409)
        name_table.setName(family, 16, 3, 1, 0x0409)
        name_table.setName(subfamily, 17, 3, 1, 0x0409)
        if family.isascii() and subfamily.isascii():
            name_table.setName(family, 1, 1, 0, 0)
            name_table.setName(subfamily, 2, 1, 0, 0)
            name_table.setName(full_name, 4, 1, 0, 0)
            name_table.setName(ps_name, 6, 1, 0, 0)
        if localized_zh_family:
            zh_full = (
                localized_zh_family
                if subfamily == "Regular"
                else f"{localized_zh_family} {subfamily}"
            )
            name_table.setName(localized_zh_family, 1, 3, 1, 0x0804)
            name_table.setName(subfamily, 2, 3, 1, 0x0804)
            name_table.setName(zh_full, 4, 3, 1, 0x0804)
            name_table.setName(localized_zh_family, 16, 3, 1, 0x0804)
            name_table.setName(subfamily, 17, 3, 1, 0x0804)

        if "OS/2" in font:
            font["OS/2"].usWeightClass = weight_class
            if is_bold:
                font["OS/2"].fsSelection = (font["OS/2"].fsSelection | 0x20) & ~0x40
            else:
                font["OS/2"].fsSelection = (font["OS/2"].fsSelection & ~0x20) | 0x40
        if "head" in font:
            if is_bold:
                font["head"].macStyle |= 0x01
            else:
                font["head"].macStyle &= ~0x01
        if "DSIG" in font:
            del font["DSIG"]
        font.save(str(dest))
    finally:
        font.close()
    return dest


def _make_ttc(dest: Path, font_paths: list[Path]) -> Path:
    collection = TTCollection()
    loaded = [TTFont(str(p)) for p in font_paths]
    try:
        collection.fonts = loaded
        collection.save(str(dest))
    finally:
        for f in loaded:
            f.close()
    return dest


@pytest.fixture
def isolated_font_dir(tmp_path, monkeypatch):
    _ensure_qapp()
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()

    prev_system = font_list._SYSTEM_FONTS_ENABLED
    prev_filename = font_list._DISPLAY_FONT_FILENAME

    monkeypatch.setattr(font_list, "fonts_directory", lambda: str(fonts_dir))
    font_list.set_system_fonts_enabled(False)
    font_list.set_display_font_filename(False)
    font_list.list_font_files()

    created_combos: list[font_list.FontComboBox] = []

    def _make_combo(locale_code: str = "zh_CN") -> font_list.FontComboBox:
        combo = font_list.FontComboBox(locale_getter=lambda: locale_code)
        created_combos.append(combo)
        return combo

    try:
        yield fonts_dir, _make_combo
    finally:
        app = _ensure_qapp()
        for combo in created_combos:
            font_list._FONT_COMBO_INSTANCES.discard(combo)
            delete_widget(combo)
        created_combos.clear()
        _flush_deferred_deletes(app)
        # Release Qt's OS file handles before unlinking temporary test fonts
        for child in list(fonts_dir.iterdir()):
            unregister_font_file(str(child))
            try:
                child.unlink()
            except OSError:
                pass
        font_list.list_font_files()
        monkeypatch.undo()
        font_list._SYSTEM_FONTS_ENABLED = prev_system
        font_list._DISPLAY_FONT_FILENAME = prev_filename
        font_list._clear_font_catalog_caches()


def _entries_by_value(combo: font_list.FontComboBox) -> dict[str, str]:
    return {str(combo.itemData(i)): combo.itemText(i) for i in range(combo.count())}


def test_filename_search_and_display_toggle(isolated_font_dir, tmp_path):
    fonts_dir, make_combo = isolated_font_dir

    # 1. Single-face font with custom category prefix
    _make_variant_font(
        fonts_dir / "[反白] 定制毛边.ttf",
        family="CustomTestAlpha",
        subfamily="Regular",
    )
    # 2. Bracketed internal family name (triggers in-memory Qt name-table sanitization)
    _make_variant_font(
        fonts_dir / "[萌系-粗] 方括号字库.ttf",
        family="[toolbox]TestBracket",
        localized_zh_family="[工具箱]方括号测试体",
        subfamily="Regular",
    )
    # 3. Same family split into two physical weight files
    _make_variant_font(
        fonts_dir / "[方正-细] 双字重细体.ttf",
        family="DualWeightTest",
        subfamily="Regular",
        weight_class=400,
        is_bold=False,
    )
    _make_variant_font(
        fonts_dir / "[方正-粗] 双字重粗体.ttf",
        family="DualWeightTest",
        subfamily="Bold",
        weight_class=700,
        is_bold=True,
    )
    # 4. Multi-family TTC collection
    ttc_a = _make_variant_font(tmp_path / "ttc_a.ttf", family="TestTTCAlpha", weight_class=400)
    ttc_b = _make_variant_font(tmp_path / "ttc_b.ttf", family="TestTTCBeta", weight_class=500)
    _make_ttc(fonts_dir / "[合集] 字体包.ttc", [ttc_a, ttc_b])

    combo = make_combo("zh_CN")
    combo.refresh()

    # Default mode (display_font_filename=False): displays internal font names
    by_val_off = _entries_by_value(combo)
    alpha_val = next(v for v in by_val_off if v.startswith("CustomTestAlpha"))
    bracket_val = next(v for v in by_val_off if "TestBracket" in v)
    dual_reg_val = next(v for v in by_val_off if v == "DualWeightTest::Regular")
    dual_bold_val = next(v for v in by_val_off if v == "DualWeightTest::Bold")
    ttc_a_val = next(v for v in by_val_off if v.startswith("TestTTCAlpha"))
    ttc_b_val = next(v for v in by_val_off if v.startswith("TestTTCBeta"))

    assert by_val_off[alpha_val] == "CustomTestAlpha"
    assert by_val_off[bracket_val] == "[工具箱]方括号测试体"
    assert by_val_off[dual_reg_val] == "DualWeightTest - Regular"
    assert by_val_off[dual_bold_val] == "DualWeightTest - Bold"

    # Even with display_font_filename=False, searching by custom filename stem works
    assert "[反白] 定制毛边" in combo._font_search_terms[alpha_val]
    assert "[萌系-粗] 方括号字库" in combo._font_search_terms[bracket_val]
    assert "[方正-细] 双字重细体" in combo._font_search_terms[dual_reg_val]
    assert "[方正-粗] 双字重粗体" in combo._font_search_terms[dual_bold_val]
    assert "[合集] 字体包" in combo._font_search_terms[ttc_a_val]
    assert "[合集] 字体包" in combo._font_search_terms[ttc_b_val]

    # Verify proxy model actually filters by filename query
    menu = combo._createComboMenu()
    try:
        menu._filter_items("[萌系-粗]")
        assert menu.view._filter_model.rowCount() == 1
        row = menu.view.source_row(menu.view._filter_model.index(0, 0))
        assert menu._font_entries[row][1] == bracket_val
    finally:
        delete_widget(menu)

    # Select a font, then toggle display_font_filename=True live
    combo.setCurrentFamily(dual_bold_val)
    emitted = []
    combo.currentFontChanged.connect(lambda f: emitted.append(f.family()))

    font_list.set_display_font_filename(True)

    # Toggling display mode must preserve saved userData without firing selection change
    assert combo.currentFamily() == dual_bold_val
    assert combo.currentText() == "[方正-粗] 双字重粗体"
    assert emitted == []

    by_val_on = _entries_by_value(combo)
    assert by_val_on[alpha_val] == "[反白] 定制毛边"
    assert by_val_on[bracket_val] == "[萌系-粗] 方括号字库"
    assert by_val_on[dual_reg_val] == "[方正-细] 双字重细体"
    assert by_val_on[dual_bold_val] == "[方正-粗] 双字重粗体"
    assert by_val_on[ttc_a_val] == "[合集] 字体包 (TestTTCAlpha)"
    assert by_val_on[ttc_b_val] == "[合集] 字体包 (TestTTCBeta)"

    # Original font names remain searchable when displaying filenames
    assert "customtestalpha" in combo._font_search_terms[alpha_val]
    assert "方括号测试体" in combo._font_search_terms[bracket_val]

    # Toggle back OFF restores original display while preserving currentFamily
    font_list.set_display_font_filename(False)
    assert combo.currentFamily() == dual_bold_val
    assert combo.currentText() == "DualWeightTest - Bold"
    assert emitted == []


def test_filename_rename_refreshes_display(isolated_font_dir):
    fonts_dir, make_combo = isolated_font_dir
    original = _make_variant_font(
        fonts_dir / "[旧分类] 字体A.ttf",
        family="RenameTestFont",
    )
    font_list.set_display_font_filename(True)

    combo = make_combo("zh_CN")
    combo.refresh()
    by_val = _entries_by_value(combo)
    val = next(v for v in by_val if v.startswith("RenameTestFont"))
    assert by_val[val] == "[旧分类] 字体A"

    # Full rename (release OS file handle held by offscreen FreeType on Windows)
    unregister_font_file(str(original))
    renamed = fonts_dir / "[新分类] 字体A.ttf"
    os.rename(original, renamed)
    combo.refresh()
    assert _entries_by_value(combo)[val] == "[新分类] 字体A"

    # Case-only rename (important on case-preserving filesystems like Windows)
    unregister_font_file(str(renamed))
    case_renamed = fonts_dir / "[新分类] 字体a.ttf"
    os.rename(renamed, case_renamed)
    combo.refresh()
    assert _entries_by_value(combo)[val] == "[新分类] 字体a"


def test_non_ansi_unicode_filename_registers_via_data_fallback(isolated_font_dir):
    fonts_dir, make_combo = isolated_font_dir
    # Contains Hangul + Kana + Han so it falls outside CP1252, CP936, and Shift-JIS alike
    _make_variant_font(
        fonts_dir / "[한글-かな] 多语种测试.ttf",
        family="UnicodePathTestFont",
    )
    font_list.set_display_font_filename(True)

    combo = make_combo("zh_CN")
    combo.refresh()
    by_val = _entries_by_value(combo)
    val = next(v for v in by_val if v.startswith("UnicodePathTestFont"))
    assert by_val[val] == "[한글-かな] 多语种测试"
    assert "[한글-かな]" in combo._font_search_terms[val]


def test_apply_filename_display_disambiguates_same_family_styles_and_preserves_system_fonts():
    entries = [
        font_list._FontCatalogEntry(
            display="Arial",
            value="Arial::Regular",
            search_aliases=("Arial",),
            selection_aliases=("Arial::Regular",),
            candidate_key=(),
            project_stems=(),
        ),
        font_list._FontCatalogEntry(
            display="VarFont - Regular",
            value="VarFont::Regular",
            search_aliases=("VarFont", "[可变] 测试"),
            selection_aliases=("VarFont::Regular",),
            candidate_key=(),
            project_stems=("[可变] 测试",),
        ),
        font_list._FontCatalogEntry(
            display="VarFont - Bold",
            value="VarFont::Bold",
            search_aliases=("VarFont", "[可变] 测试"),
            selection_aliases=("VarFont::Bold",),
            candidate_key=(),
            project_stems=("[可变] 测试",),
        ),
    ]
    result = {e.value: e.display for e in font_list._apply_filename_display(entries)}
    assert result["Arial::Regular"] == "Arial"
    assert result["VarFont::Regular"] == "[可变] 测试 - Regular"
    assert result["VarFont::Bold"] == "[可变] 测试 - Bold"


def test_display_font_filename_setting_and_locales_wired():
    assert RenderSettings().display_font_filename is False

    example_cfg = json.loads((ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    assert example_cfg["render"]["display_font_filename"] is False

    layout = json.loads(
        (ROOT / "desktop_qt_ui" / "ui" / "main_page" / "settings_tab_layout.json").read_text(
            encoding="utf-8"
        )
    )
    typesetting_items = next(tab["items"] for tab in layout["tabs"] if tab["id"] == "tab_custom_4")
    idx_disable = typesetting_items.index("render.disable_system_fonts")
    idx_filename = typesetting_items.index("render.display_font_filename")
    assert idx_filename == idx_disable + 1

    for locale in EXPECTED_LOCALES:
        path = LOCALE_DIR / f"{locale}.json"
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{locale}.json should use LF line endings"
        data = json.loads(raw.decode("utf-8"))
        assert data.get("label_display_font_filename"), f"Missing label in {locale}"
        assert data.get("desc_render_display_font_filename"), f"Missing desc in {locale}"
