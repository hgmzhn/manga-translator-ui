import _bootstrap  # noqa: F401

import asyncio
import json
from types import SimpleNamespace

import pytest

from manga_translator.search import (
    SearchProviderError,
    SearchResult,
    get_search_provider,
    summarize_search_results,
)
from manga_translator.search import exa as exa_module
from manga_translator.translators import term_search
from manga_translator.translators.common import merge_glossary_to_file
from ui.main_page import env_management

LOCALE_DIR = _bootstrap.ROOT / "desktop_qt_ui" / "locales"
LOCALES = ("zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR", "es_ES")

TERM_SEARCH_I18N_KEYS = {
    "Web Search",
    "Web search is not enabled",
    "label_term_search_enabled",
    "desc_translator_term_search_enabled",
    "label_term_search_provider",
    "term_search_provider_off",
    "label_term_search_type",
    "label_term_search_max_terms",
    "label_term_search_max_results",
    "label_term_search_timeout",
    "desc_translator_term_search_provider",
    "desc_translator_term_search_type",
    "desc_translator_term_search_max_terms",
    "desc_translator_term_search_max_results",
    "desc_translator_term_search_timeout",
    "label_EXA_API_KEY",
    "label_EXA_API_BASE",
    "placeholder_exa_api_base",
    "api_test_error_exa_key",
    "label_TAVILY_API_KEY",
    "label_TAVILY_API_BASE",
    "placeholder_tavily_api_base",
    "label_SERPER_API_KEY",
    "label_SERPER_API_BASE",
    "placeholder_serper_api_base",
    "api_test_error_search_key",
    "Web search provider requires no API key",
    "term_search_provider_hybrid_cascade",
    "term_search_provider_hybrid_parallel",
    "Terms",
}


@pytest.fixture(autouse=True)
def _clear_term_search_cache():
    term_search._description_cache.clear()
    yield
    term_search._description_cache.clear()


def _config(**overrides):
    values = {
        "term_search_enabled": True,
        "term_search_provider": "hybrid_parallel",
        "term_search_type": "auto",
        "term_search_max_terms": 5,
        "term_search_max_results": 3,
        "term_search_timeout": 1.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _FakeProvider:
    name = "exa"

    def __init__(self, results=None, configured=True, error=None):
        self._results = results
        self._configured = configured
        self._error = error
        self.calls = []

    def is_configured(self):
        return self._configured

    async def search(
        self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
    ):
        self.calls.append((query, num_results, timeout, search_type, objective))
        if self._error is not None:
            raise self._error
        if self._results is not None:
            return list(self._results)
        return [
            SearchResult(
                title=query, url="https://example.com", snippet=f"{query} explained."
            )
        ]


def _terms(*names, description=None, category="Item"):
    entries = []
    for name in names:
        term = {"original": name, "category": category, "aliases": []}
        if description is not None:
            term["description"] = description
        entries.append(term)
    return entries


def test_enrich_fills_missing_description_and_caps_requests():
    provider = _FakeProvider()
    terms = _terms("Excalibur", "Avalon", "Merlin")
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms, _config(term_search_max_terms=2, term_search_max_results=4), provider=provider
        )
    )

    assert [call[0] for call in provider.calls] == [
        "Excalibur ゲーム ソフト 作品",
        "Avalon ゲーム ソフト 作品",
    ]
    assert provider.calls[0][1] == 4
    assert "Excalibur" in terms[0]["description"]
    assert "Avalon" in terms[1]["description"]
    assert "description" not in terms[2]


def test_enrich_skips_terms_with_existing_description():
    provider = _FakeProvider()
    terms = _terms("Excalibur", description="Known sword")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert provider.calls == []
    assert terms[0]["description"] == "Known sword"


def test_enrich_uses_cache_across_calls():
    provider = _FakeProvider()
    first = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(first, _config(), provider=provider))
    second = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(second, _config(), provider=provider))

    assert len(provider.calls) == 1
    assert second[0]["description"] == first[0]["description"]


def test_enrich_tolerates_provider_failure():
    provider = _FakeProvider(error=SearchProviderError("boom"))
    terms = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert len(provider.calls) == 1
    assert "description" not in terms[0]


def test_enrich_disabled_without_provider_configured():
    provider = _FakeProvider(configured=False)
    terms = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert provider.calls == []
    assert "description" not in terms[0]


def test_enrich_skipped_when_provider_setting_empty():
    provider = _FakeProvider()
    terms = _terms("Excalibur")
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms, _config(term_search_enabled=None, term_search_provider=""), provider=provider
        )
    )

    assert provider.calls == []
    assert "description" not in terms[0]


def test_enrich_skipped_when_term_search_disabled():
    provider = _FakeProvider()
    terms = _terms("Excalibur")
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(term_search_enabled=False, term_search_provider="hybrid_parallel"),
            provider=provider,
        )
    )

    assert provider.calls == []
    assert "description" not in terms[0]


def test_enrich_defaults_when_config_values_missing():
    provider = _FakeProvider()
    terms = _terms("Excalibur")
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(term_search_max_terms=None, term_search_max_results=None, term_search_timeout=None),
            provider=provider,
        )
    )

    assert provider.calls == [
        (
            "Excalibur ゲーム ソフト 作品",
            3,
            15.0,
            "auto",
            term_search._build_objective("Excalibur", "Item"),
        )
    ]
    assert "Excalibur" in terms[0]["description"]


def test_enrich_passes_search_type_and_normalizes_unknown():
    provider = _FakeProvider()
    terms = _terms("Excalibur")
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms, _config(term_search_type="deep"), provider=provider
        )
    )
    assert provider.calls[0][3] == "deep"
    assert provider.calls[0][4] == term_search._build_objective("Excalibur", "Item")

    term_search._description_cache.clear()
    other = _FakeProvider()
    other_terms = _terms("Avalon")
    asyncio.run(
        term_search.enrich_terms_with_search(
            other_terms, _config(term_search_type="turbo"), provider=other
        )
    )
    assert other.calls[0][3] == "auto"


def test_enrich_uses_bare_query_without_category_hint():
    provider = _FakeProvider()
    terms = _terms("Excalibur", category="Other")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert [call[0] for call in provider.calls] == ["Excalibur"]
    assert "Excalibur" in terms[0]["description"]


def test_enrich_falls_back_to_bare_when_hinted_summary_misses_term():
    class _SplitProvider(_FakeProvider):
        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            self.calls.append((query, num_results, timeout, search_type, objective))
            if query == "Excalibur":
                return [
                    SearchResult(
                        title="Excalibur", url="u", snippet="Excalibur is the holy sword."
                    )
                ]
            return [
                SearchResult(title="festival", url="u", snippet="A page about summer festivals.")
            ]

    provider = _SplitProvider()
    terms = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert [call[0] for call in provider.calls] == [
        "Excalibur ゲーム ソフト 作品",
        "Excalibur",
    ]
    assert terms[0]["description"] == "Excalibur is the holy sword."


def test_enrich_skips_description_when_all_queries_miss_term():
    provider = _FakeProvider(
        results=[
            SearchResult(title="festival", url="u", snippet="A page about summer festivals.")
        ]
    )
    terms = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert len(provider.calls) == 2
    assert "description" not in terms[0]


def test_enrich_accepts_spaced_term_in_summary_without_fallback():
    provider = _FakeProvider(
        results=[SearchResult(title="profile", url="u", snippet="滝 善充 profile page")]
    )
    terms = _terms("滝善充")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert len(provider.calls) == 1
    assert terms[0]["description"]


def test_enrich_falls_back_when_hinted_summary_only_matches_substring():
    class _SubstringProvider(_FakeProvider):
        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            self.calls.append((query, num_results, timeout, search_type, objective))
            if query == "Baph":
                return [
                    SearchResult(
                        title="Baph", url="u", snippet="Baph is a character in the series."
                    )
                ]
            return [
                SearchResult(title="Baphomet", url="u", snippet="Baphomet is a demon.")
            ]

    provider = _SubstringProvider()
    terms = _terms("Baph", category="Person")
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert [call[0] for call in provider.calls] == [
        "Baph キャラクター 人物",
        "Baph",
    ]
    assert terms[0]["description"] == "Baph is a character in the series."


def test_query_helpers():
    assert term_search._build_query("Excalibur", "Item") == (
        "Excalibur ゲーム ソフト 作品",
        True,
    )
    assert term_search._build_query("Excalibur", "") == ("Excalibur", False)
    assert term_search._build_query("Excalibur", None) == ("Excalibur", False)
    assert "类别：Item" in term_search._build_objective("Excalibur", "Item")
    assert term_search._build_objective("Excalibur", "") == (
        "识别日本漫画/游戏中术语 'Excalibur' 的实体含义，排除同名日常词义。"
    )
    assert term_search._mentions_term("Excalibur is here", "excalibur")
    assert term_search._mentions_term("滝 善充 profile", "滝善充")
    assert term_search._mentions_term("Akita Neru profile", "Neru")
    assert term_search._mentions_term("a.k.a.s.a official", "a.k.a.s.a")
    assert not term_search._mentions_term("Baphomet is a demon", "Baph")
    assert not term_search._mentions_term("FAVORITE brand", "FAVO")
    assert not term_search._mentions_term("festival page", "Excalibur")


def test_get_search_provider_registry():
    assert isinstance(get_search_provider("exa"), exa_module.ExaSearchProvider)
    assert isinstance(get_search_provider("EXA"), exa_module.ExaSearchProvider)
    assert get_search_provider("") is None
    assert get_search_provider("unknown") is None


