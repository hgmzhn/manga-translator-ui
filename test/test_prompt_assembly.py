import json

from manga_translator.manga_translator import MangaTranslator
from manga_translator.translators.common import (
    VALID_LANGUAGES,
    CommonTranslator,
    _flatten_prompt_data,
)


class _DummyTranslator(CommonTranslator):
    async def _translate(self, from_lang, to_lang, queries):
        return queries


def test_system_prompt_order_and_retry_cache_stability():
    translator = _DummyTranslator()
    custom_v1 = {
        "system_prompt": "Use corner brackets.",
        "glossary": {
            "Person": [{"original": "Alice", "translation": "爱丽丝"}],
        },
    }
    custom_v2 = {
        "system_prompt": "Use corner brackets.",
        "glossary": {
            "Person": [
                {"original": "Alice", "translation": "爱丽丝"},
                {"original": "Bob", "translation": "鲍勃"},
            ],
        },
    }
    line_break = {"line_break_prompt": "LINE_BREAK_RULE_MARKER"}

    prompt_0 = translator._build_system_prompt(
        "JPN",
        "CHS",
        custom_prompt_json=custom_v1,
        line_break_prompt_json=line_break,
        retry_attempt=0,
        retry_reason="",
        extract_glossary=True,
    )
    prompt_retry = translator._build_system_prompt(
        "JPN",
        "CHS",
        custom_prompt_json=custom_v1,
        line_break_prompt_json=line_break,
        retry_attempt=2,
        retry_reason="count mismatch",
        extract_glossary=True,
    )

    # Retry hints must stay out of the system prompt so prefix cache is preserved.
    assert prompt_0 == prompt_retry
    assert "Retry" not in prompt_retry
    assert "count mismatch" not in prompt_retry

    # Static sections precede dynamic user prompt / glossary.
    idx_base = prompt_0.index(f"**TARGET LANGUAGE: {VALID_LANGUAGES['CHS']}**")
    idx_line_break = prompt_0.index("LINE_BREAK_RULE_MARKER")
    idx_extract = prompt_0.index("ADDITIONAL INSTRUCTION (GLOSSARY EXTRACTION)")
    idx_format = prompt_0.index("CRITICAL OUTPUT REQUIREMENTS")
    idx_custom = prompt_0.index("**USER CUSTOM INSTRUCTIONS & GLOSSARY:**")
    assert idx_base < idx_line_break < idx_extract < idx_format < idx_custom

    # Adding glossary entries must keep the entire static prefix byte-for-byte identical.
    prompt_v2 = translator._build_system_prompt(
        "JPN",
        "CHS",
        custom_prompt_json=custom_v2,
        line_break_prompt_json=line_break,
        extract_glossary=True,
    )
    marker = "**USER CUSTOM INSTRUCTIONS & GLOSSARY:**"
    assert prompt_0.split(marker)[0] == prompt_v2.split(marker)[0]
    assert "鲍勃" in prompt_v2.split(marker)[1]

    # Retry hint still lives in the user prompt to bust exact-request response caches.
    user_retry = translator._build_user_prompt_for_texts(
        ["テスト"],
        retry_attempt=2,
        retry_reason="count mismatch",
    )
    assert "count mismatch" in user_retry


def test_hq_user_prompt_deduplicates_source_texts_and_maps_image_ids():
    translator = _DummyTranslator()
    batch_data = [
        {
            "original_texts": ["うるさい！", "黙れ！"],
            "text_order": [1, 2],
        },
        {
            "original_texts": ["待って！", None, "助けて"],
            "text_order": [3, 4, 5],
        },
    ]

    prompt = translator._build_user_prompt_for_hq(batch_data)

    # Each source text appears once (in the JSON array only), never duplicated above it.
    assert prompt.count("うるさい！") == 1
    assert prompt.count("黙れ！") == 1
    assert prompt.count("待って！") == 1
    assert prompt.count("助けて") == 1

    # Compact per-image ID mapping handles contiguous and gapped IDs cleanly.
    assert "- Image 1: IDs 1-2 (2 regions)" in prompt
    assert "- Image 2: IDs 3, 5 (2 regions)" in prompt
    assert 'numbered colored boxes matching each JSON "id"' in prompt


