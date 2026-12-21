import _bootstrap  # noqa: F401
import json
import sys
from string import Formatter
from types import SimpleNamespace

import services
from services import i18n_service
from services.i18n_service import I18nManager
from ui.main_page import env_management
from ui.main_page.view import MainView
from utils.font_list import _font_search_placeholder

LOCALE_DIR = _bootstrap.ROOT / "desktop_qt_ui" / "locales"


def _placeholders(text: str) -> set[str]:
    return {field for _, field, _, _ in Formatter().parse(text) if field}


def test_dynamic_locale_discovery_and_resolution(tmp_path):
    (tmp_path / "zh_CN.json").write_text(
        json.dumps({"Hello": "你好"}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "en_US.json").write_text(
        json.dumps({"Hello": "Hello"}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "fr_FR.json").write_text(
        json.dumps(
            {"Hello": "Bonjour", "Search fonts…": "Rechercher des polices…"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / "ca_ES.json").write_text(
        json.dumps({"Hello": "Hola"}, ensure_ascii=False), encoding="utf-8"
    )

    manager = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="fr_CA",
    )

    locales = manager.get_available_locales()
    assert set(locales.keys()) == {"ca_ES", "en_US", "fr_FR", "zh_CN"}
    assert locales["fr_FR"].name == "Français"
    assert manager.get_current_locale() == "fr_FR"
    assert manager.translate("Hello") == "Bonjour"

    # Language-only and hyphenated codes resolve cleanly
    assert manager.set_locale("ca-ES") is True
    assert manager.get_current_locale() == "ca_ES"
    assert manager.set_locale("fr") is True
    assert manager.get_current_locale() == "fr_FR"
    assert manager.set_locale("xx_XX") is False


def test_auto_detect_and_rtl_metadata(tmp_path, monkeypatch):
    (tmp_path / "zh_CN.json").write_text("{}", encoding="utf-8")
    (tmp_path / "fr_FR.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ar_SA.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        I18nManager, "_detect_system_locale", lambda self: "fr_BE.UTF-8"
    )
    manager = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="auto",
    )
    assert manager.get_current_locale() == "fr_FR"
    assert manager.is_rtl_language("ar_SA") is True
    assert manager.is_rtl_language("fr_FR") is False
    assert manager.set_locale("ar_SA") is True
    assert manager.set_locale("auto") is True
    assert manager.get_current_locale() == "fr_FR"

    # Unknown system locale falls back to zh_CN
    monkeypatch.setattr(I18nManager, "_detect_system_locale", lambda self: "pt_BR")
    fallback_mgr = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="auto",
    )
    assert fallback_mgr.get_current_locale() == "zh_CN"


def test_translate_formats_placeholders_even_when_equal_to_key(tmp_path):
    (tmp_path / "zh_CN.json").write_text(
        json.dumps({"Found {count} prompt files.": "找到 {count} 个提示词文件。"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "en_US.json").write_text(
        json.dumps({"Found {count} prompt files.": "Found {count} prompt files."}, ensure_ascii=False),
        encoding="utf-8",
    )

    manager = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="en_US",
    )
    assert manager.translate("Found {count} prompt files.", count=4) == "Found 4 prompt files."
    assert manager.translate("Missing {count} item(s)", count=2) == "Missing 2 item(s)"


def test_font_search_placeholder_uses_i18n(tmp_path, monkeypatch):
    (tmp_path / "zh_CN.json").write_text(
        json.dumps({"Search fonts…": "搜索字体…"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "fr_FR.json").write_text(
        json.dumps({"Search fonts…": "Rechercher des polices…"}, ensure_ascii=False),
        encoding="utf-8",
    )

    manager = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="fr_FR",
    )
    monkeypatch.setattr(i18n_service, "_i18n_manager", manager)

    assert _font_search_placeholder("fr_FR") == "Rechercher des polices…"
    assert _font_search_placeholder("fr_CA") == "Rechercher des polices…"
    assert _font_search_placeholder("zh_CN") == "搜索字体…"
    # Missing key in another locale falls back to fallback_locale (zh_CN)
    assert _font_search_placeholder("es_ES") == "搜索字体…"


def test_setup_i18n_shares_singleton_with_service_container(tmp_path, monkeypatch):
    (tmp_path / "desktop_qt_ui" / "locales").mkdir(parents=True)
    (tmp_path / "desktop_qt_ui" / "locales" / "zh_CN.json").write_text("{}", encoding="utf-8")
    (tmp_path / "desktop_qt_ui" / "locales" / "fr_FR.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(i18n_service, "_i18n_manager", i18n_service._i18n_manager)
    monkeypatch.setattr(services.ServiceManager, "_container", None)

    fake_config = SimpleNamespace(
        app=SimpleNamespace(ui_language="fr_FR"),
        cli=SimpleNamespace(verbose=False),
    )
    monkeypatch.setattr(services, "LogService", lambda: SimpleNamespace(set_console_log_level=lambda *_: None))
    monkeypatch.setattr(services, "StateManager", lambda: SimpleNamespace(set_app_ready=lambda *_: None))
    monkeypatch.setattr(services, "ConfigService", lambda root: SimpleNamespace(get_config=lambda: fake_config))
    monkeypatch.setattr(services, "PresetService", lambda config_service=None: SimpleNamespace())

    container = services.ServiceContainer(str(tmp_path))
    container._init_essential_services()
    services.ServiceManager._container = container

    assert services.get_i18n_manager() is i18n_service.get_i18n_manager()
    assert services.get_i18n_manager().get_current_locale() == "fr_FR"
    assert services.get_i18n_manager().set_locale("zh_CN") is True
    assert i18n_service.get_i18n_manager().get_current_locale() == "zh_CN"


def test_main_view_refresh_ui_texts_reloads_dynamic_settings_and_combos():
    calls = []
    fake_view = SimpleNamespace(
        _t=lambda key, **kw: key.format(**kw) if kw else key,
        _settings_ui_ready=True,
        _env_api_groups_signature="sig",
        refresh_tab_titles=lambda: calls.append("refresh_tab_titles"),
        populate_theme_combo=lambda: calls.append("populate_theme_combo"),
        populate_language_combo=lambda: calls.append("populate_language_combo"),
        update_start_button_text=lambda: calls.append("update_start_button_text"),
        _clear_dynamic_settings=lambda: calls.append("_clear_dynamic_settings"),
        _create_dynamic_settings=lambda: calls.append("_create_dynamic_settings"),
        _refresh_dynamic_setting_texts=lambda: calls.append("_refresh_dynamic_setting_texts"),
        _refresh_prompt_manager=lambda: calls.append("_refresh_prompt_manager"),
        _update_workflow_mode_description=lambda idx: calls.append("_update_workflow_mode_description"),
    )

    MainView.refresh_ui_texts(fake_view)

    assert "populate_theme_combo" in calls
    assert "populate_language_combo" in calls
    assert "_refresh_prompt_manager" in calls
    assert "_clear_dynamic_settings" in calls
    assert "_create_dynamic_settings" in calls
    assert calls.index("_clear_dynamic_settings") < calls.index("_create_dynamic_settings")
    assert "_refresh_dynamic_setting_texts" not in calls


def test_refresh_preset_list_preserves_saved_preset_without_emitting():
    class _FakeCombo:
        def __init__(self):
            self._items = []
            self._idx = -1

        def blockSignals(self, _):
            pass

        def clear(self):
            self._items.clear()
            self._idx = -1

        def addItems(self, items):
            self._items.extend(items)
            if self._idx < 0 and self._items:
                self._idx = 0

        def setCurrentText(self, text):
            self._idx = self._items.index(text)

        def setCurrentIndex(self, idx):
            self._idx = idx

        def currentText(self):
            return self._items[self._idx] if 0 <= self._idx < len(self._items) else ""

        def currentIndex(self):
            return self._idx

    emitted = []
    fake_view = SimpleNamespace(
        preset_combo=_FakeCombo(),
        controller=SimpleNamespace(
            get_presets_list=lambda: ["Personal", "Work"],
            config_service=SimpleNamespace(get_current_preset=lambda: "Work"),
        ),
        _on_preset_changed=lambda name: emitted.append(name),
    )

    env_management.refresh_preset_list(fake_view, emit_change=False)

    assert fake_view.preset_combo.currentText() == "Work"
    assert emitted == []


def test_all_locale_files_complete_no_duplicates_and_valid_placeholders():
    def load_no_dups(path):
        dups = []

        def hook(pairs):
            obj = {}
            for k, v in pairs:
                if k in obj:
                    dups.append(k)
                obj[k] = v
            return obj

        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=hook)
        return data, dups

    files = {p.name: load_no_dups(p) for p in sorted(LOCALE_DIR.glob("*.json"))}
    assert "zh_CN.json" in files
    assert "fr_FR.json" in files

    zh_data, zh_dups = files["zh_CN.json"]
    assert not zh_dups

    for name, (data, dups) in files.items():
        assert not dups, f"{name} has duplicate keys: {dups}"
        assert set(data.keys()) == set(zh_data.keys()), name
        for key, value in data.items():
            assert isinstance(value, str) and value.strip(), (name, key)
            assert _placeholders(value) == _placeholders(zh_data[key]), (name, key)


def test_frozen_pyinstaller_locale_resolution(tmp_path, monkeypatch):
    exe_dir = tmp_path / "dist_app"
    exe_dir.mkdir()
    meipass_dir = exe_dir / "_internal"
    (meipass_dir / "locales").mkdir(parents=True)
    (meipass_dir / "locales" / "zh_CN.json").write_text(
        json.dumps({"Hello": "你好"}, ensure_ascii=False), encoding="utf-8"
    )
    (meipass_dir / "locales" / "fr_FR.json").write_text(
        json.dumps({"Hello": "Bonjour"}, ensure_ascii=False), encoding="utf-8"
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "MangaTranslator.exe"))
    monkeypatch.setattr(i18n_service, "__file__", str(exe_dir / "services" / "i18n_service.py"))
    monkeypatch.setattr(i18n_service, "_i18n_manager", i18n_service._i18n_manager)
    monkeypatch.setattr(services.ServiceManager, "_container", None)

    fake_config = SimpleNamespace(
        app=SimpleNamespace(ui_language="fr_FR"),
        cli=SimpleNamespace(verbose=False),
    )
    monkeypatch.setattr(services, "LogService", lambda: SimpleNamespace(set_console_log_level=lambda *_: None))
    monkeypatch.setattr(services, "StateManager", lambda: SimpleNamespace(set_app_ready=lambda *_: None))
    monkeypatch.setattr(services, "ConfigService", lambda root: SimpleNamespace(get_config=lambda: fake_config))
    monkeypatch.setattr(services, "PresetService", lambda config_service=None: SimpleNamespace())

    container = services.ServiceContainer(str(exe_dir))
    container._init_essential_services()

    manager = container.services["i18n"]
    assert set(manager.get_available_locales().keys()) == {"fr_FR", "zh_CN"}
    assert manager.translate("Hello") == "Bonjour"


def test_script_aware_chinese_locale_resolution(tmp_path):
    (tmp_path / "zh_CN.json").write_text(
        json.dumps({"Hello": "简体"}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "zh_TW.json").write_text(
        json.dumps({"Hello": "繁體"}, ensure_ascii=False), encoding="utf-8"
    )

    manager = I18nManager(
        locale_dir=str(tmp_path),
        fallback_locale="zh_CN",
        config_language="zh_HK",
    )

    assert manager.get_current_locale() == "zh_TW"
    assert manager.translate("Hello") == "繁體"
    for trad_code in ("zh_HK", "zh_MO", "zh_Hant", "zh-Hant-TW"):
        assert manager._resolve_locale(trad_code) == "zh_TW"
    for simp_code in ("zh_CN", "zh_SG", "zh_Hans", "zh"):
        assert manager._resolve_locale(simp_code) == "zh_CN"
    assert manager._resolve_locale("xx_YY") is None


def test_readonly_missing_locale_dir_does_not_crash(tmp_path, monkeypatch):
    missing_dir = tmp_path / "readonly" / "locales"

    def fail_makedirs(*_args, **_kwargs):
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(i18n_service.os, "makedirs", fail_makedirs)
    manager = I18nManager(
        locale_dir=str(missing_dir),
        fallback_locale="zh_CN",
        config_language="auto",
    )
    assert manager.get_current_locale() == "zh_CN"
    assert manager.translate("Missing") == "Missing"


def test_main_window_refresh_navigation_texts_includes_editor_item():
    from ui.main_window import MainWindow

    class _FakeNavItem:
        def __init__(self):
            self.text = ""
            self.tooltip = ""

        def setText(self, text):
            self.text = text

        def setToolTip(self, text):
            self.tooltip = text

    editor_item = _FakeNavItem()
    settings_item = _FakeNavItem()
    fake_window = SimpleNamespace(
        _t=lambda key, **kw: f"FR:{key}",
        _main_navigation_items={"settings": settings_item, "editor": editor_item},
    )

    MainWindow._refresh_navigation_texts(fake_window)

    assert settings_item.text == "FR:Settings"
    assert editor_item.text == "FR:Editor View"
    assert editor_item.tooltip == "FR:Editor View"


def test_about_update_status_refreshes_on_language_switch(monkeypatch):
    from ui.main_page.pages import about_page

    class _FakeLabel:
        def __init__(self, text=""):
            self.text = text

        def setText(self, text):
            self.text = text

    class _FakeToggle:
        def setOnText(self, _):
            pass

        def setOffText(self, _):
            pass

    class _FakeCombo:
        def __init__(self, text):
            self._text = text

        def currentText(self):
            return self._text

    lang = {"cur": "zh"}
    translations = {
        "zh": {
            "Already Latest Version": "已是最新版本：{version}",
            "Update Source Changed": "已切换更新源：{name}",
        },
        "fr": {
            "Already Latest Version": "Déjà à jour : {version}",
            "Update Source Changed": "Source de mise à jour : {name}",
        },
    }

    def fake_t(key, **kwargs):
        template = translations[lang["cur"]].get(key, key)
        return template.format(**kwargs) if kwargs else template

    mirror_combo = _FakeCombo("GitHub 官方")
    card = SimpleNamespace(
        _about_title_label=_FakeLabel(),
        _about_subtitle_label=_FakeLabel(),
    )
    fake_view = SimpleNamespace(
        _t=fake_t,
        app_version="1.0.0",
        about_app_name=_FakeLabel(),
        about_app_description=_FakeLabel(),
        about_version_label=_FakeLabel(),
        about_preference_rows=[],
        about_auto_check_checkbox=_FakeToggle(),
        about_system_proxy_checkbox=_FakeToggle(),
        about_check_updates_button=_FakeLabel(),
        about_open_release_button=_FakeLabel(),
        about_update_source_label=_FakeLabel(),
        about_update_branch_label=_FakeLabel(),
        about_commit_label=_FakeLabel(),
        about_preferences_card=card,
        about_update_card=card,
        about_directories_card=card,
        about_links_card=card,
        about_sponsor_card=card,
        about_resource_rows=[],
        about_link_buttons=[],
        about_sponsor_button=_FakeLabel(),
        about_update_status=_FakeLabel(),
        about_update_mirror_combo=mirror_combo,
        about_update_branch_combo=_FakeCombo("Main"),
    )

    monkeypatch.setattr(about_page, "_populate_about_theme_combo", lambda _self: None)
    monkeypatch.setattr(about_page, "_populate_about_language_combo", lambda _self: None)
    monkeypatch.setattr(
        about_page,
        "_populate_about_mirror_combo",
        lambda self: setattr(self.about_update_mirror_combo, "_text", "GitHub Officiel"),
    )
    monkeypatch.setattr(about_page, "_populate_about_branch_combo", lambda _self: None)

    about_page.set_about_update_status(fake_view, "Already Latest Version", version="1.0.0")
    assert fake_view.about_update_status.text == "已是最新版本：1.0.0"

    lang["cur"] = "fr"
    about_page.refresh_about_page_texts(fake_view)
    assert fake_view.about_update_status.text == "Déjà à jour : 1.0.0"

    about_page.set_about_update_status(fake_view, "Update Source Changed", name="GitHub 官方")
    about_page.refresh_about_page_texts(fake_view)
    assert fake_view.about_update_status.text == "Source de mise à jour : GitHub Officiel"