def test_summarize_search_results_joins_and_truncates():
    results = [
        SearchResult(title="a", url="u1", snippet="  first   snippet "),
        SearchResult(title="b", url="u2", snippet="second snippet"),
    ]
    assert summarize_search_results(results) == "first snippet / second snippet"
    long = [SearchResult(title="t", url="u", snippet="x" * 1000)]
    assert len(summarize_search_results(long, max_chars=50)) == 50


class _FakeResponse:
    def __init__(self, status_code, payload, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    def json(self):
        return self._payload


class _FakeAsyncClient:
    response = None
    last_init_kwargs = None
    last_request = None

    def __init__(self, **kwargs):
        type(self).last_init_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None):
        type(self).last_request = (url, json, headers)
        return type(self).response

    async def get(self, url, params=None, headers=None):
        type(self).last_request = (url, params, headers)
        return type(self).response


def test_exa_search_parses_results(monkeypatch):
    _FakeAsyncClient.response = _FakeResponse(
        200,
        {
            "results": [
                {
                    "title": "Excalibur",
                    "url": "https://example.com/a",
                    "text": "Excalibur is the holy sword of legend.",
                },
                {"title": "", "url": "", "text": ""},
                {"url": "https://example.com/b", "text": "Lakeside."},
            ]
        },
    )
    monkeypatch.setattr(exa_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = exa_module.ExaSearchProvider(api_key="secret", api_base="https://proxy.example/exa/")
    objective = "识别日本漫画/游戏中术语 'Excalibur'（类别：Item）的实体含义，排除同名日常词义。"
    results = asyncio.run(
        provider.search(
            "Excalibur",
            num_results=2,
            timeout=5.0,
            search_type="lite",
            objective=objective,
        )
    )

    url, payload, headers = _FakeAsyncClient.last_request
    assert url == "https://proxy.example/exa/search"
    assert payload["query"] == "Excalibur"
    assert payload["numResults"] == 2
    assert payload["type"] == "lite"
    assert payload["objective"] == objective
    assert payload["contents"]["text"]["maxCharacters"] == 800
    assert "highlights" not in payload["contents"]
    assert headers["x-api-key"] == "secret"
    assert _FakeAsyncClient.last_init_kwargs["timeout"] == 5.0
    assert _FakeAsyncClient.last_init_kwargs["trust_env"] is False
    assert [result.title for result in results] == ["Excalibur", ""]
    assert results[0].snippet == "Excalibur is the holy sword of legend."
    assert results[1].snippet == "Lakeside."


def test_exa_search_normalizes_invalid_search_type(monkeypatch):
    _FakeAsyncClient.response = _FakeResponse(
        200,
        {"results": [{"title": "t", "url": "u", "text": "fallback"}]},
    )
    monkeypatch.setattr(exa_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = exa_module.ExaSearchProvider(api_key="secret")
    results = asyncio.run(provider.search("q", search_type="turbo"))

    _, payload, _ = _FakeAsyncClient.last_request
    assert payload["type"] == "auto"
    assert "objective" not in payload
    assert results[0].snippet == "fallback"


def test_exa_search_reports_exception_type_when_message_empty(monkeypatch):
    class _FailingAsyncClient(_FakeAsyncClient):
        async def post(self, url, json=None, headers=None):
            raise exa_module.httpx.ConnectTimeout("")

    monkeypatch.setattr(exa_module.httpx, "AsyncClient", _FailingAsyncClient)

    provider = exa_module.ExaSearchProvider(api_key="secret")
    with pytest.raises(SearchProviderError) as excinfo:
        asyncio.run(provider.search("q"))

    assert "ConnectTimeout" in str(excinfo.value)


def test_exa_search_raises_on_http_error(monkeypatch):
    _FakeAsyncClient.response = _FakeResponse(401, {"error": "unauthorized"})
    monkeypatch.setattr(exa_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = exa_module.ExaSearchProvider(api_key="secret")
    with pytest.raises(SearchProviderError):
        asyncio.run(provider.search("q"))


def test_exa_search_requires_api_key(monkeypatch):
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    provider = exa_module.ExaSearchProvider()
    assert not provider.is_configured()
    with pytest.raises(SearchProviderError):
        asyncio.run(provider.search("q"))


def test_merge_glossary_persists_description(tmp_path):
    prompt_path = tmp_path / "prompt.yaml.json"
    prompt_path.write_text(
        json.dumps({"system_prompt": "x", "glossary": {"Item": []}}, ensure_ascii=False),
        encoding="utf-8",
    )

    merged = merge_glossary_to_file(
        str(prompt_path),
        [
            {
                "original": "Excalibur",
                "category": "Item",
                "description": "The holy sword of legend.",
                "description_source": "search",
                "aliases": [
                    {"original": "Excalibur", "translations": [{"text": "圣剑"}]},
                ],
            }
        ],
    )

    assert merged
    data = json.loads(prompt_path.read_text(encoding="utf-8"))
    entry = data["glossary"]["Item"][0]
    assert entry["description"] == "The holy sword of legend."


def test_exa_env_key_helpers():
    assert env_management._split_env_key("EXA_API_KEY") == ("", "EXA", "API_KEY")
    assert env_management._split_env_key("EXA_API_BASE") == ("", "EXA", "API_BASE")
    assert env_management._detect_test_target("EXA_API_KEY", "openai_hq") == "exa"
    assert env_management._test_target_status_identity("exa") == ("search", "exa")
    assert env_management._get_api_address_example("exa") == "https://api.exa.ai"


def test_exa_env_input_placeholders():
    view = SimpleNamespace(
        _t=lambda key: {
            "placeholder_paste_key": "paste key",
            "placeholder_paste_token": "paste token",
            "placeholder_exa_api_base": "leave empty uses https://api.exa.ai",
        }.get(key, "")
    )

    assert "https://api.exa.ai" in env_management.get_env_default_placeholder(
        view, "EXA_API_BASE"
    )
    assert env_management.get_env_default_placeholder(view, "EXA_API_KEY") == "paste key"


def test_term_search_i18n_keys_exist_in_all_locales():
    for locale in LOCALES:
        catalog = json.loads((LOCALE_DIR / f"{locale}.json").read_text(encoding="utf-8"))
        missing = TERM_SEARCH_I18N_KEYS - catalog.keys()
        assert not missing, f"{locale} missing: {sorted(missing)}"
        for key in TERM_SEARCH_I18N_KEYS:
            assert str(catalog[key]).strip(), f"{locale}:{key} is empty"


def test_settings_layout_exposes_term_search_keys():
    layout = json.loads(
        (
            _bootstrap.ROOT
            / "desktop_qt_ui"
            / "ui"
            / "main_page"
            / "settings_tab_layout.json"
        ).read_text(encoding="utf-8")
    )
    translation_tab = next(tab for tab in layout["tabs"] if tab["id"] == "tab_custom_2")
    items = translation_tab["items"]
    assert "translator.term_search_provider" in items
    assert "translator.term_search_type" in items
    assert "translator.term_search_max_terms" in items
    assert "translator.term_search_max_results" in items
    assert "translator.term_search_timeout" in items
    terms_divider = {"kind": "divider", "title": "Terms"}
    assert terms_divider in items
    expected_tail = [
        terms_divider,
        "translator.extract_glossary",
        "translator.term_search_enabled",
        "translator.term_search_provider",
        "translator.term_search_type",
        "translator.term_search_max_terms",
        "translator.term_search_max_results",
        "translator.term_search_timeout",
    ]
    assert items[-len(expected_tail):] == expected_tail


def test_clean_search_snippet_strips_markdown_table_and_noise():
    from manga_translator.search import clean_search_snippet

    raw = (
        "## Overview ![thumb](https://example.com/img.png) "
        "| Name | Role |\n| --- | --- |\n"
        "[Excalibur](https://example.com/wiki/Excalibur) is King Arthur's legendary sword. "
        "Copyright © 2026 Example Inc. All rights reserved."
    )
    cleaned = clean_search_snippet(raw)
    assert "![" not in cleaned
    assert "https://" not in cleaned
    assert "##" not in cleaned
    assert "| --- |" not in cleaned
    assert "All rights reserved" not in cleaned
    assert "Excalibur is King Arthur's legendary sword." in cleaned


def test_summarize_term_search_results_prefers_anchored_authority_and_truncates_cleanly():
    from manga_translator.search import summarize_term_search_results

    results = [
        SearchResult(
            title="Saber Live Tour",
            url="https://example.com/events",
            snippet=(
                "Saber 2026/05/01 2026/05/03 2026/05/10 チケット ライブ グッズ "
                "official concert schedule and venue details."
            ),
        ),
        SearchResult(
            title="Saber (Fate)",
            url="https://typemoon.fandom.com/wiki/Saber",
            snippet=(
                "Saber is Artoria Pendragon in Fate/stay night. "
                "She fights alongside her Master in the Fifth Holy Grail War."
            ),
        ),
    ]
    summary = summarize_term_search_results(
        results,
        term="Saber",
        category="Person",
        context_terms=["Fate"],
        max_chars=70,
    )
    assert "Artoria Pendragon" in summary
    assert "チケット" not in summary
    assert len(summary) <= 70
    assert summary.endswith(".")

    title_prefixed = summarize_term_search_results(
        [
            SearchResult(
                title="Excalibur",
                url="https://typemoon.fandom.com/wiki/Excalibur",
                snippet="A legendary holy sword forged as the pinnacle of all holy swords.",
            )
        ],
        term="Excalibur",
        category="Item",
    )
    assert title_prefixed.startswith("Excalibur：")


def test_enrich_skips_known_glossary_and_dedups_batch():
    provider = _FakeProvider(
        results=[
            SearchResult(
                title="Excalibur",
                url="https://typemoon.fandom.com/wiki/Excalibur",
                snippet="Excalibur is the sacred sword of Fate/stay night.",
            )
        ]
    )
    custom_prompt = {
        "glossary": {
            "Person": [
                {
                    "original": "Artoria",
                    "aliases": [{"original": "Artoria", "translations": [{"text": "阿尔托莉雅"}]}],
                }
            ]
        }
    }
    terms = [
        {"original": "Artoria", "category": "Person", "translation": "阿尔托莉雅"},
        {"original": "Excalibur", "category": "Item", "translation": "誓约胜利之剑"},
        {"original": "Excalibur", "category": "Item", "translation": "石中剑"},
    ]
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(),
            provider=provider,
            custom_prompt_json=custom_prompt,
        )
    )

    assert len(provider.calls) == 1
    assert "description" not in terms[0]
    assert "Excalibur" in terms[1]["description"]
    assert terms[1]["description_source"] == "search"
    assert terms[2]["description"] == terms[1]["description"]
    assert terms[2]["description_source"] == "search"


def test_enrich_runs_concurrently_and_uses_negative_cache():
    class _ConcurrentProvider(_FakeProvider):
        def __init__(self):
            super().__init__()
            self.in_flight = 0
            self.max_in_flight = 0

        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            self.calls.append((query, num_results, timeout, search_type, objective))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                await asyncio.sleep(0.04)
            finally:
                self.in_flight -= 1
            if "Excalibur" in query:
                return [
                    SearchResult(title="Excalibur", url="u", snippet="Excalibur is a holy sword.")
                ]
            if "Avalon" in query:
                return [SearchResult(title="Avalon", url="u", snippet="Avalon is a sacred scabbard.")]
            return [SearchResult(title="Unrelated", url="u", snippet="Weather forecast today.")]

    provider = _ConcurrentProvider()
    terms = [
        {"original": "Excalibur", "category": "Item", "translation": "誓约胜利之剑"},
        {"original": "Avalon", "category": "Item", "translation": "阿瓦隆"},
        {"original": "NoMatchTerm", "category": "Item", "translation": "未知词"},
    ]
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert provider.max_in_flight >= 2
    assert "description" in terms[0]
    assert "description" in terms[1]
    assert "description" not in terms[2]

    calls_after_first = len(provider.calls)
    retry_terms = [{"original": "NoMatchTerm", "category": "Item", "translation": "未知词"}]
    asyncio.run(term_search.enrich_terms_with_search(retry_terms, _config(), provider=provider))
    assert len(provider.calls) == calls_after_first
    assert "description" not in retry_terms[0]


def test_enrich_phase1_entity_anchors_ambiguous_phase2_term():
    class _PhaseProvider(_FakeProvider):
        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            self.calls.append((query, num_results, timeout, search_type, objective))
            if "魔法使いの夜" in query and not query.startswith("青"):
                return [
                    SearchResult(
                        title="魔法使いの夜",
                        url="https://typemoon.fandom.com/wiki/Mahoutsukai",
                        snippet="魔法使いの夜 は TYPE-MOON の作品で、主要人物 青（蒼崎青子） が登場する。",
                    )
                ]
            if "青" in query and "魔法使いの夜" in query:
                return [
                    SearchResult(
                        title="蒼崎青子",
                        url="https://typemoon.fandom.com/wiki/Aoko",
                        snippet="青 は 魔法使いの夜 のヒロイン蒼崎青子の略称として用いられる。",
                    )
                ]
            return []

    provider = _PhaseProvider()
    terms = [
        {"original": "青", "category": "Person", "translation": "青子"},
        {"original": "魔法使いの夜", "category": "Org", "translation": "魔法使之夜"},
    ]
    asyncio.run(term_search.enrich_terms_with_search(terms, _config(), provider=provider))

    assert any(call[0].startswith("魔法使いの夜") for call in provider.calls)
    phase2_queries = [call[0] for call in provider.calls if call[0].startswith("青")]
    assert phase2_queries and "魔法使いの夜" in phase2_queries[0]
    assert "魔法使いの夜" in terms[0]["description"]
    assert "TYPE-MOON" in terms[1]["description"]


def test_enrich_persistent_cache_isolated_to_custom_path(tmp_path, monkeypatch):
    cache_path = tmp_path / "term_search_cache.json"
    provider = _FakeProvider(
        results=[
            SearchResult(
                title="Excalibur",
                url="https://typemoon.fandom.com/wiki/Excalibur",
                snippet="Excalibur is the legendary holy sword.",
            )
        ]
    )
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(cache_path))
    monkeypatch.setattr(term_search, "get_search_provider", lambda _name: provider)
    term_search._persistent_entries.clear()
    term_search._persistent_loaded = False
    try:
        first = _terms("Excalibur")
        asyncio.run(term_search.enrich_terms_with_search(first, _config()))
        assert len(provider.calls) == 1
        assert cache_path.exists()

        term_search._description_cache.clear()
        term_search._persistent_entries.clear()
        term_search._persistent_loaded = False

        second = _terms("Excalibur")
        asyncio.run(term_search.enrich_terms_with_search(second, _config()))
        assert len(provider.calls) == 1
        assert second[0]["description"] == first[0]["description"]
    finally:
        term_search._persistent_entries.clear()
        term_search._persistent_loaded = False


