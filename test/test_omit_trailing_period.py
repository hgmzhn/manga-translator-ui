"""末尾句号省略开关的行为测试。"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop_qt_ui"))

from manga_translator.utils.translation_text import (  # noqa: E402
    strip_trailing_period,
    strip_trailing_period_from_value,
)


def test_strips_one_final_period():
    assert strip_trailing_period("你好。") == "你好"
    assert strip_trailing_period("Hello.") == "Hello"
    assert strip_trailing_period("你好，") == "你好"


def test_keeps_closing_quote_and_whitespace():
    assert strip_trailing_period("你好。”") == "你好”"
    assert strip_trailing_period("你好。 ") == "你好 "
    assert strip_trailing_period("“你好。”") == "“你好”"


def test_leaves_other_punctuation_untouched():
    assert strip_trailing_period("你好？") == "你好？"
    assert strip_trailing_period("你好！") == "你好！"
    assert strip_trailing_period("你好……") == "你好……"
    assert strip_trailing_period("你好") == "你好"
    assert strip_trailing_period("") == ""


def test_only_last_period_is_removed():
    assert strip_trailing_period("你。好。") == "你。好"
    # 连续两个句号只删一个，避免把"……"类写法吞掉
    assert strip_trailing_period("好。。") == "好。"


def test_zero_width_characters_after_period_do_not_block_stripping():
    """LLM 常在句号后带零宽空格/ZWJ，肉眼看不见却会挡掉去句号。"""
    for tail in ("\u200b", "\ufeff", "\u2060", "\u200d"):
        assert strip_trailing_period(f"你好。{tail}") == f"你好{tail}"
    assert strip_trailing_period("你好。\u200b ") == "你好\u200b "


def test_ascii_ellipsis_is_preserved():
    assert strip_trailing_period("Hello...") == "Hello..."
    assert strip_trailing_period("Hello....") == "Hello...."
    # 两个点是笔误而非省略号，仍按一个句读处理
    assert strip_trailing_period("Hello..") == "Hello."


def test_trailing_break_markers_do_not_block_stripping():
    assert strip_trailing_period("你好。[BR]") == "你好[BR]"
    assert strip_trailing_period("你好。【BR】") == "你好【BR】"
    assert strip_trailing_period("你好。<br/>") == "你好<br/>"
    assert strip_trailing_period("你好。 [BR]  ") == "你好 [BR]  "


def test_alternating_closer_and_zero_width_tail():
    """闭合符与零宽字符交替出现时也要能剥到句号。"""
    assert strip_trailing_period("你好。\u200b”") == "你好\u200b”"
    assert strip_trailing_period("你好。”\u200b") == "你好”\u200b"


def test_rich_text_zero_width_tail_is_stripped():
    doc = _rich_doc(("你好。\u200b", {}))

    result = strip_trailing_period_from_value(doc)

    assert result["blocks"][0]["inlines"][0]["text"] == "你好\u200b"


def test_none_and_non_text_values_pass_through():
    assert strip_trailing_period_from_value(None) is None
    assert strip_trailing_period_from_value(123) == 123


def _rich_doc(*runs):
    return {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {"type": "text", "text": text, "style": style} for text, style in runs
                ],
            }
        ],
    }


def test_rich_text_strips_only_last_run():
    doc = _rich_doc(("你好", {}), ("。", {"bold": True}))

    result = strip_trailing_period_from_value(doc)

    assert result is not doc
    assert result["blocks"][0]["inlines"][0]["text"] == "你好"
    assert result["blocks"][0]["inlines"][1]["text"] == ""
    # 原始文档不被修改
    assert doc["blocks"][0]["inlines"][1]["text"] == "。"


def test_rich_text_with_ruby_keeps_annotation():
    doc = {
        "format": "richtext.v1",
        "blocks": [
            {
                "type": "paragraph",
                "inlines": [
                    {
                        "type": "ruby",
                        "base": [{"type": "text", "text": "汉。", "style": {}}],
                        "text": [{"type": "text", "text": "かん", "style": {}}],
                    }
                ],
            }
        ],
    }

    result = strip_trailing_period_from_value(doc)

    ruby = result["blocks"][0]["inlines"][0]
    assert ruby["base"][0]["text"] == "汉"
    assert ruby["text"][0]["text"] == "かん"


def test_rich_text_without_trailing_period_is_unchanged():
    doc = _rich_doc(("你好", {}))

    assert strip_trailing_period_from_value(doc) == doc


def test_render_parameters_reads_global_switch():
    from services.render_parameter_service import RenderParameters

    params = RenderParameters.from_dict({"omit_trailing_period": True})

    assert params.omit_trailing_period is True
    assert RenderParameters().omit_trailing_period is False


class _FakeRegion:
    def __init__(self, translation="", rich=None):
        self.translation = translation
        self.translation_rich = rich
        self._translation = translation

    def get_translation_for_rendering(self):
        return self.translation_rich if self.translation_rich is not None else self.translation

    def set_translation_rich(self, value, sync_plain=False):
        self.translation_rich = value
        if sync_plain:
            self._translation = "".join(
                inline.get("text", "")
                for block in value.get("blocks", [])
                for inline in block.get("inlines", [])
            )


def _config(enabled):
    return SimpleNamespace(render=SimpleNamespace(omit_trailing_period=enabled))


def test_rendering_helper_respects_switch():
    from manga_translator.rendering import _apply_omit_trailing_period

    disabled = _FakeRegion("你好。")
    assert _apply_omit_trailing_period([disabled], _config(False)) == []
    assert disabled.translation == "你好。"

    enabled = _FakeRegion("你好。")
    snapshots = _apply_omit_trailing_period([enabled], _config(True))
    assert enabled.translation == "你好"
    assert len(snapshots) == 1


def test_rendering_helper_rewrites_rich_text():
    from manga_translator.rendering import _apply_omit_trailing_period

    region = _FakeRegion("你好。", rich=_rich_doc(("你好。", {})))
    _apply_omit_trailing_period([region], _config(True))

    assert region.translation_rich["blocks"][0]["inlines"][0]["text"] == "你好"


def test_rendering_restores_original_period_after_render():
    """渲染期的去句号必须撤回，否则会写回工程、关掉开关也回不来。"""
    from manga_translator.rendering import (
        _apply_omit_trailing_period,
        _restore_omit_trailing_period,
    )

    region = _FakeRegion("你好。")
    snapshots = _apply_omit_trailing_period([region], _config(True))
    assert region.translation == "你好"

    _restore_omit_trailing_period(snapshots)
    assert region.translation == "你好。"


def test_rendering_restore_keeps_layout_rewrites():
    """布局自己改写过的文本不回滚，避免把正常改写也吞掉。"""
    from manga_translator.rendering import (
        _apply_omit_trailing_period,
        _restore_omit_trailing_period,
    )

    region = _FakeRegion("你好。")
    snapshots = _apply_omit_trailing_period([region], _config(True))
    region.translation = "你好[BR]世界"

    _restore_omit_trailing_period(snapshots)
    assert region.translation == "你好[BR]世界"


def test_rendering_restore_fixes_translation_raw():
    from manga_translator.rendering import (
        _apply_omit_trailing_period,
        _restore_omit_trailing_period,
    )

    region = _FakeRegion("你好。")
    snapshots = _apply_omit_trailing_period([region], _config(True))
    region.translation_raw = "你好"

    _restore_omit_trailing_period(snapshots)
    assert region.translation == "你好。"
    assert region.translation_raw == "你好。"


def test_switch_is_registered_once_in_settings_layout():
    """设置页只按布局清单渲染；漏登记会导致开关整行不显示。"""
    layout = json.loads(
        (ROOT / "desktop_qt_ui" / "ui" / "main_page" / "settings_tab_layout.json").read_text(
            encoding="utf-8"
        )
    )
    dotted = "render.omit_trailing_period"
    assert sum(tab["items"].count(dotted) for tab in layout["tabs"]) == 1

    items = [item for tab in layout["tabs"] for item in tab["items"]]
    assert items.index(dotted) == items.index("render.remove_linebreak_punctuation") + 1


def test_switch_defaults_off_in_release_config_and_model():
    from core.config_models import RenderSettings

    assert RenderSettings().omit_trailing_period is False

    release = json.loads((ROOT / "config" / "config-example.json").read_text(encoding="utf-8"))
    assert release["render"]["omit_trailing_period"] is False


def test_switch_labels_exist_in_every_locale():
    locale_dir = ROOT / "desktop_qt_ui" / "locales"
    catalogs = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(locale_dir.glob("*.json"))
    }
    assert len(catalogs) >= 6

    for locale, catalog in catalogs.items():
        assert catalog["label_omit_trailing_period"].strip(), locale
        assert catalog["desc_render_omit_trailing_period"].strip(), locale
        if locale != "zh_CN":
            # 没有翻译时会回落到中文，这里避免新开关在英文/日文界面露中文
            assert catalog["label_omit_trailing_period"] != catalogs["zh_CN"][
                "label_omit_trailing_period"
            ], locale