def test_hq_user_prompt_single_image_uses_singular_header():
    translator = _DummyTranslator()
    prompt = translator._build_user_prompt_for_hq(
        [{"original_texts": ["こんにちは"], "text_order": [1]}]
    )
    assert "The attached image has numbered colored boxes" in prompt
    assert "- Image 1: ID 1 (1 region)" in prompt
    assert prompt.count("こんにちは") == 1


def test_flatten_prompt_data_prunes_empty_fields_and_redundant_overwrite():
    blank_template = {
        "system_prompt": "",
        "glossary": {
            "Person": [
                {
                    "original": "",
                    "aliases": [
                        {
                            "original": "",
                            "translations": [{"text": "", "condition": ""}],
                        }
                    ],
                    "description": "",
                    "overwrite": False,
                }
            ],
            "Location": [],
            "Org": [],
        },
    }
    assert _flatten_prompt_data(blank_template, include_overwrite=False) == ""
    assert _flatten_prompt_data(blank_template, include_overwrite=True) == ""

    translator = _DummyTranslator()
    prompt_from_blank = translator._build_system_prompt(
        "JPN",
        "CHS",
        custom_prompt_json=blank_template,
        extract_glossary=False,
    )
    assert "**USER CUSTOM INSTRUCTIONS & GLOSSARY:**" not in prompt_from_blank

    populated = {
        "system_prompt": "  ",
        "glossary": {
            "Person": [
                {
                    "original": "Artoria",
                    "aliases": [
                        {
                            "original": "Artoria",
                            "translations": [{"text": "阿尔托莉雅", "condition": ""}],
                        }
                    ],
                    "description": "",
                    "overwrite": True,
                },
                {
                    "original": "Iris",
                    "aliases": [
                        {
                            "original": "Iris",
                            "translations": [{"text": "伊莉丝", "condition": "formal"}],
                        }
                    ],
                    "description": "",
                    "overwrite": False,
                },
            ],
            "Location": [],
        },
    }

    flat_no_extract = _flatten_prompt_data(populated, include_overwrite=False)
    assert "阿尔托莉雅" in flat_no_extract
    assert "伊莉丝" in flat_no_extract
    assert "condition: formal" in flat_no_extract
    assert "Location" not in flat_no_extract
    assert "description" not in flat_no_extract
    assert "system_prompt" not in flat_no_extract
    assert "overwrite" not in flat_no_extract

    flat_with_extract = _flatten_prompt_data(populated, include_overwrite=True)
    assert "overwrite: True" in flat_with_extract
    assert "overwrite: False" not in flat_with_extract
    assert "Location" not in flat_with_extract
    assert "description" not in flat_with_extract


def test_build_prev_context_aligns_new_terms_schema_when_extract_glossary_enabled():
    mt = object.__new__(MangaTranslator)
    mt.context_size = 2
    mt.all_page_translations = [
        [{"text": "おはよう", "translation": "早安"}],
    ]

    without_terms_raw = mt._build_prev_context(include_new_terms=False)
    without_terms_turns = json.loads(without_terms_raw)
    assert len(without_terms_turns) == 1
    assert json.loads(without_terms_turns[0]["assistant"]) == {
        "translations": [{"id": 1, "translation": "早安"}]
    }

    with_terms_raw = mt._build_prev_context(include_new_terms=True)
    with_terms_turns = json.loads(with_terms_raw)
    assert len(with_terms_turns) == 1
    assert json.loads(with_terms_turns[0]["assistant"]) == {
        "translations": [{"id": 1, "translation": "早安"}],
        "new_terms": [],
    }