def test_merge_glossary_to_file_strips_search_hint_and_is_thread_safe(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    prompt_path = tmp_path / "glossary.json"
    prompt_path.write_text(json.dumps({"glossary": {}}), encoding="utf-8")

    def _merge_one(idx: int):
        term_name = f"Relic{idx}"
        return merge_glossary_to_file(
            str(prompt_path),
            [
                {
                    "original": term_name,
                    "category": "Item",
                    "search_hint": "Fate fantasy",
                    "description": f"Artifact #{idx}.",
                    "description_source": "search",
                    "aliases": [{"original": term_name, "translations": [{"text": f"圣遗物{idx}"}]}],
                }
            ],
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_merge_one, range(12)))

    assert all(results)
    data = json.loads(prompt_path.read_text(encoding="utf-8"))
    items = data["glossary"]["Item"]
    assert len(items) == 12
    assert all("search_hint" not in entry for entry in items)
    assert {entry["original"] for entry in items} == {f"Relic{i}" for i in range(12)}


def test_filter_custom_prompt_for_texts_keeps_page_matches_and_trims_long_descriptions():
    from manga_translator.translators.common import _filter_custom_prompt_for_texts

    persons = [
        {"original": "", "translation": ""},
        {
            "original": "Artoria",
            "translation": "阿尔托莉雅",
            "description": "Knight king. " + ("desc " * 60),
        },
        {
            "original": "Emiya",
            "translation": "卫宫",
            "description": "Protagonist from previous page.",
        },
        {
            "original": "Sakura",
            "translation": "樱",
            "description": "Allow new aliases.",
            "overwrite": True,
        },
    ]
    for i in range(16):
        persons.append(
            {
                "original": f"UnusedNpc{i}",
                "translation": f"路人{i}",
                "description": f"Unused description {i}",
            }
        )

    custom_prompt = {"project_data": {"title": "Fate"}, "glossary": {"Person": persons}}

    filtered_only = _filter_custom_prompt_for_texts(
        custom_prompt,
        ["Artoria raised her sword"],
        prev_context="Earlier Emiya spoke",
        extract_glossary=False,
    )
    assert filtered_only["project_data"] == {"title": "Fate"}
    kept_names = [item["original"] for item in filtered_only["glossary"]["Person"]]
    assert kept_names == ["Artoria", "Emiya"]
    assert len(filtered_only["glossary"]["Person"][0]["description"]) <= 205
    assert filtered_only["glossary"]["Person"][0]["description"].endswith("...")

    filtered_extract = _filter_custom_prompt_for_texts(
        custom_prompt,
        ["Artoria raised her sword"],
        prev_context="",
        extract_glossary=True,
    )
    kept_extract = {item["original"]: item for item in filtered_extract["glossary"]["Person"]}
    assert "Artoria" in kept_extract
    assert "Sakura" in kept_extract
    assert "description" not in kept_extract["Sakura"]
    assert "UnusedNpc0" not in kept_extract


