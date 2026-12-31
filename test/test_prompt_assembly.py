from manga_translator.translators.common import VALID_LANGUAGES, CommonTranslator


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
