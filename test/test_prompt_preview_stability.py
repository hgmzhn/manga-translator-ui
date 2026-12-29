import _bootstrap  # noqa: F401

import gc
import json
import sys
from types import SimpleNamespace

import yaml
from PyQt6 import sip
from PyQt6.QtCore import QAbstractAnimation, QEvent, QPointF, Qt, QTimer
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget
from qfluentwidgets import (
    ListWidget,
    PlainTextEdit,
    PopUpAniStackedWidget,
    SegmentedWidget,
    TableWidget,
    Theme,
    setTheme,
)
from qfluentwidgets.common.style_sheet import styleSheetManager

from ui.main_page import layout as layout_parts
from ui.main_page.pages.prompt_page import create_prompt_page
from ui.qfluentwidgets_patches import (
    _get_shared_windowsvista_style,
    install_qfluentwidgets_safety_patches,
    safe_update_dynamic_style,
)
from ui.secondary_pages.prompt_preview import PromptPreviewPanel
from ui.widgets.widget_cleanup import delete_widget


_APP = None


def _ensure_app():
    global _APP
    app = QApplication.instance()
    if app is None:
        _APP = QApplication([])
        app = _APP
    return app


def _flush_deferred_deletes(app: QApplication) -> None:
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    gc.collect()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_qfluentwidgets_safety_patches_installed_and_shared_style():
    app = _ensure_app()
    install_qfluentwidgets_safety_patches()

    import qfluentwidgets.common.style_sheet as ss
    import qfluentwidgets.components.widgets.command_bar as cb
    import qfluentwidgets.components.widgets.line_edit as le
    import qfluentwidgets.components.widgets.table_view as tv
    import qfluentwidgets.components.widgets.tree_view as trv

    for mod in (ss, cb, le, tv, trv):
        assert mod.updateDynamicStyle is safe_update_dynamic_style

    if sys.platform == "win32":
        s1 = _get_shared_windowsvista_style()
        s2 = _get_shared_windowsvista_style()
        assert s1 is not None
        assert s1 is s2
        assert s1.parent() is app


def test_plain_text_edit_and_table_widget_recreation_under_gc():
    """Regression: unpatched updateDynamicStyle crashed on iteration 2 with 0xC0000005."""
    app = _ensure_app()
    install_qfluentwidgets_safety_patches()

    host = QWidget()
    lay = QVBoxLayout(host)
    host.show()

    try:
        for _ in range(20):
            edit = PlainTextEdit(host)
            lay.addWidget(edit)
            app.processEvents()
            lay.removeWidget(edit)
            delete_widget(edit)
            app.processEvents()
            gc.collect()

            table = TableWidget(host)
            table.setBorderVisible(True)
            table.setRowCount(2)
            table.setColumnCount(2)
            lay.addWidget(table)
            app.processEvents()
            table.setBorderVisible(False)
            lay.removeWidget(table)
            delete_widget(table)
            app.processEvents()
            gc.collect()
    finally:
        host.close()
        _flush_deferred_deletes(app)


def test_delete_widget_stops_popup_ani_stacked_widget_animations():
    app = _ensure_app()
    host = QWidget()
    lay = QVBoxLayout(host)
    stack = PopUpAniStackedWidget(host)
    page0 = QWidget(stack)
    page1 = QWidget(stack)
    stack.addWidget(page0)
    stack.addWidget(page1)
    lay.addWidget(stack)
    host.show()
    app.processEvents()

    stack.setCurrentIndex(1)
    active_ani = stack._ani
    assert active_ani is not None
    assert active_ani.state() == QAbstractAnimation.State.Running

    lay.removeWidget(stack)
    delete_widget(stack)
    assert active_ani.state() == QAbstractAnimation.State.Stopped
    assert stack._ani is None
    assert stack.aniInfos == []

    host.close()
    _flush_deferred_deletes(app)