def test_openai_translator_runs_term_search_only_after_validation_passes(tmp_path, monkeypatch):
    from manga_translator.translators import openai as openai_module

    prompt_path = tmp_path / "glossary.json"
    prompt_path.write_text(json.dumps({"glossary": {}}), encoding="utf-8")
    provider = _FakeProvider(
        results=[
            SearchResult(
                title="Excalibur",
                url="https://typemoon.fandom.com/wiki/Excalibur",
                snippet="Excalibur is the legendary holy sword.",
            )
        ]
    )
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(tmp_path / "search_cache.json"))
    monkeypatch.setattr(term_search, "get_search_provider", lambda _name: provider)
    monkeypatch.setattr(openai_module, "validate_openai_response", lambda *_a, **_kw: True)
    term_search._persistent_entries.clear()
    term_search._persistent_loaded = False

    translator = openai_module.OpenAITranslator()
    translator._setup_client = lambda *a, **kw: None
    translator._is_streaming_enabled = lambda _ctx=None: False
    translator._resolve_translator_custom_api_params = lambda _model=None: {}
    translator._resolve_max_total_attempts = lambda: 3
    translator._increment_global_attempt = lambda: True

    async def _direct_rotation(fn, *_a, **_kw):
        return await fn()

    async def _no_sleep(*_a, **_kw):
        return None

    translator._run_with_api_rotation = _direct_rotation
    translator._sleep_with_cancel_polling = _no_sleep
    translator._validate_translation_quality = lambda *_a, **_kw: (True, "")
    translator._validate_br_markers = lambda *_a, **_kw: True

    payloads = [
        json.dumps(
            {
                "translations": ["只有一条"],
                "new_terms": [
                    {
                        "original": "Excalibur",
                        "category": "Item",
                        "aliases": [{"original": "Excalibur", "translations": [{"text": "誓约胜利之剑"}]}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "translations": ["勇者", "誓约胜利之剑"],
                "new_terms": [
                    {
                        "original": "Excalibur",
                        "category": "Item",
                        "aliases": [{"original": "Excalibur", "translations": [{"text": "誓约胜利之剑"}]}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
    ]
    call_idx = {"count": 0}

    class _FakeCompletions:
        async def create(self, **_kwargs):
            idx = call_idx["count"]
            if idx >= len(payloads):
                raise AssertionError("Unexpected extra LLM attempt")
            call_idx["count"] += 1
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=payloads[idx]),
                        finish_reason="stop",
                    )
                ]
            )

    translator.client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

    cfg = SimpleNamespace(
        translator=_config(
            extract_glossary=True,
            high_quality_prompt_path=str(prompt_path),
            attempts=2,
        )
    )
    ctx = SimpleNamespace(
        config=cfg,
        custom_prompt_json={"glossary": {}},
        line_break_prompt_json=None,
    )
    try:
        out = asyncio.run(
            translator._translate_batch(
                ["Hero", "Excalibur"],
                "English",
                "Chinese",
                custom_prompt_json={"glossary": {}},
                ctx=ctx,
            )
        )
        assert call_idx["count"] == 2
        assert out == ["勇者", "誓约胜利之剑"]
        assert len(provider.calls) == 1
        saved = json.loads(prompt_path.read_text(encoding="utf-8"))
        assert saved["glossary"]["Item"][0]["original"] == "Excalibur"
        assert "Excalibur" in saved["glossary"]["Item"][0]["description"]
    finally:
        term_search._persistent_entries.clear()
        term_search._persistent_loaded = False


def test_translation_service_loads_yaml_high_quality_prompt(tmp_path, monkeypatch):
    import logging
    import services.translation_service as ts_module
    from manga_translator.config import Translator, TranslatorConfig

    yaml_path = tmp_path / "glossary.yaml"
    yaml_path.write_text(
        "glossary:\n  Item:\n    - original: Excalibur\n      translation: 誓约胜利之剑\n",
        encoding="utf-8",
    )

    service = ts_module.TranslationService.__new__(ts_module.TranslationService)
    service.logger = logging.getLogger("test_translation_service_yaml")
    service.current_translator_enum = Translator.openai_hq
    service.config_service = SimpleNamespace(
        root_dir=str(tmp_path),
        get_config=lambda: SimpleNamespace(
            cli=SimpleNamespace(use_gpu=False),
            translator=TranslatorConfig(
                translator=Translator.openai_hq,
                target_lang="CHS",
                high_quality_prompt_path=str(yaml_path),
            ),
        ),
    )
    service._resolve_target_lang = lambda target_lang, translator_cfg: target_lang or translator_cfg.target_lang
    service._prepare_translator_params = lambda translator, cfg: None
    service._check_and_prepare_api_keys = lambda _translator, _cfg: True
    service._build_translation_args = lambda translator_cfg, **kwargs: SimpleNamespace(**kwargs)

    captured = {}

    async def _fake_dispatch(_chain, texts, *, args=None, **_kwargs):
        captured["texts"] = list(texts)
        captured["custom_prompt_json"] = args.custom_prompt_json
        return ["誓约胜利之剑" for _ in texts]

    monkeypatch.setattr(ts_module, "dispatch_translator", _fake_dispatch)

    results = asyncio.run(
        service.translate_text_batch(
            ["Excalibur"],
            translator=Translator.openai_hq,
            target_lang="CHS",
        )
    )
    assert len(results) == 1
    assert results[0] is not None and results[0].translated_text == "誓约胜利之剑"
    assert captured["custom_prompt_json"]["glossary"]["Item"][0]["original"] == "Excalibur"


def test_multi_search_provider_registry_and_custom_registration():
    from manga_translator.search import (
        CompositeSearchProvider,
        SearchProviderSpec,
        get_search_provider_spec,
        list_search_provider_specs,
        list_search_providers,
        register_search_provider,
    )
    from manga_translator.search import serper as serper_module
    from manga_translator.search import tavily as tavily_module
    from manga_translator.search import wikipedia as wiki_module

    providers = list_search_providers()
    assert providers[:6] == [
        "hybrid_parallel",
        "hybrid_cascade",
        "wikipedia",
        "exa",
        "tavily",
        "serper",
    ]
    assert isinstance(get_search_provider("tavily"), tavily_module.TavilySearchProvider)
    assert isinstance(get_search_provider("serper"), serper_module.SerperSearchProvider)
    assert isinstance(get_search_provider("wikipedia"), wiki_module.WikipediaSearchProvider)
    assert isinstance(get_search_provider("exa,wikipedia"), CompositeSearchProvider)
    assert get_search_provider("hybrid_cascade").name == "hybrid_cascade"
    assert get_search_provider("hybrid_parallel").name == "hybrid_parallel"

    wiki_spec = get_search_provider_spec("wikipedia")
    assert wiki_spec is not None and wiki_spec.requires_api_key is False
    assert any(spec.name == "tavily" for spec in list_search_provider_specs())

    class _CustomProvider:
        name = "custom_mock"

        def __init__(self, api_key=None, api_base=None):
            self.api_key = api_key
            self.api_base = api_base

        def is_configured(self):
            return True

        async def search(self, query, **_kwargs):
            return [SearchResult(title=query, url="https://custom.local", snippet=query)]

    try:
        register_search_provider(
            SearchProviderSpec(
                name="custom_mock",
                display_name="Custom Mock",
                requires_api_key=False,
                factory=lambda **kw: _CustomProvider(**kw),
            )
        )
        custom = get_search_provider("custom_mock", api_key="k", api_base="https://b")
        assert isinstance(custom, _CustomProvider)
        assert custom.api_key == "k"
    finally:
        from manga_translator import search as search_pkg

        search_pkg._PROVIDER_REGISTRY.pop("custom_mock", None)


def test_tavily_search_parses_results_and_maps_depth(monkeypatch):
    from manga_translator.search import tavily as tavily_module

    _FakeAsyncClient.response = _FakeResponse(
        200,
        {
            "results": [
                {
                    "title": "Excalibur - Type-Moon Wiki",
                    "url": "https://typemoon.fandom.com/wiki/Excalibur",
                    "content": "Excalibur is the divine sword wielded by Saber.",
                }
            ]
        },
    )
    monkeypatch.setattr(tavily_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = tavily_module.TavilySearchProvider(
        api_key="tv-key",
        api_base="https://proxy.example/tavily/",
    )
    results = asyncio.run(
        provider.search("Excalibur", num_results=4, timeout=6.0, search_type="deep")
    )

    url, payload, headers = _FakeAsyncClient.last_request
    assert url == "https://proxy.example/tavily/search"
    assert payload["query"] == "Excalibur"
    assert payload["max_results"] == 4
    assert payload["search_depth"] == "advanced"
    assert payload["api_key"] == "tv-key"
    assert headers["authorization"] == "Bearer tv-key"
    assert results == [
        SearchResult(
            title="Excalibur - Type-Moon Wiki",
            url="https://typemoon.fandom.com/wiki/Excalibur",
            snippet="Excalibur is the divine sword wielded by Saber.",
        )
    ]

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    unconfigured = tavily_module.TavilySearchProvider(api_key="")
    assert not unconfigured.is_configured()
    with pytest.raises(SearchProviderError, match="TAVILY_API_KEY"):
        asyncio.run(unconfigured.search("Excalibur"))


def test_serper_search_parses_knowledge_graph_and_organic(monkeypatch):
    from manga_translator.search import serper as serper_module

    _FakeAsyncClient.response = _FakeResponse(
        200,
        {
            "knowledgeGraph": {
                "title": "シャフト",
                "type": "アニメ制作会社",
                "description": "日本のアニメーション制作会社。代表作に魔法少女まどか☆マギカなど。",
                "website": "https://www.shaft-web.co.jp/",
            },
            "organic": [
                {
                    "title": "シャフト (アニメ制作会社) - Wikipedia",
                    "link": "https://ja.wikipedia.org/wiki/SHAFT",
                    "snippet": "株式会社シャフトは日本のアニメ制作会社。",
                },
                {
                    "title": "Extra Item",
                    "link": "https://example.com/extra",
                    "snippet": "Should be capped by num_results=2",
                },
            ],
        },
    )
    monkeypatch.setattr(serper_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = serper_module.SerperSearchProvider(api_key="sp-key")
    results = asyncio.run(provider.search("シャフト アニメ制作会社", num_results=2))

    url, payload, headers = _FakeAsyncClient.last_request
    assert url == "https://google.serper.dev/search"
    assert payload["q"] == "シャフト アニメ制作会社"
    assert payload["gl"] == "jp"
    assert payload["hl"] == "ja"
    assert headers["x-api-key"] == "sp-key"
    assert len(results) == 2
    assert "アニメ制作会社" in results[0].snippet
    assert results[1].title == "シャフト (アニメ制作会社) - Wikipedia"


def test_wikipedia_search_is_keyless_and_parses_mediawiki_extracts(monkeypatch):
    from manga_translator.search import wikipedia as wiki_module

    _FakeAsyncClient.response = _FakeResponse(
        200,
        {
            "query": {
                "pages": [
                    {
                        "index": 2,
                        "title": "スピノイド関連",
                        "fullurl": "https://ja.wikipedia.org/wiki/b",
                        "extract": "補足記事。",
                    },
                    {
                        "index": 1,
                        "title": "カゲロウプロジェクト",
                        "fullurl": "https://ja.wikipedia.org/wiki/Kagerou",
                        "extract": "じん（自然の敵P）によるメディアミックス作品。",
                    },
                ]
            }
        },
    )
    monkeypatch.setattr(wiki_module.httpx, "AsyncClient", _FakeAsyncClient)

    provider = wiki_module.WikipediaSearchProvider()
    assert provider.is_configured() is True
    results = asyncio.run(provider.search("カゲロウプロジェクト", num_results=2))

    url, params, headers = _FakeAsyncClient.last_request
    assert url == "https://ja.wikipedia.org/w/api.php"
    assert params["generator"] == "search"
    assert params["gsrsearch"] == "カゲロウプロジェクト"
    assert "User-Agent" in headers
    assert results[0].title == "カゲロウプロジェクト"
    assert "メディアミックス" in results[0].snippet


def test_composite_search_provider_falls_back_on_failure_or_empty():
    from manga_translator.search import CompositeSearchProvider

    class _FailingProvider(_FakeProvider):
        async def search(self, *_a, **_kw):
            raise SearchProviderError("rate limited")

    fallback = _FakeProvider(
        results=[
            SearchResult(
                title="Excalibur",
                url="https://ja.wikipedia.org/wiki/Excalibur",
                snippet="Excalibur is the legendary holy sword.",
            )
        ]
    )
    composite = CompositeSearchProvider([_FailingProvider(), fallback])
    assert composite.is_configured() is True
    results = asyncio.run(composite.search("Excalibur"))
    assert len(results) == 1
    assert len(fallback.calls) == 1


def test_env_management_and_dynamic_settings_support_all_search_providers():
    from ui.main_page import dynamic_settings

    assert env_management._split_env_key("TAVILY_API_KEY") == ("", "TAVILY", "API_KEY")
    assert env_management._split_env_key("SERPER_API_BASE") == ("", "SERPER", "API_BASE")
    assert env_management._detect_test_target("TAVILY_API_KEY", "openai_hq") == "tavily"
    assert env_management._detect_test_target("SERPER_API_KEY", "openai_hq") == "serper"
    assert env_management._test_target_status_identity("tavily") == ("search", "tavily")
    assert env_management._test_target_status_identity("serper") == ("search", "serper")
    assert env_management._test_target_status_identity("wikipedia") == ("search", "wikipedia")
    assert env_management._get_api_address_example("tavily") == "https://api.tavily.com"
    assert env_management._get_api_address_example("serper") == "https://google.serper.dev"

    def _cfg_with_search(provider_val: str):
        return SimpleNamespace(
            translator=SimpleNamespace(translator="openai_hq", term_search_provider=provider_val),
            ocr=SimpleNamespace(ocr="48px", secondary_ocr="mocr", use_hybrid_ocr=False),
            colorizer=SimpleNamespace(colorizer="none"),
            render=SimpleNamespace(renderer="default"),
        )

    assert dynamic_settings._selected_api_group_keys(_cfg_with_search("tavily"))["search"] == ["search_tavily"]
    assert dynamic_settings._selected_api_group_keys(_cfg_with_search("serper"))["search"] == ["search_serper"]
    assert dynamic_settings._selected_api_group_keys(_cfg_with_search("wikipedia"))["search"] == []
    assert dynamic_settings._selected_api_group_keys(_cfg_with_search("exa,tavily"))["search"] == [
        "search_exa",
        "search_tavily",
    ]


def test_eval_dataset_v2_and_scoring_penalizes_wrong_entities_and_noise(tmp_path):
    import sys

    test_dir = str(_bootstrap.ROOT / "test")
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)
    import eval_term_search
    from term_search_scoring import score_description, summarize_eval_metrics

    dataset = json.loads(
        (_bootstrap.ROOT / "test" / "data" / "term_search_dataset.json").read_text(encoding="utf-8")
    )
    terms = dataset["terms"]
    categories = {term["category"] for term in terms}
    assert {"Person", "Location", "Org", "Item", "Skill", "Creature"} <= categories
    buckets = {term["bucket"] for term in terms}
    assert {"specific_entity", "ambiguous_disambiguation", "location_and_skill", "negative_control"} <= buckets
    ids = [term["id"] for term in terms]
    assert len(ids) == len(set(ids))

    by_orig = {term["original"]: term for term in terms}

    # 1. 跨作品串台（《葬送的芙莉莲》艾森误当作 spinoid 的 アイゼン）绝不能进 high
    wrong_aizen = score_description(
        "アイゼン",
        ["艾森"],
        "Person",
        "アイゼン - CHARACTER｜アニメ『葬送のフリーレン』公式サイト。魔王を倒した勇者パーティーのドワーフ戦士。",
        term_spec=by_orig["アイゼン"],
    )
    assert wrong_aizen["verdict"] == "wrong_entity"
    assert wrong_aizen["tier"] != "high"

    # 2. 正确作品上下文命中的 アイゼン 应获得高分 accurate
    right_aizen = score_description(
        "アイゼン",
        ["艾森"],
        "Person",
        "アイゼンは1stPLACEの映像音楽プロジェクト『spinoid』（原作：しづ）に登場し、少女マツリと出会う人物。",
        term_spec=by_orig["アイゼン"],
    )
    assert right_aizen["verdict"] == "accurate"
    assert right_aizen["tier"] == "high"

    # 3. 巡演日程表噪声与未清洗 Markdown 应被扣分拦截
    sched_9mm = score_description(
        "9mm Parabellum Bullet",
        ["9mm Parabellum Bullet"],
        "Org",
        "9mm Parabellum Bullet official site 2026/12/5 山形 セッション 2027/3/5 LIQUIDROOM チケット発売",
        term_spec=by_orig["9mm Parabellum Bullet"],
    )
    assert sched_9mm["tier"] != "high"
    assert "schedule_noise" in sched_9mm["penalties"]

    # 4. 负控制空结果应标为 clean_reject，统计指标精准汇总
    neg = score_description(
        "zxxk_nonexistent_term_99",
        [],
        "Item",
        "",
        term_spec=by_orig["zxxk_nonexistent_term_99"],
    )
    assert neg["verdict"] == "clean_reject"

    summary = summarize_eval_metrics(
        [
            {"original": "アイゼン", "category": "Person", "bucket": "ambiguous_disambiguation", "status": "enriched", "duration_s": 1.2, "score": right_aizen},
            {"original": "zxxk_nonexistent_term_99", "category": "Item", "bucket": "negative_control", "expected_behavior": "skip_or_low", "status": "no_result", "duration_s": 0.5, "score": neg},
        ]
    )
    assert summary["disambiguation_accuracy"] == 1.0
    assert summary["negative_control_pass_rate"] == 1.0
    assert summary["wrong_in_high"] == 0

    # 5. 验证 eval_term_search._rescore 可离线重写评分报告
    sample_report = tmp_path / "sample_eval.json"
    sample_report.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "original": "アイゼン",
                        "category": "Person",
                        "translations": ["艾森"],
                        "description": "『葬送のフリーレン』の戦士アイゼン。",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert eval_term_search._rescore(sample_report) == 0
    scored_path = tmp_path / "sample_eval_scored.json"
    assert scored_path.exists()
    scored = json.loads(scored_path.read_text(encoding="utf-8"))
    assert scored["scoring_version"] == 2
    assert scored["records"][0]["score"]["verdict"] == "wrong_entity"


def test_fuse_and_rank_search_results_dedups_urls_and_boosts_consensus():
    from manga_translator.search import fuse_and_rank_search_results

    # 同一权威百科页面被不同引擎以略微不同的 URL 返回（http/www/utm 参数）
    fused = fuse_and_rank_search_results(
        [
            (
                "wikipedia",
                [
                    SearchResult(
                        title="シャフト (アニメ制作会社)",
                        url="https://ja.wikipedia.org/wiki/SHAFT?utm_source=wiki",
                        snippet="シャフトは日本のアニメーション制作会社。",
                    )
                ],
            ),
            (
                "serper",
                [
                    SearchResult(
                        title="シャフト (アニメ制作会社) - Wikipedia",
                        url="http://www.ja.wikipedia.org/wiki/SHAFT/",
                        snippet="株式会社シャフトは『魔法少女まどか☆マギカ』『物語シリーズ』で知られるアニメ制作会社。",
                    ),
                    SearchResult(
                        title="株式会社シャフト（パズル）",
                        url="https://example.com/puzzle",
                        snippet="彩り工房シャフトはオリジナルジグソーパズル制作会社です。",
                    ),
                ],
            ),
        ],
        term="シャフト",
        category="Org",
        context_terms=["魔法少女まどか☆マギカ"],
    )
    assert len(fused) == 2
    assert "魔法少女まどか☆マギカ" in fused[0][2]
    assert "彩り工房" not in fused[0][2]

    # 当某单源精准命中作品锚点时，多源同时返回的高热跨作品错题不得靠多源共识反超
    disambig_fused = fuse_and_rank_search_results(
        [
            (
                "exa",
                [
                    SearchResult(
                        title="アイゼン｜アニメ『葬送のフリーレン』公式サイト",
                        url="https://frieren-anime.jp/character/eisen",
                        snippet="アイゼンは勇者パーティーのドワーフ戦士。フリーレンと旅をするキャラクター。",
                    )
                ],
            ),
            (
                "tavily",
                [
                    SearchResult(
                        title="アイゼン｜アニメ『葬送のフリーレン』公式サイト",
                        url="https://frieren-anime.jp/character/eisen?ref=tavily",
                        snippet="アイゼンは勇者パーティーのドワーフ戦士。フリーレンと旅をするキャラクター。",
                    )
                ],
            ),
            (
                "serper",
                [
                    SearchResult(
                        title="#スピノイド #アイゼン #マツリ - YouTube",
                        url="https://www.youtube.com/watch?v=spinoid123",
                        snippet="spinoid 本編に登場するアイゼンとマツリの紹介映像。",
                    )
                ],
            ),
        ],
        term="アイゼン",
        category="Person",
        context_terms=["spinoid", "1stPLACE", "マツリ"],
    )
    assert "spinoid" in disambig_fused[0][2]
    assert "フリーレン" not in disambig_fused[0][2]


def test_adapt_query_for_provider_tailors_wikipedia_and_lexical_queries():
    from manga_translator.search import adapt_query_for_provider

    # Wikipedia 剔除泛分类词噪声，并只保留最多 1 个锚点
    assert (
        adapt_query_for_provider(
            "wikipedia",
            original="Excalibur",
            category="Item",
            base_query="Excalibur ゲーム ソフト 作品",
        )
        == "Excalibur"
    )
    assert (
        adapt_query_for_provider(
            "wikipedia",
            original="アイゼン",
            category="Person",
            base_query="アイゼン spinoid キャラクター 人物",
            context_anchors=["spinoid", "1stPLACE"],
        )
        == "アイゼン spinoid"
    )
    assert (
        adapt_query_for_provider(
            "serper",
            original="シャフト",
            category="Org",
            base_query="シャフト 会社 ブランド バンド",
        )
        == "シャフト 会社 ブランド"
    )


def test_hybrid_cascade_skips_paid_on_confident_hit_and_upgrades_on_noise():
    from manga_translator.search import HybridCascadeSearchProvider

    wiki_calls = []
    serper_calls = []

    class _WikiMock:
        name = "wikipedia"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            wiki_calls.append(query)
            if "冬木市" in query:
                return [
                    SearchResult(
                        title="冬木市",
                        url="https://ja.wikipedia.org/wiki/Fuyuki",
                        snippet="冬木市（ふゆきし）は、TYPE-MOONのゲーム作品『Fate/stay night』の舞台となる架空の地方都市。",
                    )
                ]
            if "9mm" in query:
                # 非空但全是无定义巡演日期噪声 -> 分数不足门控阈值，应继续级联下一跳
                return [
                    SearchResult(
                        title="9mm Live",
                        url="https://example.com/dates",
                        snippet="9mm Parabellum Bullet 2026/12/05 2026/12/12 2027/01/15 schedule",
                    )
                ]
            return []

    class _SerperMock:
        name = "serper"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            serper_calls.append(query)
            if "9mm" in query:
                return [
                    SearchResult(
                        title="9mm Parabellum Bullet - Wikipedia",
                        url="https://ja.wikipedia.org/wiki/9mm_Parabellum_Bullet",
                        snippet="9mm Parabellum Bulletは、滝善充らが参加する日本のロックバンド。",
                    )
                ]
            return []

    hybrid = HybridCascadeSearchProvider([("wikipedia", _WikiMock()), ("serper", _SerperMock())])

    # 1) Wiki 直接高分命中带上下文作品，早停跳过 Serper
    res_fuyuki = asyncio.run(
        hybrid.search_hybrid(
            "冬木市 地名 舞台 場所",
            original="冬木市",
            category="Location",
            context_terms=["Fate/stay night"],
        )
    )
    assert len(wiki_calls) == 1
    assert wiki_calls[0] == "冬木市 Fate/stay night"
    assert serper_calls == []
    assert "TYPE-MOON" in res_fuyuki[0].snippet

    # 2) Wiki 返回非空但日程噪声分不够，门控触发升级到 Serper 并由 RRF 排序胜出
    res_9mm = asyncio.run(
        hybrid.search_hybrid(
            "9mm Parabellum Bullet 会社 ブランド バンド",
            original="9mm Parabellum Bullet",
            category="Org",
            context_terms=["滝善充"],
        )
    )
    assert len(serper_calls) == 1
    assert "日本のロックバンド" in res_9mm[0].snippet


def test_hybrid_parallel_runs_concurrently_with_heterogeneous_queries():
    from manga_translator.search import HybridParallelSearchProvider

    captured = {}

    class _Backend:
        def __init__(self, name, result):
            self.name = name
            self._result = result

        def is_configured(self):
            return True

        async def search(self, query, *, objective=None, **_kw):
            captured[self.name] = (query, objective)
            await asyncio.sleep(0.02)
            return [self._result]

    wiki = _Backend(
        "wikipedia",
        SearchResult(
            title="spinoid",
            url="https://dic.pixiv.net/a/spinoid",
            snippet="spinoidはしづ原作、1stPLACE制作の音楽映像プロジェクト。",
        ),
    )
    exa = _Backend(
        "exa",
        SearchResult(
            title="spinoid official",
            url="https://dic.pixiv.net/a/spinoid?utm_source=exa",
            snippet="spinoidはしづによるキャラクターとストーリーを中心にしたプロジェクト。",
        ),
    )
    parallel = HybridParallelSearchProvider([("wikipedia", wiki), ("exa", exa)])

    terms = [{"original": "spinoid", "category": "Item"}]
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(term_search_provider="hybrid_parallel"),
            provider=parallel,
            custom_prompt_json={"project_data": {"title": "1stPLACE"}},
        )
    )
    assert captured["wikipedia"][0] == "spinoid 1stPLACE"
    assert captured["wikipedia"][1] is None
    assert "spinoid" in captured["exa"][0]
    assert captured["exa"][1] is not None
    assert "1stPLACE" in terms[0]["description"]


def test_mentions_term_and_dynamic_settings_support_hybrid_and_kana_variants():
    from manga_translator.search import mentions_term
    from ui.main_page import dynamic_settings

    assert mentions_term("物語の主人公まつりについて", "マツリ") is True
    assert mentions_term("カタカナ表記マツリ登場", "まつり") is True

    cfg = SimpleNamespace(
        translator=SimpleNamespace(translator="openai_hq", term_search_provider="hybrid_cascade"),
        ocr=SimpleNamespace(ocr="48px", secondary_ocr="mocr", use_hybrid_ocr=False),
        colorizer=SimpleNamespace(colorizer="none"),
        render=SimpleNamespace(renderer="default"),
    )
    search_groups = dynamic_settings._selected_api_group_keys(cfg)["search"]
    assert {"search_exa", "search_tavily", "search_serper"} <= set(search_groups)


def test_clean_and_summarize_drops_ui_noise_dedups_and_stops_low_score_collision():
    from manga_translator.search import clean_search_snippet, summarize_term_search_results

    raw_skima = (
        "SKIMA(スキマ) ハイスピード藤森 フォロー: 1 フォロワー: 55 過去最高ランク:プラチナ "
        "評価: 13 0 0 0 電話番号認証済み イラスト実績 販売実績 コミッション 13件"
    )
    cleaned_skima = clean_search_snippet(raw_skima)
    assert "フォロワー" not in cleaned_skima
    assert "電話番号認証済み" not in cleaned_skima
    assert "ハイスピード藤森" in cleaned_skima

    raw_yt = "IA PROJECT .dsd -Sidu Video Works 2011-2014- IA PROJECT•162K views 14:11"
    cleaned_yt = clean_search_snippet(raw_yt)
    assert "162K views" not in cleaned_yt
    assert "14:11" not in cleaned_yt

    # 高分命中上下文后不再硬拼第二条同名歌词撞车噪音
    summary_lyra = summarize_term_search_results(
        [
            SearchResult(
                title="a.k.a.s.a",
                url="https://1stplace.co.jp/artist/akasa",
                snippet="a.k.a.s.a. インターネット上に突如現れた、ライラ・オー・ヒトリの3名からなる男性バーチャルアイドルグループ。",
            ),
            SearchResult(
                title="ライラ / 初音ミク",
                url="https://example.com/lyrics/lyra",
                snippet="shino feat.初音ミク ライラ歌詞ふりがな付きのページです。無料歌詞検索、音楽情報サイト。",
            ),
        ],
        term="ライラ",
        category="Person",
        context_terms=["a.k.a.s.a"],
    )
    assert "男性バーチャルアイドルグループ" in summary_lyra
    assert "初音ミク" not in summary_lyra

    # 高度复读的两条结果去重（同时剥离残缺短链）
    summary_wall = summarize_term_search_results(
        [
            SearchResult(
                title="spinoid",
                url="https://spinoid.jp",
                snippet="人々が住む街から大きな壁を隔てた向こう、国と認められることのない地、『壁の外』。",
            ),
            SearchResult(
                title="spinoid intro",
                url="https://youtube.com/watch?v=1",
                snippet="be/5UPIzmuAtoI 人々が住む街から大きな壁を隔てた向こう、国と認められることのない地、『壁の外』。",
            ),
        ],
        term="壁の外",
        category="Location",
    )
    assert "be/5UPIzmuAtoI" not in summary_wall
    assert summary_wall.count("大きな壁を隔てた向こう") == 1


def test_enrich_prefers_page_matched_anchors_and_handles_noisy_multiword_hint():
    provider_queries = []

    class _ContextProvider(_FakeProvider):
        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            provider_queries.append(query)
            if query.startswith(".dsd"):
                return [
                    SearchResult(
                        title=".dsd",
                        url="https://1stplace.co.jp",
                        snippet=".dsd は 1stPLACE と しづ による画集・映像作品シリーズ。",
                    )
                ]
            if query == "扉の外 土橋奥二郎 ラノベ":
                return []
            if query == "扉の外 ラノベ":
                return [
                    SearchResult(
                        title="扉の外",
                        url="https://dengekibunko.jp/product/tobira",
                        snippet="扉の外は土橋真二郎による電撃文庫のライトノベル作品。",
                    )
                ]
            return []

    custom_prompt = {
        "glossary": {
            "Item": [
                {
                    "original": "spinoid",
                    "description": "Unrelated animation series in another chapter.",
                }
            ],
            "Org": [
                {
                    "original": "1stPLACE",
                    "description": "Creative company collaborating with しづ.",
                }
            ],
        }
    }
    terms = [
        {"original": ".dsd", "category": "Org"},
        {"original": "扉の外", "category": "Item", "search_hint": "土橋奥二郎 ラノベ"},
    ]
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(),
            provider=_ContextProvider(),
            custom_prompt_json=custom_prompt,
            source_texts=[".dsd「GOD」シリーズ 1stPLACE刊", "土橋奥二郎『扉の外』"],
        )
    )

    assert provider_queries[0] == ".dsd 1stPLACE"
    assert "spinoid" not in provider_queries[0]
    assert "1stPLACE" in terms[0]["description"]
    assert "扉の外 土橋奥二郎 ラノベ" in provider_queries
    assert "扉の外 ラノベ" in provider_queries
    assert "土橋真二郎" in terms[1]["description"]


def test_short_katakana_boundary_noise_block_and_cooccurring_org_anchor_priority():
    from manga_translator.search import mentions_term, summarize_term_search_results

    # 2-3 字片假名不得误匹配进外来词中间音节（例如 セブンオークス 不包含独立角色 オー）
    assert mentions_term("ケント州セブンオークス在住。", "オー") is False
    assert mentions_term("ライラ・オー・ヒトリの3名からなるグループ", "オー") is True

    # 区块链/Meme币商业噪点直接被降噪拦截
    blocked = summarize_term_search_results(
        [
            SearchResult(
                title="DUKO Coin",
                url="https://example.com/crypto",
                snippet="DUKO is a meme coin on the Solana blockchain for dog lovers.",
            )
        ],
        term="duko",
        category="Person",
    )
    assert blocked == ""

    # 同句共现与 Org/Item 锚点优先于跨段 Person；并过滤简体中文泛词
    recorded = []

    class _MockProvider(_FakeProvider):
        async def search(
            self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None
        ):
            recorded.append(query)
            return [
                SearchResult(
                    title="a.k.a.s.a",
                    url="https://1stplace.co.jp",
                    snippet="a.k.a.s.a. はライラ・オー・ヒトリの3名組男性バーチャルグループ。",
                )
            ]

    custom_prompt = {
        "glossary": {
            "Person": [
                {"original": "ハイスピード藤森", "description": "別の段のイラストレーター。"}
            ],
            "Org": [
                {"original": "1stPLACE", "description": "Creative company."}
            ],
            "Item": [
                {"original": "a.k.a.s.a", "description": "Virtual artist group."}
            ],
        }
    }
    terms = [
        {"original": "オー", "category": "Person", "search_hint": "a.k.a.s.a 虚拟艺术家"},
    ]
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(),
            provider=_MockProvider(),
            custom_prompt_json=custom_prompt,
            source_texts=[
                "ハイスピード藤森さんの作品。",
                "バーチャルアーティストグループ「a.k.a.s.a」の、ライラ、オー、ヒトリのデビューが決定！",
            ],
        )
    )
    assert recorded[0] == "オー a.k.a.s.a"
    assert "仮想" not in recorded[0] and "虚拟艺术家" not in recorded[0]
    assert "a.k.a.s.a." in terms[0]["description"]


def test_wiki_hatnote_cleanup_boilerplate_penalty_and_fallback_query_unlock():
    from manga_translator.search import (
        HybridCascadeSearchProvider,
        adapt_query_for_provider,
        clean_search_snippet,
        mentions_term,
    )

    dirty_wiki = (
        "秋葉原 この項目では、地域について説明しています。"
        " - 台東区の地名については「#秋葉原(町丁)」をご覧ください。"
        " - 企業については「秋葉原 (企業)」をご覧ください。"
        " - 独自研究が含まれているおそれがあります。( 2008年1月) -"
        " 秋葉原は東京都千代田区を中心とする世界有数の電気街。"
    )
    cleaned = clean_search_snippet(dirty_wiki)
    assert "この項目では" not in cleaned
    assert "ご覧ください" not in cleaned
    assert "独自研究が含まれている" not in cleaned
    assert "秋葉原は東京都千代田区を中心とする世界有数の電気街" in cleaned

    # 含数字混写品牌名在正文与词典写法存在空格差异时双向整词命中
    assert mentions_term("1st PLACE公式情報", "1stPLACE") is True
    assert mentions_term("1stPLACE株式会社", "1st PLACE") is True

    # 2次創作ガイドライン / official shop 法律商店壳页不可在级联首跳截停
    serper_calls = []
    exa_calls = []

    class _SerperMock:
        name = "serper"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            serper_calls.append(query)
            return [
                SearchResult(
                    title="a.k.a.s.a official shop",
                    url="https://official.example.com/guidelines",
                    snippet="『a.k.a.s.a 2次創作ガイドライン』2023年4月版a.k.a.s.a関連の2次創作を行う際、こちらのガイドラインを事前にご確認お願いいたします。 a.k.a.s.a official shop.",
                )
            ]

    class _ExaMock:
        name = "exa"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            exa_calls.append(query)
            return [
                SearchResult(
                    title="a.k.a.s.a",
                    url="https://1stplace.co.jp/akasa",
                    snippet="a.k.a.s.aは1stPLACEが手掛ける3名組バーチャルアーティストグループ。",
                )
            ]

    cascade = HybridCascadeSearchProvider([("serper", _SerperMock()), ("exa", _ExaMock())])
    cascade_res = asyncio.run(
        cascade.search_hybrid(
            "a.k.a.s.a 1stPLACE",
            original="a.k.a.s.a",
            category="Org",
            context_terms=["1stPLACE"],
        )
    )
    assert len(serper_calls) == 1
    assert len(exa_calls) == 1
    assert "バーチャルアーティストグループ" in cascade_res[0].snippet

    # Fallback 阶段明确解绑先前失败的主锚点与主 hint
    assert (
        adapt_query_for_provider(
            "serper",
            original=".dsd",
            category="Org",
            base_query=".dsd しづ",
            context_anchors=["1stPLACE", "しづ"],
            search_hint="series",
            allow_context_injection=False,
        )
        == ".dsd しづ"
    )
    assert (
        adapt_query_for_provider(
            "wikipedia",
            original=".dsd",
            category="Org",
            base_query=".dsd",
            context_anchors=["1stPLACE"],
            allow_context_injection=False,
        )
        == ".dsd"
    )