def test_prompt_preview_lazy_glossary_tabs_populate_on_click(tmp_path):
    app = _ensure_app()
    prompt_file = tmp_path / "multi_cat.yaml"
    prompt_file.write_text(
        yaml.safe_dump(
            {
                "system_prompt": "Translate manga naturally.",
                "glossary": {
                    "Person": [
                        {
                            "original": "アリス",
                            "aliases": [
                                {"original": "アリス", "translations": [{"text": "爱丽丝"}]}
                            ],
                            "overwrite": True,
                        }
                    ],
                    "Skill": [
                        {
                            "original": "エクスカリバー",
                            "aliases": [
                                {"original": "エクスカリバー", "translations": [{"text": "誓约胜利之剑"}]}
                            ],
                            "overwrite": False,
                        }
                    ],
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    panel = PromptPreviewPanel()
    panel.resize(700, 600)
    panel.show()
    try:
        panel.load_file(str(prompt_file))
        app.processEvents()

        stacks = panel.findChildren(PopUpAniStackedWidget)
        segs = panel.findChildren(SegmentedWidget)
        assert len(stacks) == 1
        assert len(segs) == 1
        stack = stacks[0]
        seg = segs[0]
        assert stack.count() == 2

        # First tab is populated immediately; second tab is lazily deferred.
        assert len(stack.widget(0).findChildren(TableWidget)) == 1
        assert len(stack.widget(1).findChildren(TableWidget)) == 0

        # Clicking the second segmented tab populates its table on demand.
        skill_item = seg.widget("glossary_Skill")
        skill_item.click()
        app.processEvents()

        skill_tables = stack.widget(1).findChildren(TableWidget)
        assert len(skill_tables) == 1
        assert skill_tables[0].rowCount() == 1
        assert skill_tables[0].item(0, 0).text() == "エクスカリバー"
    finally:
        panel.close()
        _flush_deferred_deletes(app)


def test_prompt_preview_schedule_load_file_coalesces_and_cancels(tmp_path):
    app = _ensure_app()
    files = []
    for idx in range(4):
        p = tmp_path / f"p_{idx}.json"
        p.write_text(json.dumps({"system_prompt": f"Prompt {idx}"}), encoding="utf-8")
        files.append(str(p))

    panel = PromptPreviewPanel()
    loaded = []
    orig_load = panel.load_file

    def tracked_load(path):
        loaded.append(path)
        return orig_load(path)

    panel.load_file = tracked_load
    try:
        for path in files:
            panel.schedule_load_file(path, delay_ms=25)

        # Clicking edit before debounce completes should still emit the latest selected file.
        emitted = []
        panel.edit_requested.connect(emitted.append)
        panel._on_edit_clicked()
        assert emitted == [files[-1]]

        # Wait for debounce timer to fire once in the real event loop.
        done = []
        QTimer.singleShot(80, lambda: done.append(True))
        while not done:
            app.processEvents()

        assert loaded == [files[-1]]

        # clear() must cancel any queued debounced load.
        loaded.clear()
        panel.schedule_load_file(files[0], delay_ms=30)
        panel.clear()
        done.clear()
        QTimer.singleShot(80, lambda: done.append(True))
        while not done:
            app.processEvents()
        assert loaded == []
    finally:
        panel.close()
        _flush_deferred_deletes(app)


def test_prompt_preview_rapid_switching_with_gc_theme_and_animations(tmp_path):
    app = _ensure_app()
    setTheme(Theme.DARK)

    structured_yaml = tmp_path / "structured.yaml"
    structured_yaml.write_text(
        yaml.safe_dump(
            {
                "system_prompt": "Test system prompt",
                "translation_rules": ["Rule 1", "Rule 2"],
                "glossary": {
                    "Person": [
                        {
                            "original": f"P{i}",
                            "aliases": [{"original": f"P{i}", "translations": [{"text": f"角色{i}"}]}],
                            "overwrite": True,
                        }
                        for i in range(25)
                    ],
                    "Location": [
                        {
                            "original": f"L{i}",
                            "aliases": [{"original": f"L{i}", "translations": [{"text": f"地点{i}"}]}],
                            "overwrite": False,
                        }
                        for i in range(10)
                    ],
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    raw_yaml = tmp_path / "raw.yaml"
    raw_yaml.write_text("raw_prompt: |\n" + "  line\n" * 60, encoding="utf-8")
    colorizer_yaml = tmp_path / "colorizer.yaml"
    colorizer_yaml.write_text(
        yaml.safe_dump(
            {
                "ai_colorizer_prompt": "Colorize cleanly.",
                "colorization_rules": ["Keep hair color consistent."],
                "reference_images": [{"path": "ref.png", "description": "Main character"}],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    files = [str(structured_yaml), str(raw_yaml), str(colorizer_yaml)]

    panel = PromptPreviewPanel()
    panel.resize(720, 620)
    panel.show()
    app.processEvents()

    try:
        for i in range(60):
            stacks = panel.findChildren(PopUpAniStackedWidget)
            segs = panel.findChildren(SegmentedWidget)
            if stacks and segs and stacks[0].count() >= 2:
                keys = list(segs[0].items.keys())
                segs[0].widget(keys[1]).click()
            panel.load_file(files[i % len(files)])
            app.processEvents()
            if i % 4 == 0:
                gc.collect()
            if i % 20 == 19:
                setTheme(Theme.LIGHT if i % 40 == 19 else Theme.DARK)
                panel.apply_theme()
                app.processEvents()

        _flush_deferred_deletes(app)
        # styleSheetManager should not leak dead widgets across 60 rebuilds.
        live_count = len(styleSheetManager.widgets)
        assert live_count < 120, f"Unexpected styleSheetManager growth: {live_count}"
    finally:
        setTheme(Theme.DARK)
        panel.close()
        _flush_deferred_deletes(app)


def test_refresh_prompt_manager_updates_active_marker_in_place_without_reloading_preview():
    app = _ensure_app()

    class _SignalStub:
        def __init__(self, on_emit):
            self._on_emit = on_emit

        def emit(self, key, value):
            self._on_emit(key, value)

    state = {"active": "dict/a.yaml"}
    emitted = []

    def _on_setting_changed(key, value):
        emitted.append((key, value))
        if key == "translator.high_quality_prompt_path":
            state["active"] = value

    view = SimpleNamespace()
    view._t = lambda text, **kwargs: text.format(**kwargs) if kwargs else text
    view.prompt_list_widget = ListWidget()
    view.prompt_status_label = SimpleNamespace(setText=lambda _text: None)
    view.prompt_preview_panel = SimpleNamespace(
        calls=[],
        schedule_load_file=lambda path: view.prompt_preview_panel.calls.append(path),
        load_file=lambda path: view.prompt_preview_panel.calls.append(path),
        clear=lambda: view.prompt_preview_panel.calls.append(None),
    )
    view.controller = SimpleNamespace(get_hq_prompt_options=lambda: ["a.yaml", "b.yaml", "c.yaml"])
    view.config_service = SimpleNamespace(
        get_config=lambda: SimpleNamespace(
            translator=SimpleNamespace(high_quality_prompt_path=state["active"])
        )
    )
    view.setting_changed = _SignalStub(_on_setting_changed)
    view._refresh_prompt_manager = lambda: layout_parts.refresh_prompt_manager(view)
    view.prompt_list_widget.currentItemChanged.connect(
        lambda cur, prev: layout_parts.on_prompt_selection_changed(view, cur, prev)
    )

    try:
        # Initial population selects a.yaml and schedules preview once.
        layout_parts.refresh_prompt_manager(view)
        assert view.prompt_list_widget.count() == 3
        assert view.prompt_list_widget.item(0).text() == "* a.yaml"
        assert len(view.prompt_preview_panel.calls) == 1

        # User selects b.yaml -> schedules preview once.
        item_b = view.prompt_list_widget.item(1)
        view.prompt_list_widget.setCurrentItem(item_b)
        assert len(view.prompt_preview_panel.calls) == 2

        # User applies b.yaml (e.g. double-click or Apply button):
        # list items must be updated in-place (same QListWidgetItem objects)
        # with ZERO extra preview reloads!
        layout_parts.apply_selected_prompt(view)
        assert emitted == [("translator.high_quality_prompt_path", "dict/b.yaml")]
        assert view.prompt_list_widget.item(1) is item_b
        assert view.prompt_list_widget.item(0).text() == "a.yaml"
        assert view.prompt_list_widget.item(1).text() == "* b.yaml"
        assert not view.prompt_list_widget.item(0).font().bold()
        assert view.prompt_list_widget.item(1).font().bold()
        assert len(view.prompt_preview_panel.calls) == 2

        # Re-applying already active b.yaml should not re-emit setting_changed.
        layout_parts.apply_selected_prompt(view)
        assert len(emitted) == 1
        assert len(view.prompt_preview_panel.calls) == 2
    finally:
        view.prompt_list_widget.close()
        _flush_deferred_deletes(app)


def test_create_prompt_page_double_click_applies_without_exception():
    """End-to-end test of the real create_prompt_page() double-click signal wiring."""
    app = _ensure_app()
    uncaught = []
    orig_hook = sys.excepthook
    sys.excepthook = lambda exc_type, exc_val, exc_tb: uncaught.append((exc_type, exc_val))

    state = {"active": "dict/prompt_example.yaml"}
    emitted = []

    def _on_setting_changed(key, value):
        emitted.append((key, value))
        if key == "translator.high_quality_prompt_path":
            state["active"] = value

    view = SimpleNamespace()
    view._t = lambda text, **kwargs: text.format(**kwargs) if kwargs else text
    view.controller = SimpleNamespace(
        get_hq_prompt_options=lambda: ["prompt_example.yaml", "prompt_example.json"],
        open_dict_directory=lambda: None,
    )
    view.config_service = SimpleNamespace(
        get_config=lambda: SimpleNamespace(
            translator=SimpleNamespace(high_quality_prompt_path=state["active"])
        )
    )
    view.setting_changed = SimpleNamespace(emit=_on_setting_changed)
    view._create_new_prompt = lambda: None
    view._copy_selected_prompt = lambda: None
    view._rename_selected_prompt = lambda: None
    view._delete_selected_prompt = lambda: None
    view._open_prompt_editor = lambda _path: None
    view._refresh_prompt_manager = lambda: layout_parts.refresh_prompt_manager(view)
    view._apply_selected_prompt = lambda: layout_parts.apply_selected_prompt(view)
    view._on_prompt_selection_changed = lambda cur, prev: layout_parts.on_prompt_selection_changed(
        view, cur, prev
    )

    page = create_prompt_page(view)
    page.resize(960, 640)
    page.show()
    try:
        layout_parts.refresh_prompt_manager(view)
        app.processEvents()

        target_item = view.prompt_list_widget.item(1)
        rect = view.prompt_list_widget.visualItemRect(target_item)
        assert rect.isValid()

        viewport = view.prompt_list_widget.viewport()
        center = rect.center()
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=center)
        dbl_event = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(center),
            QPointF(viewport.mapToGlobal(center)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        app.sendEvent(viewport, dbl_event)
        QTest.qWait(80)

        assert uncaught == [], f"Uncaught exception on double-click: {uncaught}"
        assert emitted == [("translator.high_quality_prompt_path", "dict/prompt_example.json")]
        assert view.prompt_list_widget.item(1) is target_item
        assert view.prompt_list_widget.item(1).text() == "* prompt_example.json"
        assert view.prompt_list_widget.item(0).text() == "prompt_example.yaml"
    finally:
        sys.excepthook = orig_hook
        page.close()
        _flush_deferred_deletes(app)


def test_round_menu_recreation_under_gc_keeps_shared_fusion_style():
    """Regression: unpatched RoundMenu freed temporary fusion QStyle causing 0xC0000005."""
    from qfluentwidgets import RoundMenu
    import qfluentwidgets.components.widgets.menu as menu_mod

    app = _ensure_app()
    install_qfluentwidgets_safety_patches()

    shared_fusion = menu_mod.QStyleFactory.create("fusion")
    assert shared_fusion is not None
    assert shared_fusion.parent() is app

    host = QWidget()
    try:
        for _ in range(10):
            menu = RoundMenu(parent=host)
            menu.deleteLater()
            del menu
            _flush_deferred_deletes(app)
    finally:
        host.close()
        _flush_deferred_deletes(app)