def test_dsd_anchor_noise_filtering_weak_jp_anchor_and_fallback_switch():
    from manga_translator.search import HybridParallelSearchProvider

    wiki_calls = []
    serper_calls = []

    class _WikiMock:
        name = "wikipedia"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            wiki_calls.append(query)
            return []

    class _SerperMock:
        name = "serper"

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            serper_calls.append(query)
            if query == ".dsd しづ":
                return [
                    SearchResult(
                        title=".dsd | しづ",
                        url="https://dic.nicovideo.jp/a/.dsd",
                        snippet=".dsd はイラストレーターしづによる画集・映像作品シリーズで、1stPLACE関連企画として展開。",
                    )
                ]
            return []

    parallel = HybridParallelSearchProvider([("wikipedia", _WikiMock()), ("serper", _SerperMock())])
    custom_prompt = {
        "glossary": {
            "Person": [{"original": "しづ", "translation": "しづ"}],
            "Org": [{"original": "1stPLACE", "translation": "1stPLACE"}],
        }
    }
    terms = [{"original": ".dsd", "category": "Org", "search_hint": "dsd GOD series"}]
    asyncio.run(
        term_search.enrich_terms_with_search(
            terms,
            _config(term_search_provider="hybrid_parallel"),
            provider=parallel,
            custom_prompt_json=custom_prompt,
            source_texts=["しづの画集", "1st PLACE「GOD」シリーズ .dsd/V KADOKAWA"],
        )
    )

    assert len(serper_calls) == 2
    assert serper_calls[0] == ".dsd 1stPLACE"
    assert serper_calls[1] == ".dsd しづ"
    assert all("GOD" not in q and "series" not in q for q in serper_calls)
    assert wiki_calls == [".dsd 1stPLACE", ".dsd しづ"]
    assert "しづ" in terms[0]["description"]


def test_long_page_term_window_upper_nav_demotion_and_title_context_keep():
    from manga_translator.search import clean_search_snippet, summarize_term_search_results

    long_bio = (
        "しづ プロフィール 映像作家としてミュージックビデオを中心に活動をしており、"
        "カゲロウプロジェクトのMV全般を担当。延命治療やセツナドライブ等の映像制作でも高い評価を受けているクリエイターである。"
        " また各種小説の表紙イラストやジャケットアートワーク等でも幅広く活動している。"
        " 初の画集『.dsd -しづ イラストレーション ワークス 2011-2015-』はKADOKAWAより刊行された。"
    )
    summarized_dsd = summarize_term_search_results(
        [SearchResult(title="しづ - 1stPLACE", url="https://1stplace.co.jp/artist/sidu", snippet=long_bio)],
        term=".dsd",
        category="Org",
        context_terms=["1stPLACE"],
        max_chars=220,
    )
    assert ".dsd" in summarized_dsd
    assert "イラストレーション" in summarized_dsd

    # 页头含 Image N + 大写菜单目录的无关页不可压过带正文主语的正牌页面，且正牌页面保留标题锚点并截停笔画字典噪音
    res_akasa = summarize_term_search_results(
        [
            SearchResult(
                title="IA - 1stPLACE株式会社",
                url="https://1stplace.co.jp/ia",
                snippet=(
                    "Image 3 Image 5 Image 7 HOME BUSINESS IP CREATION CONTENT CREATION MUSIC LABEL "
                    "SOFT WARE MERCHANDISING ARIA IA OИE HIPPI カゲロウプロジェクト a.k.a.s.a spinoid"
                ),
            ),
            SearchResult(
                title="a.k.a.s.a - 1stPLACE株式会社",
                url="https://1stplace.co.jp/business/ip_creation/a_k_a_s_a-2",
                snippet="インターネット上に突如現れた、ライラ・オー・ヒトリの3名からなる男性バーチャルアイドルグループ。",
            ),
            SearchResult(
                title="ヒトリ 漢字一覧",
                url="https://kanji.example.com/hitori",
                snippet="画数別なまえ漢字一覧 「ひとり」の漢字一覧 カタカナ:ヒトリ ローマ字:hitori 書き順と画数",
            ),
        ],
        term="ヒトリ",
        category="Person",
        context_terms=["a.k.a.s.a", "1stPLACE"],
    )
    assert "a.k.a.s.a" in res_akasa
    assert "男性バーチャルアイドルグループ" in res_akasa
    assert "画数別なまえ漢字" not in res_akasa
    assert "HOME BUSINESS" not in clean_search_snippet(res_akasa)

    # “辞典未登录单词”及“纯 SNS 无定义口号标签贴”均不可作为有效词条摘要返回
    unregistered = summarize_term_search_results(
        [
            SearchResult(
                title="創闘 - 漢字ポータル",
                url="https://kanji.example.org/soto",
                snippet="創闘 よみ:ソウトウ 常用漢字のポータルサイト 意味:『創闘』は辞書などには登録されていない単語です。",
            ),
            SearchResult(
                title="創闘 試合告知",
                url="https://x.com/soccer_club/status/1",
                snippet="今季最後のホームゲーム。ぜひ会場で、ともに戦ってください。#中央大学学友会サッカー部 #創闘",
            ),
        ],
        term="創闘",
        category="Item",
        context_terms=["しづ"],
    )
    assert unregistered == ""

    # 多源同时抓到同一二创条款页时，RRF 也不得将其刷正并压过真实简介页
    from manga_translator.search import fuse_and_rank_search_results

    boilerplate = SearchResult(
        title="a.k.a.s.a 2次創作ガイドライン",
        url="https://1stplace.co.jp/akasa/guideline",
        snippet="『a.k.a.s.a 2次創作ガイドライン』2023年4月版 a.k.a.s.a関連の2次創作を行う際、事前にご確認お願いいたします。",
    )
    real_bio = SearchResult(
        title="a.k.a.s.a - ピクシブ百科事典",
        url="https://dic.pixiv.net/a/a.k.a.s.a",
        snippet="a.k.a.s.aとは、ライラ・オー・ヒトリの3人からなる男性バーチャルアイドルグループである。",
    )
    fused_akasa = fuse_and_rank_search_results(
        [("serper", [boilerplate]), ("tavily", [boilerplate]), ("exa", [real_bio])],
        term="a.k.a.s.a",
        category="Org",
        context_terms=["1stPLACE"],
    )
    assert fused_akasa[0][1].url == real_bio.url


def test_http_proxy_async_resolution_uses_short_ttl_cache(monkeypatch):
    from manga_translator.search import _http
    from manga_translator.utils import system_proxy

    calls = []
    monkeypatch.setattr(_http, "_PROXY_CACHE", {})
    monkeypatch.setattr(_http, "is_system_proxy_enabled", lambda: True)

    def _fake_winhttp(url):
        calls.append(url)
        return "http://127.0.0.1:7890"

    _fake_winhttp.__module__ = system_proxy.__name__
    monkeypatch.setattr(_http, "resolve_system_proxy_url", _fake_winhttp)

    first = asyncio.run(_http._resolve_proxy_async("https://api.exa.ai/search"))
    second = asyncio.run(_http._resolve_proxy_async("https://api.exa.ai/other"))
    assert first == "http://127.0.0.1:7890"
    assert second == "http://127.0.0.1:7890"
    assert len(calls) == 1


def test_term_search_defaults_off_and_uses_hybrid_parallel(monkeypatch):
    from core.config_models import TranslatorSettings
    from manga_translator.config import TranslatorConfig
    from manga_translator.search import DEFAULT_SEARCH_PROVIDER

    assert DEFAULT_SEARCH_PROVIDER == "hybrid_parallel"

    cfg = TranslatorConfig()
    assert cfg.term_search_enabled is False
    assert cfg.term_search_provider == "hybrid_parallel"

    ui_cfg = TranslatorSettings()
    assert ui_cfg.term_search_enabled is False
    assert ui_cfg.term_search_provider == "hybrid_parallel"

    example_cfg = json.loads(
        (_bootstrap.ROOT / "config" / "config-example.json").read_text(encoding="utf-8")
    )
    assert example_cfg["translator"]["extract_glossary"] is False
    assert example_cfg["translator"]["term_search_enabled"] is False
    assert example_cfg["translator"]["term_search_provider"] == "hybrid_parallel"

    called_providers = []

    class _FakeHybridProvider:
        name = "hybrid_parallel"

        def is_configured(self):
            return True

        async def search(self, query, *, num_results=3, timeout=15.0, search_type="auto", objective=None):
            called_providers.append(query)
            return [SearchResult(title="Excalibur", url="https://example.com", snippet="Excalibur holy sword.")]

    def _fake_get_provider(name):
        called_providers.append(("get", name))
        return _FakeHybridProvider()

    monkeypatch.setattr(term_search, "get_search_provider", _fake_get_provider)

    # 默认配置下新用户不会触发联网搜索
    terms_disabled = _terms("Excalibur")
    asyncio.run(term_search.enrich_terms_with_search(terms_disabled, TranslatorConfig()))
    assert called_providers == []
    assert "description" not in terms_disabled[0]

    # 开启后未显式指定或保持默认值时，默认使用 hybrid_parallel
    terms_enabled = _terms("Excalibur")
    enabled_cfg = TranslatorConfig(term_search_enabled=True)
    assert enabled_cfg.term_search_provider == "hybrid_parallel"
    asyncio.run(term_search.enrich_terms_with_search(terms_enabled, enabled_cfg))
    assert ("get", "hybrid_parallel") in called_providers
    assert "Excalibur" in terms_enabled[0]["description"]


def test_term_search_legacy_config_migration_and_ui_toggle():
    from core.config_models import TranslatorSettings
    from manga_translator.config import TranslatorConfig
    from manga_translator.search import normalize_term_search_app_data
    from ui.main_page import dynamic_settings

    # 老版本仅配了非空 term_search_provider 时兼容自动开启
    legacy_exa = TranslatorConfig.model_validate({"term_search_provider": "exa"})
    assert legacy_exa.term_search_enabled is True
    assert legacy_exa.term_search_provider == "exa"

    legacy_ui_exa = TranslatorSettings.model_validate({"term_search_provider": "exa"})
    assert legacy_ui_exa.term_search_enabled is True
    assert legacy_ui_exa.term_search_provider == "exa"

    # 老版本传空字符串关闭时自动迁移为 disabled + 默认 hybrid_parallel
    legacy_off = TranslatorConfig.model_validate({"term_search_provider": ""})
    assert legacy_off.term_search_enabled is False
    assert legacy_off.term_search_provider == "hybrid_parallel"

    # 新用户配置显式关闭即使已有 hybrid_parallel 也保持关闭
    explicit_off = normalize_term_search_app_data(
        {"translator": {"term_search_enabled": False, "term_search_provider": "hybrid_parallel"}}
    )
    assert explicit_off["translator"]["term_search_enabled"] is False
    assert explicit_off["translator"]["term_search_provider"] == "hybrid_parallel"

    # dynamic_settings 在关闭时不展示 search API 分组，开启时才展示
    cfg_off = SimpleNamespace(
        translator=SimpleNamespace(
            translator="openai_hq",
            term_search_enabled=False,
            term_search_provider="hybrid_parallel",
        ),
        ocr=SimpleNamespace(ocr="48px", secondary_ocr="mocr", use_hybrid_ocr=False),
        colorizer=SimpleNamespace(colorizer="none"),
        render=SimpleNamespace(renderer="default"),
    )
    assert dynamic_settings._selected_api_group_keys(cfg_off)["search"] == []

    cfg_on = SimpleNamespace(
        translator=SimpleNamespace(
            translator="openai_hq",
            term_search_enabled=True,
            term_search_provider="hybrid_parallel",
        ),
        ocr=SimpleNamespace(ocr="48px", secondary_ocr="mocr", use_hybrid_ocr=False),
        colorizer=SimpleNamespace(colorizer="none"),
        render=SimpleNamespace(renderer="default"),
    )
    assert {"search_exa", "search_tavily", "search_serper"} <= set(
        dynamic_settings._selected_api_group_keys(cfg_on)["search"]
    )


if __name__ == "__main__":
    test_enrich_fills_missing_description_and_caps_requests()
    test_enrich_skips_terms_with_existing_description()
    test_enrich_uses_cache_across_calls()
    test_enrich_tolerates_provider_failure()
    test_enrich_disabled_without_provider_configured()
    test_enrich_skipped_when_provider_setting_empty()
    test_enrich_defaults_when_config_values_missing()
    test_enrich_passes_search_type_and_normalizes_unknown()
    test_enrich_uses_bare_query_without_category_hint()
    test_enrich_falls_back_to_bare_when_hinted_summary_misses_term()
    test_enrich_skips_description_when_all_queries_miss_term()
    test_enrich_accepts_spaced_term_in_summary_without_fallback()
    test_enrich_falls_back_when_hinted_summary_only_matches_substring()
    test_query_helpers()
    test_get_search_provider_registry()
    test_summarize_search_results_joins_and_truncates()
    test_exa_env_key_helpers()
    test_term_search_i18n_keys_exist_in_all_locales()
    test_settings_layout_exposes_term_search_keys()
    print("term search tests passed")
