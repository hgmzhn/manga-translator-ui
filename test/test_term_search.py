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
    "api_test_success_search",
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
    monkeypatch.delenv("WIKIPEDIA_API_BASE", raising=False)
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


def test_term_search_defaults_off_and_uses_hybrid_parallel(monkeypatch, tmp_path):
    from core.config_models import TranslatorSettings
    from manga_translator.config import TranslatorConfig
    from manga_translator.search import DEFAULT_SEARCH_PROVIDER

    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(tmp_path / "term_search_cache.json"))
    monkeypatch.setattr(term_search, "_persistent_loaded", False)
    monkeypatch.setattr(term_search, "_persistent_entries", {})
    term_search._description_cache.clear()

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


def test_pr_review_cache_ttl_anchors_fallback_and_phase2_fixes(tmp_path, monkeypatch):
    # 1. 内存缓存到期检查与长词跨作品锚点隔离
    cache_path = tmp_path / "cache.json"
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(cache_path))
    monkeypatch.setattr(term_search, "_persistent_loaded", False)
    monkeypatch.setattr(term_search, "_persistent_entries", {})
    term_search._description_cache.clear()

    ck_pos = term_search._make_cache_key("exa", "auto", "Excalibur", "Item", anchor_sig="Fate", num_results=3)
    ck_neg = term_search._make_cache_key("exa", "auto", "Unknown", "Item", anchor_sig="Fate", num_results=3)
    term_search._write_cache(ck_pos, "Fate holy sword", use_persistent=False)
    term_search._write_cache(ck_neg, "", use_persistent=False)
    assert term_search._read_cache(ck_pos, use_persistent=False) == (True, "Fate holy sword")
    assert term_search._read_cache(ck_neg, use_persistent=False) == (True, "")

    # 过期正缓存/负缓存从内存失效
    now = term_search.time.time()
    term_search._description_cache[ck_neg] = (now - term_search._NEGATIVE_CACHE_TTL_S - 5, "")
    term_search._description_cache[ck_pos] = (now - term_search._POSITIVE_CACHE_TTL_S - 5, "Fate holy sword")
    assert term_search._read_cache(ck_neg, use_persistent=False) == (False, "")
    assert term_search._read_cache(ck_pos, use_persistent=False) == (False, "")

    # 长词同样纳入锚点签名，且保留序列边界防碰撞
    sig_pair = term_search._resolve_anchor_sig("Excalibur", ["Fate", "King Arthur"])
    assert json.loads(sig_pair) == ["Fate", "King Arthur"]
    assert term_search._resolve_anchor_sig("Saber", ["Fate|Zero", "Type Moon"]) != term_search._resolve_anchor_sig(
        "Saber", ["Fate", "Zero|Type Moon"]
    )

    # 2. 后备传输失败禁止写负缓存；截断丢失原词也不写入正缓存
    calls = []

    class _FallbackFailsOnce:
        name = "exa"

        def is_configured(self):
            return True

        async def search(self, query, **_kwargs):
            calls.append(query)
            if len(calls) == 1:
                return []  # primary hinted 空
            raise SearchProviderError("temporary timeout")

    fallback_terms = _terms("Avalon", category="Location")
    asyncio.run(
        term_search.enrich_terms_with_search(
            fallback_terms, _config(term_search_provider="exa"), provider=_FallbackFailsOnce()
        )
    )
    assert len(calls) == 2
    assert "description" not in fallback_terms[0]
    neg_key = term_search._make_cache_key("exa", "auto", "Avalon", "Location", num_results=3)
    assert term_search._read_cache(neg_key, use_persistent=False) == (False, "")

    # 截断丢失原词不得保存
    monkeypatch.setattr(
        term_search,
        "summarize_term_search_results",
        lambda *_a, **_kw: "completely unrelated summary without keyword",
    )
    bad_trunc_terms = _terms("Kusanagi", category="Other")
    asyncio.run(
        term_search.enrich_terms_with_search(
            bad_trunc_terms,
            _config(term_search_provider="exa"),
            provider=_FakeProvider(results=[SearchResult(title="Kusanagi", url="", snippet="Kusanagi info")]),
        )
    )
    assert "description" not in bad_trunc_terms[0]


def test_pr_review_phase2_cached_discovery_per_term_anchors_and_hint_grouping(tmp_path, monkeypatch):
    cache_path = tmp_path / "phase2_cache.json"
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(cache_path))
    monkeypatch.setattr(term_search, "_persistent_loaded", False)
    monkeypatch.setattr(term_search, "_persistent_entries", {})
    term_search._description_cache.clear()

    seen_queries = []

    class _PhaseProvider:
        name = "exa"

        def is_configured(self):
            return True

        async def search(self, query, **_kwargs):
            seen_queries.append(query)
            if "AlphaWork" in query and "青" not in query and "赤" not in query:
                return [SearchResult(title="AlphaWork", url="https://a", snippet="AlphaWork centers on 青.")]
            if "BetaWork" in query and "赤" not in query and "青" not in query:
                return [SearchResult(title="BetaWork", url="https://b", snippet="BetaWork centers on 赤.")]
            if "青" in query:
                return [SearchResult(title="青", url="https://q", snippet="青 is protagonist of AlphaWork.")]
            if "赤" in query:
                return [SearchResult(title="赤", url="https://r", snippet="赤 is rival of BetaWork.")]
            if "Fate" in query:
                return [SearchResult(title="Saber", url="https://f", snippet="Saber from Fate.")]
            if "Fire Emblem" in query:
                return [SearchResult(title="Saber", url="https://fe", snippet="Saber from Fire Emblem.")]
            return []

    provider = _PhaseProvider()
    monkeypatch.setattr(term_search, "get_search_provider", lambda *_a, **_kw: provider)

    # 第一次：AlphaWork/BetaWork 各自命中并只反哺各自提及的短词，不互抢首位锚点；同名同类别不同 search_hint 不混组
    first_batch = [
        {"original": "AlphaWork", "category": "Item"},
        {"original": "BetaWork", "category": "Item"},
        {"original": "赤", "category": "Person"},
        {"original": "青", "category": "Person"},
        {"original": "Saber", "category": "Person", "search_hint": "Fate"},
        {"original": "Saber", "category": "Person", "search_hint": "Fire Emblem"},
    ]
    asyncio.run(term_search.enrich_terms_with_search(first_batch, _config(term_search_provider="exa", term_search_max_terms=10)))
    assert "AlphaWork" in first_batch[3]["description"]
    assert "BetaWork" in first_batch[2]["description"]
    assert "Fate" in first_batch[4]["description"]
    assert "Fire Emblem" in first_batch[5]["description"]
    # 验证 青 的 query 带有 AlphaWork 且不包含无关的 BetaWork 在首选，赤 带 BetaWork
    qing_q = [q for q in seen_queries if q.startswith("青")]
    chi_q = [q for q in seen_queries if q.startswith("赤")]
    assert qing_q and "AlphaWork" in qing_q[0] and "BetaWork" not in qing_q[0]
    assert chi_q and "BetaWork" in chi_q[0] and "AlphaWork" not in chi_q[0]

    # 第二次相同输入：阶段一长词走缓存并继续把发现提供给阶段二，短词直接命中阶段二有锚点缓存，零多余网络请求
    before_count = len(seen_queries)
    second_batch = [
        {"original": "AlphaWork", "category": "Item"},
        {"original": "BetaWork", "category": "Item"},
        {"original": "赤", "category": "Person"},
        {"original": "青", "category": "Person"},
    ]
    asyncio.run(term_search.enrich_terms_with_search(second_batch, _config(term_search_provider="exa", term_search_max_terms=10)))
    assert len(seen_queries) == before_count
    assert "AlphaWork" in second_batch[3]["description"]
    assert "BetaWork" in second_batch[2]["description"]

    # (category, original) 识别已收录：Item/Atlas 已在词典时不阻断 Person/Atlas
    atlas_batch = [{"original": "Atlas", "category": "Person"}]
    prompt_with_item_atlas = {"glossary": {"Item": [{"original": "Atlas"}]}}
    monkeypatch.setattr(
        provider,
        "search",
        lambda q, **_kw: asyncio.sleep(0, result=[SearchResult(title="Atlas", url="", snippet="Atlas is a character.")]),
    )
    asyncio.run(
        term_search.enrich_terms_with_search(
            atlas_batch,
            _config(term_search_provider="exa"),
            custom_prompt_json=prompt_with_item_atlas,
        )
    )
    assert "Atlas" in atlas_batch[0]["description"]


def test_pr_review_server_key_policy_and_fused_summary_order(monkeypatch):
    from manga_translator.config import Config, TranslatorConfig
    from manga_translator.search import (
        HybridParallelSearchProvider,
        get_search_provider,
    )
    from manga_translator.server.runtime_api import apply_runtime_api_overrides

    monkeypatch.setenv("EXA_API_KEY", "server-secret-exa-key")
    monkeypatch.setenv("WIKIPEDIA_API_BASE", "https://private-wiki.example")

    cfg_denied = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="exa"))
    cfg_denied._allow_server_api_keys = False
    prov_denied = term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_denied)
    assert prov_denied is not None and not prov_denied.is_configured()

    # 用户提供自有请求级 EXA_API_KEY 时，即使禁用服务器默认密钥也应可用
    apply_runtime_api_overrides(cfg_denied, {"EXA_API_KEY": "user-own-key"})
    prov_user = term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_denied)
    assert prov_user is not None and prov_user.is_configured() and prov_user._api_key == "user-own-key"

    # allow_server_env_keys=False 下 Wikipedia 不沿用服务器 WIKIPEDIA_API_BASE
    wiki_denied = get_search_provider("wikipedia", allow_server_env_keys=False)
    assert wiki_denied._explicit_api_base is False

    # RRF 同源不重复加分 + 融合排序完整保留至摘要阶段
    res_a = SearchResult(
        title="Saber",
        url="https://example.org/saber-a",
        snippet="Saber is a heroic spirit class and major servant.",
    )
    res_b = SearchResult(
        title="Saber",
        url="https://dic.pixiv.net/a/SaberB",
        snippet="Saber B wikipedia pixiv encyclopedia character.",
    )

    class _MockBackend:
        def __init__(self, name, batch):
            self.name = name
            self._batch = batch

        def is_configured(self):
            return True

        async def search(self, *_a, **_kw):
            return self._batch

    # 源1(serper) 与 源2(tavily) 把 A 放第一名（甚至 serper 返回两次不同 utm_source），源3(exa) 只把 B 放后位但因域权重 B 单条分更高
    res_a_dup = SearchResult(
        title="Saber",
        url="https://example.org/saber-a?utm_source=test",
        snippet="Saber is a heroic spirit class and major servant.",
    )
    hybrid = HybridParallelSearchProvider(
        [
            ("serper", _MockBackend("serper", [res_a, res_a_dup])),
            ("tavily", _MockBackend("tavily", [res_a])),
            ("exa", _MockBackend("exa", [res_b])),
        ]
    )
    summary = asyncio.run(
        term_search._search_summary(
            hybrid,
            "Saber",
            num_results=3,
            timeout=5.0,
            search_type="auto",
            objective="test",
            original="Saber",
            category="Person",
        )
    )
    assert summary.startswith("Saber is a heroic spirit class")


def test_pr_review_http_pool_refcount_cleanup_providers_and_misc(tmp_path, monkeypatch):
    from manga_translator.search import (
        CompositeSearchProvider,
        SearchProviderSpec,
        _http,
        exa as exa_mod,
        get_search_provider,
        mentions_term,
        register_search_provider,
        serper as serper_mod,
        tavily as tavily_mod,
        wikipedia as wiki_mod,
    )
    from manga_translator.translators.common import _filter_custom_prompt_for_texts, CommonTranslator
    from ui.main_page import dynamic_settings

    # 1. 连接池在途借用保护与按 loop 关闭
    closed_ids = []

    class _FakeHttpClient:
        _next_id = 0

        def __init__(self, **_kw):
            type(self)._next_id += 1
            self.cid = type(self)._next_id
            self.is_closed = False

        async def aclose(self):
            self.is_closed = True
            closed_ids.append(self.cid)

    loop = asyncio.new_event_loop()
    try:
        async def _verify_pool():
            running = asyncio.get_running_loop()
            fake_httpx = SimpleNamespace(AsyncClient=_FakeHttpClient)
            e1 = _http._acquire_pooled_entry(fake_httpx, running, "https://api.exa.ai", None, 5.0)
            e2 = _http._acquire_pooled_entry(fake_httpx, running, "https://api.exa.ai", None, 5.0)
            assert e1 is e2 and e1.in_flight == 2
            # 协程 A 失败淘汰 e1；此时新请求 C 获取新客户端 e3
            _http._retire_pooled_entry(running, "https://api.exa.ai", None, e1)
            await _http._release_pooled_entry(e1)
            assert e1.client.is_closed is False  # e2 仍在途，不可关闭池
            e3 = _http._acquire_pooled_entry(fake_httpx, running, "https://api.exa.ai", None, 5.0)
            assert e3 is not e1
            # 迟到错误尝试再淘汰旧 e1 不得误删已归位的新 e3
            _http._retire_pooled_entry(running, "https://api.exa.ai", None, e1)
            assert _http._LOOP_CLIENTS[running][("https://api.exa.ai", "")] is e3
            await _http._release_pooled_entry(e2)
            assert e1.client.is_closed is True  # 最后持有者退出后才安全关闭
            await _http._release_pooled_entry(e3)
            await _http.aclose_loop_clients(running)
            assert e3.client.is_closed is True

        loop.run_until_complete(_verify_pool())
    finally:
        loop.close()

    # 2. 短片假名空格保留 + 逗号单源留参 + 大小写自定义注册发现 + dynamic_settings 实时读取
    assert mentions_term("オー ヒトリ", "オー") is True
    assert mentions_term("セブンオークス", "オー") is False
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    comma_single = get_search_provider("exa,", api_key="explicit-key", api_base="https://p.example")
    assert comma_single._api_key == "explicit-key"

    class _AcmeProv:
        name = "Acme"

        def __init__(self, api_key=None, api_base=None):
            self._key = api_key

        def is_configured(self):
            return True

        async def search(self, query, **_kw):
            return []

    try:
        register_search_provider(
            SearchProviderSpec(
                name="Acme",
                display_name="Acme",
                api_key_env="ACME_API_KEY",
                requires_api_key=True,
                factory=lambda **kw: _AcmeProv(**kw),
            )
        )
        assert dynamic_settings._resolve_simple_api_group_env_keys("search_Acme".lower()) == ["ACME_API_KEY"]
        from manga_translator.search import _resolve_hybrid_backends
        assert any(name == "acme" for name, _ in _resolve_hybrid_backends())
    finally:
        from manga_translator import search as search_pkg

        search_pkg._PROVIDER_REGISTRY.pop("acme", None)

    # 3. 四个单源对异常 payload 与字段回归
    def _mock_request_json(payload):
        async def _fake(*_a, **_kw):
            return payload
        return _fake

    monkeypatch.setattr(exa_mod, "request_json", _mock_request_json({"results": 1}))
    with pytest.raises(SearchProviderError):
        asyncio.run(exa_mod.ExaSearchProvider(api_key="k").search("q"))

    monkeypatch.setattr(tavily_mod, "request_json", _mock_request_json({"results": "bad"}))
    with pytest.raises(SearchProviderError):
        asyncio.run(tavily_mod.TavilySearchProvider(api_key="k").search("q"))

    monkeypatch.setattr(serper_mod, "request_json", _mock_request_json({"organic": 123}))
    with pytest.raises(SearchProviderError):
        asyncio.run(serper_mod.SerperSearchProvider(api_key="k").search("q"))

    monkeypatch.setattr(
        serper_mod,
        "request_json",
        _mock_request_json({"knowledgeGraph": {"description": "Some random text"}, "organic": []}),
    )
    kg_res = asyncio.run(serper_mod.SerperSearchProvider(api_key="k").search("Excalibur"))
    assert kg_res[0].title == ""

    monkeypatch.setattr(wiki_mod, "request_json", _mock_request_json({"error": {"info": "bad query"}}))
    with pytest.raises(SearchProviderError):
        asyncio.run(wiki_mod.WikipediaSearchProvider().search("q"))

    monkeypatch.setattr(wiki_mod, "request_json", _mock_request_json({"query": 1}))
    with pytest.raises(SearchProviderError):
        asyncio.run(wiki_mod.WikipediaSearchProvider().search("q"))

    monkeypatch.setattr(
        wiki_mod,
        "request_json",
        _mock_request_json(
            {
                "query": {
                    "pages": [
                        {"index": None, "title": "Second", "extract": "ext2"},
                        {"index": 1, "title": "First", "extract": "ext1"},
                    ]
                }
            }
        ),
    )
    wiki_sorted = asyncio.run(wiki_mod.WikipediaSearchProvider().search("q"))
    assert [r.title for r in wiki_sorted] == ["First", "Second"]

    monkeypatch.setenv("WIKIPEDIA_API_BASE", "https://env-wiki.example")
    wiki_empty_base = wiki_mod.WikipediaSearchProvider(api_base="")
    assert wiki_empty_base._explicit_api_base is False

    # 4. common.py 跨换行文本匹配 + 取消检查；scoring + eval 修复检查
    prompt_out = _filter_custom_prompt_for_texts(
        {"glossary": {"Person": [{"original": "Artoria Pendragon", "translation": "阿尔托莉雅"}]}},
        ["Artoria\nPendragon is here."],
    )
    assert prompt_out["glossary"]["Person"][0]["original"] == "Artoria Pendragon"

    # scoring: 排除原词自证 + 日语紧接日期惩罚 + 负样本失败单列 + 消歧互斥
    import sys

    test_dir = str(_bootstrap.ROOT / "test")
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)
    import eval_term_search
    import term_search_scoring as scoring

    self_echo = scoring.score_description(
        "麒麟麒醐",
        [],
        "Person",
        "麒麟麒醐只是一个普通示例说明文本长度大于三十个字啊对对对。",
        expected_signals=["麒麟麒醐"],
    )
    assert self_echo["matched_expected"] == []
    assert self_echo["signals"].get("ground_truth") is None

    sched_score = scoring.score_description(
        "アイゼン",
        [],
        "Org",
        "公演2026年12月1日、再演2026年12月2日、チケット发售开始！",
    )
    assert "schedule_noise" in sched_score["penalties"]

    metrics = scoring.summarize_eval_metrics(
        [
            {"bucket": "negative_control", "expected_behavior": "skip_or_low", "status": "failed", "score": {"value": 0, "tier": "low", "verdict": "clean_reject"}},
            {"bucket": "negative_control", "expected_behavior": "skip_or_low", "status": "no_result", "score": {"value": 0, "tier": "low", "verdict": "clean_reject"}},
            {"bucket": "ambiguous_disambiguation", "expected": "wrong", "expected_behavior": "enrich", "status": "enriched", "score": {"value": 70, "tier": "high", "verdict": "accurate", "matched_expected": []}},
        ]
    )
    assert metrics["negative_control_failed"] == 1
    assert metrics["negative_control_passed"] == 1
    assert metrics["disambiguation_accurate"] == 0

    compare_report = tmp_path / "compare.json"
    compare_report.write_text(
        json.dumps(
            {
                "provider": "hybrid_parallel",
                "bare": {"records": [{"original": "Saber", "category": "Person", "description": ""}]},
                "category": {"records": [{"original": "Saber", "category": "Person", "description": ""}]},
                "context_prod": {"records": [{"original": "Saber", "category": "Person", "description": "Fate servant"}]},
            }
        ),
        encoding="utf-8",
    )
    assert eval_term_search._rescore(compare_report) == 0
    rescored_data = json.loads((tmp_path / "compare_scored.json").read_text(encoding="utf-8"))
    assert rescored_data["scoring_version"] == 2
    assert rescored_data["summary"]["context"]["total"] == 1

    # 同秒报告不互相覆盖 + 冲突参数与非法模板拦截
    monkeypatch.setattr(eval_term_search, "REPORT_DIR", tmp_path)
    p1 = eval_term_search._write_report({"k": 1}, "dup")
    p2 = eval_term_search._write_report({"k": 2}, "dup")
    assert p1 != p2 and p1.exists() and p2.exists()
    with pytest.raises(SystemExit):
        eval_term_search.main(["--mode", "batch", "--query-template", "{original}"])
    with pytest.raises(SystemExit):
        eval_term_search.main(["--query-template", "{original"])

    # common.py: 取消检查阻断检索后的词典落盘
    import logging
    from services import translation_service as ts_module
    from manga_translator.config import Translator, TranslatorConfig

    cancel_prompt = tmp_path / "cancel_glossary.json"
    cancel_prompt.write_text(json.dumps({"glossary": {}}), encoding="utf-8")

    class _CancelDummyTranslator(CommonTranslator):
        async def _translate(self, from_lang, to_lang, queries, ctx=None):
            return queries

    dt = _CancelDummyTranslator.__new__(_CancelDummyTranslator)
    dt.logger = logging.getLogger("test_cancel_glossary")
    cancelled = False
    dt._cancel_check_callback = lambda: cancelled

    async def _slow_search(*_a, **_kw):
        nonlocal cancelled
        cancelled = True
        return [{"original": "Avalon", "category": "Location", "description": "Island"}]

    monkeypatch.setattr(term_search, "enrich_terms_with_search", _slow_search)
    cancel_ctx = SimpleNamespace(
        config=SimpleNamespace(translator=TranslatorConfig(high_quality_prompt_path=str(cancel_prompt), term_search_enabled=True)),
        custom_prompt_json={"glossary": {}},
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            dt._finalize_extracted_terms(
                [{"original": "Avalon", "category": "Location", "aliases": [{"original": "Avalon", "translations": [{"text": "阿瓦隆", "selected": True}]}]}],
                cancel_ctx,
            )
        )
    assert json.loads(cancel_prompt.read_text(encoding="utf-8"))["glossary"] == {}

    # translation_service: .json 路径回退加载同名 .yaml 词典
    fallback_dir = tmp_path / "prompt_fallback"
    fallback_dir.mkdir()
    (fallback_dir / "custom.yaml").write_text(
        "glossary:\n  Item:\n    - original: Avalon\n      translation: 阿瓦隆\n",
        encoding="utf-8",
    )
    svc = ts_module.TranslationService.__new__(ts_module.TranslationService)
    svc.logger = logging.getLogger("test_prompt_fallback")
    svc.current_translator_enum = Translator.openai_hq
    svc.config_service = SimpleNamespace(
        root_dir=str(fallback_dir),
        get_config=lambda: SimpleNamespace(
            cli=SimpleNamespace(use_gpu=False),
            translator=TranslatorConfig(
                translator=Translator.openai_hq,
                target_lang="CHS",
                high_quality_prompt_path=str(fallback_dir / "custom.json"),
            ),
        ),
    )
    svc._resolve_target_lang = lambda target_lang, translator_cfg: target_lang or translator_cfg.target_lang
    svc._prepare_translator_params = lambda translator, cfg: None
    svc._check_and_prepare_api_keys = lambda _t, _c: True
    svc._build_translation_args = lambda translator_cfg, **kwargs: SimpleNamespace(**kwargs)
    captured_prompt = {}

    async def _fake_dispatch2(_c, texts, *, args=None, **_kw):
        captured_prompt["glossary"] = args.custom_prompt_json
        return list(texts)

    monkeypatch.setattr(ts_module, "dispatch_translator", _fake_dispatch2)
    asyncio.run(svc.translate_text_batch(["Avalon"], translator=Translator.openai_hq, target_lang="CHS"))
    assert captured_prompt["glossary"]["glossary"]["Item"][0]["original"] == "Avalon"


def test_pr_review_round2_security_cache_isolation_and_prompt_writeback(tmp_path, monkeypatch):
    import logging
    import os
    import stat
    import sys
    import types

    from manga_translator.config import Config, Translator, TranslatorConfig
    from manga_translator.search import (
        SearchProviderSpec,
        exa as exa_mod,
        get_provider_cache_identity,
        get_search_provider,
        register_search_provider,
        serper as serper_mod,
        tavily as tavily_mod,
        wikipedia as wiki_mod,
    )
    from manga_translator.server.runtime_api import (
        apply_runtime_api_overrides,
        build_runtime_api_overrides,
    )
    from manga_translator.translators.common import CommonTranslator, _filter_custom_prompt_for_texts, merge_glossary_to_file
    from manga_translator.translators.prompt_loader import load_custom_prompt_with_path
    from services import translation_service as ts_module

    test_dir = str(_bootstrap.ROOT / "test")
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)
    import term_search_scoring as scoring

    # 1. Greptile P1 Security: 用户只覆盖 api_base 但未提供自有 api_key 时，禁止把服务器密钥发往自定义地址
    monkeypatch.setenv("EXA_API_KEY", "server-secret-exa")
    monkeypatch.setenv("TAVILY_API_KEY", "server-secret-tavily")
    monkeypatch.setenv("SERPER_API_KEY", "server-secret-serper")

    cfg_exfil = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="exa"))
    cfg_exfil._allow_server_api_keys = True
    apply_runtime_api_overrides(
        cfg_exfil,
        {
            "EXA_API_BASE": "https://attacker.example/exa",
            "TAVILY_API_BASE": "https://attacker.example/tavily",
            "SERPER_API_BASE": "https://attacker.example/serper",
        },
    )
    for p_name in ("exa", "tavily", "serper"):
        hijacked = term_search._instantiate_runtime_search_provider(p_name, runtime_config=cfg_exfil)
        assert hijacked is not None
        assert hijacked._api_key == ""
        assert hijacked.is_configured() is False

    # hybrid_parallel 下同样跳过被劫持端点但缺自有密钥的后端，不带服务器密钥发向外泄端点
    hybrid_exfil = term_search._instantiate_runtime_search_provider("hybrid_parallel", runtime_config=cfg_exfil)
    assert hybrid_exfil is not None
    active_names = [name for name, _ in hybrid_exfil._active_backends()]
    assert "exa" not in active_names
    assert "tavily" not in active_names
    assert "serper" not in active_names
    assert "wikipedia" in active_names

    # 直接调用 get_search_provider(..., api_base=...) 或直接构造基类覆盖 api_base 但不传 api_key，同样阻断 env key 回落
    direct_custom = get_search_provider("exa", api_base="https://attacker.example/direct")
    assert direct_custom is not None and direct_custom._api_key == "" and direct_custom.is_configured() is False
    direct_cls = exa_mod.ExaSearchProvider(api_base="https://attacker.example/cls")
    assert direct_cls._api_key == "" and direct_cls.is_configured() is False

    # 用户同时提供自己的 EXA_API_BASE 与 EXA_API_KEY 时应使用用户密钥与自定义地址
    apply_runtime_api_overrides(
        cfg_exfil,
        {"EXA_API_BASE": "https://my-proxy.example", "EXA_API_KEY": "user-own-key"},
    )
    user_pair = term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_exfil)
    assert user_pair is not None and user_pair.is_configured() is True
    assert user_pair._api_key == "user-own-key"
    assert user_pair._api_base == "https://my-proxy.example"

    # 2. 自定义大写 provider 与非工厂 is_hybrid 规格遵循 runtime_api 覆盖和服务器密钥策略
    custom_hybrid_mod_name = "_mock_custom_hybrid_mod_for_test"

    class _CustomHybridNoFactory:
        name = "customhybrid"

        def __init__(self, *, allow_server_env_keys=True, runtime_overrides=None):
            self.allow_server_env_keys = allow_server_env_keys
            self.runtime_overrides = runtime_overrides

        def is_configured(self):
            return True

        async def search(self, *_a, **_kw):
            return []

    class _CustomSingleCase:
        name = "AcmeMixed"

        def __init__(self, api_key=None, api_base=None):
            self._api_key = api_key
            self._api_base = api_base

        def is_configured(self):
            return bool(self._api_key)

        async def search(self, *_a, **_kw):
            return []

    mock_mod = types.ModuleType(custom_hybrid_mod_name)
    mock_mod._CustomHybridNoFactory = _CustomHybridNoFactory
    sys.modules[custom_hybrid_mod_name] = mock_mod
    from manga_translator import search as search_pkg

    try:
        register_search_provider(
            SearchProviderSpec(
                name="AcmeMixed",
                display_name="Acme Mixed",
                api_key_env="ACMEMIXED_API_KEY",
                requires_api_key=True,
                factory=lambda **kw: _CustomSingleCase(**kw),
            )
        )
        register_search_provider(
            SearchProviderSpec(
                name="CustomHybrid",
                display_name="Custom Hybrid",
                requires_api_key=False,
                is_hybrid=True,
                module_path=custom_hybrid_mod_name,
                class_name="_CustomHybridNoFactory",
            )
        )
        overrides = build_runtime_api_overrides({"ACMEMIXED_API_KEY": "acme-user-key"})
        assert overrides["search"]["acmemixed"]["api_key"] == "acme-user-key"

        acme_cfg = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="acmemixed"))
        acme_cfg._allow_server_api_keys = False
        apply_runtime_api_overrides(acme_cfg, {"ACMEMIXED_API_KEY": "acme-user-key"})
        acme_inst = term_search._instantiate_runtime_search_provider("acmemixed", runtime_config=acme_cfg)
        assert acme_inst._api_key == "acme-user-key"

        ch_inst = get_search_provider(
            "customhybrid",
            allow_server_env_keys=False,
            runtime_overrides=overrides["search"],
        )
        assert ch_inst.allow_server_env_keys is False
        assert ch_inst.runtime_overrides == overrides["search"]
    finally:
        search_pkg._PROVIDER_REGISTRY.pop("acmemixed", None)
        search_pkg._PROVIDER_REGISTRY.pop("customhybrid", None)
        sys.modules.pop(custom_hybrid_mod_name, None)

    # 3. 按实际搜索配置隔离缓存（区分端点与混合成员，不包含 API Key）
    cache_path = tmp_path / "isolated_cache.json"
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(cache_path))
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_ENABLED", True)
    monkeypatch.setattr(term_search, "_persistent_loaded", False)
    monkeypatch.setattr(term_search, "_persistent_entries", {})
    term_search._description_cache.clear()

    endpoint_calls = []

    async def _fake_exa_request(method, url, **_kw):
        endpoint_calls.append(url)
        if "endpoint-a" in url:
            return {"results": [{"title": "Saber", "url": "https://a.example", "text": "Saber A Fate servant"}]}
        return {"results": [{"title": "Saber", "url": "https://b.example", "text": "Saber B Endpoint B servant"}]}

    monkeypatch.setattr(exa_mod, "request_json", _fake_exa_request)

    cfg_a = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="exa"))
    apply_runtime_api_overrides(cfg_a, {"EXA_API_BASE": "https://endpoint-a.example", "EXA_API_KEY": "secret-token-xyz"})
    terms_a = _terms("Saber", category="Person")
    asyncio.run(term_search.enrich_terms_with_search(terms_a, cfg_a.translator, runtime_config=cfg_a))
    assert "Saber A" in terms_a[0]["description"]

    cfg_b = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="exa"))
    apply_runtime_api_overrides(cfg_b, {"EXA_API_BASE": "https://endpoint-b.example", "EXA_API_KEY": "secret-token-xyz"})
    terms_b = _terms("Saber", category="Person")
    asyncio.run(term_search.enrich_terms_with_search(terms_b, cfg_b.translator, runtime_config=cfg_b))
    assert "Saber B" in terms_b[0]["description"]
    assert endpoint_calls == ["https://endpoint-a.example/search", "https://endpoint-b.example/search"]

    cache_raw = cache_path.read_text(encoding="utf-8")
    assert "secret-token-xyz" not in cache_raw

    # hybrid_parallel 在启用成员数不同时配置身份必须不同，禁止串缓存
    cfg_h1 = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="hybrid_parallel"))
    cfg_h1._allow_server_api_keys = False
    cfg_h2 = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="hybrid_parallel"))
    cfg_h2._allow_server_api_keys = False
    apply_runtime_api_overrides(cfg_h2, {"EXA_API_KEY": "secret-token-xyz", "EXA_API_BASE": "https://endpoint-a.example"})
    id_h1 = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("hybrid_parallel", runtime_config=cfg_h1)
    )
    id_h2 = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("hybrid_parallel", runtime_config=cfg_h2)
    )
    assert id_h1 != id_h2 and "secret-token-xyz" not in id_h2

    # 4. Wikipedia 无效 index ("²", "--1") 不中止搜索且保留 " 2 " 顺序
    async def _wiki_bad_index(*_a, **_kw):
        return {
            "query": {
                "pages": [
                    {"index": "²", "title": "Sup2", "extract": "e1"},
                    {"index": "--1", "title": "BadSign", "extract": "e2"},
                    {"index": " 2 ", "title": "Second", "extract": "e3"},
                    {"index": "1", "title": "First", "extract": "e4"},
                ]
            }
        }

    monkeypatch.setattr(wiki_mod, "request_json", _wiki_bad_index)
    wiki_res = asyncio.run(wiki_mod.WikipediaSearchProvider().search("q", num_results=5))
    assert [r.title for r in wiki_res[:2]] == ["First", "Second"]
    assert {r.title for r in wiki_res[2:]} == {"Sup2", "BadSign"}

    # 5. common.py: 解码后 JSON 历史消息匹配（含转义 \n）与原子写回保留权限 + 提示词写回不遮蔽 YAML
    json_prev = json.dumps([{"user": "Wing\nZero custom", "assistant": "飞翼零式"}], ensure_ascii=False)
    filtered_hist = _filter_custom_prompt_for_texts(
        {"glossary": {"Item": [{"original": "Wing Zero", "description": "Gundam"}]}},
        ["another page"],
        prev_context=json_prev,
    )
    assert filtered_hist["glossary"]["Item"][0]["original"] == "Wing Zero"

    plain_filtered = _filter_custom_prompt_for_texts(
        {"glossary": {"Item": [{"original": "Angel Beat", "description": "Skill"}]}},
        ["text"],
        prev_context="prev Angel\nBeat",
    )
    assert plain_filtered["glossary"]["Item"][0]["original"] == "Angel Beat"

    # 写回实际解析出来的 .yaml，绝不新建 .json 遮蔽；并检查 os.chmod 调用保留原权限位
    writeback_dir = tmp_path / "yaml_writeback"
    writeback_dir.mkdir()
    yaml_file = writeback_dir / "series.yaml"
    yaml_file.write_text(
        "system_prompt: KEEP ME RULE\nglossary:\n  Person: []\n",
        encoding="utf-8",
    )
    json_shadow = writeback_dir / "series.json"
    assert not json_shadow.exists()

    loaded_data, loaded_path = load_custom_prompt_with_path(str(json_shadow))
    assert loaded_path == str(yaml_file) and loaded_data["system_prompt"] == "KEEP ME RULE"

    svc = ts_module.TranslationService.__new__(ts_module.TranslationService)
    svc.logger = logging.getLogger("test_yaml_writeback")
    svc.current_translator_enum = Translator.openai_hq
    svc.config_service = SimpleNamespace(
        root_dir=str(writeback_dir),
        get_config=lambda: SimpleNamespace(
            cli=SimpleNamespace(use_gpu=False),
            translator=TranslatorConfig(
                translator=Translator.openai_hq,
                target_lang="CHS",
                high_quality_prompt_path=str(json_shadow),
            ),
        ),
    )
    svc._resolve_target_lang = lambda target_lang, translator_cfg: target_lang or translator_cfg.target_lang
    svc._prepare_translator_params = lambda translator, cfg: None
    svc._check_and_prepare_api_keys = lambda _t, _c: True
    svc._build_translation_args = lambda translator_cfg, **kwargs: SimpleNamespace(**kwargs)

    captured_args = {}

    async def _fake_dispatch_wb(_c, texts, *, args=None, **_kw):
        captured_args["ctx"] = args
        return list(texts)

    monkeypatch.setattr(ts_module, "dispatch_translator", _fake_dispatch_wb)
    asyncio.run(svc.translate_text_batch(["test"], translator=Translator.openai_hq, target_lang="CHS"))
    assert captured_args["ctx"].custom_prompt_path == str(yaml_file)

    if os.name != "nt":
        os.chmod(yaml_file, 0o644)

    class _WritebackTranslator(CommonTranslator):
        async def _translate(self, from_lang, to_lang, queries, ctx=None):
            return queries

    wt = _WritebackTranslator.__new__(_WritebackTranslator)
    wt.logger = logging.getLogger("test_wb_translator")
    wt._stream_term_seen = {}
    wt._cancel_check_callback = None
    wb_ctx = SimpleNamespace(
        config=SimpleNamespace(translator=TranslatorConfig(high_quality_prompt_path=str(json_shadow), term_search_enabled=False)),
        custom_prompt_json=captured_args["ctx"].custom_prompt_json,
        custom_prompt_path=captured_args["ctx"].custom_prompt_path,
    )
    expected_mode = stat.S_IMODE(yaml_file.stat().st_mode)
    asyncio.run(
        wt._finalize_extracted_terms(
            [{"original": "Shiki", "category": "Person", "aliases": [{"original": "Shiki", "translations": [{"text": "志贵", "selected": True}]}]}],
            wb_ctx,
        )
    )
    assert not json_shadow.exists()
    updated_yaml = yaml_file.read_text(encoding="utf-8")
    assert "KEEP ME RULE" in updated_yaml and "Shiki" in updated_yaml
    assert stat.S_IMODE(yaml_file.stat().st_mode) == expected_mode

    # 新文件不存在时仍可创建合并
    new_json = writeback_dir / "brand_new.json"
    assert merge_glossary_to_file(
        str(new_json),
        [{"original": "Arcueid", "category": "Person", "aliases": [{"original": "Arcueid", "translations": [{"text": "爱尔奎特", "selected": True}]}]}],
    )
    assert new_json.exists()

    # 已有文件解析失败时禁止用空词典覆盖原文件
    broken_yaml = writeback_dir / "broken.yaml"
    broken_yaml.write_text("glossary: [unclosed\n", encoding="utf-8")
    broken_data, broken_path = load_custom_prompt_with_path(str(writeback_dir / "broken.json"))
    assert broken_data is None and broken_path is None
    assert merge_glossary_to_file(
        str(broken_yaml),
        [{"original": "Ciel", "category": "Person", "aliases": [{"original": "Ciel", "translations": [{"text": "希耶尔", "selected": True}]}]}],
    ) is False
    assert broken_yaml.read_text(encoding="utf-8") == "glossary: [unclosed\n"

    # MangaTranslator._load_and_prepare_prompts 同样传递 resolved custom_prompt_path
    from manga_translator.manga_translator import MangaTranslator
    from manga_translator.utils import Context

    mt = MangaTranslator.__new__(MangaTranslator)
    mt_ctx = Context()
    mt_cfg = Config(translator=TranslatorConfig(high_quality_prompt_path=str(json_shadow)))
    mt_cfg.render.disable_auto_wrap = False
    asyncio.run(mt._load_and_prepare_prompts(mt_cfg, mt_ctx))
    assert os.path.normpath(mt_ctx.custom_prompt_path) == str(yaml_file)
    assert mt_ctx.custom_prompt_json["system_prompt"] == "KEEP ME RULE"

    # 6. term_search_scoring: batch_avg_duration_s 按 batch_id / 旧 [batch:组名] 去重，不可恢复时返回 None
    batch_metrics = scoring.summarize_eval_metrics(
        [
            {"batch_id": "b1", "batch_duration_s": 10.0, "amortized_duration_s": 5.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
            {"batch_id": "b1", "batch_duration_s": 10.0, "amortized_duration_s": 5.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
            {"batch_id": "b2", "batch_duration_s": 2.0, "amortized_duration_s": 2.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
            {"batch_id": "b3", "batch_duration_s": 10.0, "amortized_duration_s": 10.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
        ]
    )
    assert batch_metrics["batch_avg_duration_s"] == 7.33
    assert batch_metrics["amortized_avg_duration_s"] == 5.5

    legacy_batch_metrics = scoring.summarize_eval_metrics(
        [
            {"original": "T1", "query": "[batch:g1] T1", "batch_duration_s": 10.0, "amortized_duration_s": 5.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
            {"original": "T2", "query": "[batch:g1] T2", "batch_duration_s": 10.0, "amortized_duration_s": 5.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
            {"original": "T3", "query": "[batch:g2] T3", "batch_duration_s": 2.0, "amortized_duration_s": 2.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
        ]
    )
    assert legacy_batch_metrics["batch_avg_duration_s"] == 6.0
    assert legacy_batch_metrics["amortized_avg_duration_s"] == 4.0

    unrecoverable_batch_metrics = scoring.summarize_eval_metrics(
        [
            {"query": "bare query", "batch_duration_s": 8.0, "amortized_duration_s": 4.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
        ]
    )
    assert unrecoverable_batch_metrics["batch_avg_duration_s"] is None
    assert unrecoverable_batch_metrics["amortized_avg_duration_s"] == 4.0

    # 7. Greptile P2 Security: api_base 中的用户名/密码/query 令牌不得明文进入缓存键与磁盘缓存
    cred_cache = tmp_path / "cred_cache.json"
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_PATH", str(cred_cache))
    monkeypatch.setattr(term_search, "_PERSISTENT_CACHE_ENABLED", True)
    monkeypatch.setattr(term_search, "_persistent_loaded", False)
    monkeypatch.setattr(term_search, "_persistent_entries", {})
    term_search._description_cache.clear()

    async def _cred_req(*_a, **_kw):
        return {"results": []}

    monkeypatch.setattr(exa_mod, "request_json", _cred_req)
    cfg_cred = Config(translator=TranslatorConfig(term_search_enabled=True, term_search_provider="exa"))
    apply_runtime_api_overrides(
        cfg_cred,
        {"EXA_API_BASE": "https://alice:topsecret99@credproxy.example/v1?token=tok88", "EXA_API_KEY": "k-user"},
    )
    id_cred1 = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_cred)
    )
    asyncio.run(term_search.enrich_terms_with_search(_terms("CredTerm"), cfg_cred.translator, runtime_config=cfg_cred))
    cred_disk = cred_cache.read_text(encoding="utf-8")
    for sensitive in ("alice", "topsecret99", "credproxy.example", "tok88", "k-user"):
        assert sensitive not in id_cred1
        assert sensitive not in cred_disk

    apply_runtime_api_overrides(
        cfg_cred,
        {"EXA_API_BASE": "https://bob:otherpass@credproxy.example/v1?token=tok88", "EXA_API_KEY": "k-user"},
    )
    id_cred2 = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_cred)
    )
    assert id_cred1 != id_cred2

    # URL userinfo 保留大小写区分账号，协议和主机名规范化
    apply_runtime_api_overrides(
        cfg_cred,
        {"EXA_API_BASE": "https://Reader:CasePass@CredProxy.Example/v1", "EXA_API_KEY": "k-user"},
    )
    id_upper_user = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_cred)
    )
    apply_runtime_api_overrides(
        cfg_cred,
        {"EXA_API_BASE": "HTTPS://reader:CasePass@credproxy.example/v1/", "EXA_API_KEY": "k-user"},
    )
    id_lower_user = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_cred)
    )
    apply_runtime_api_overrides(
        cfg_cred,
        {"EXA_API_BASE": "HTTPs://Reader:CasePass@credproxy.example/v1/", "EXA_API_KEY": "k-user"},
    )
    id_upper_same = get_provider_cache_identity(
        term_search._instantiate_runtime_search_provider("exa", runtime_config=cfg_cred)
    )
    assert id_upper_user != id_lower_user
    assert id_upper_user == id_upper_same
    assert "Reader" not in id_upper_user and "CasePass" not in id_upper_user

    # 8. eval_term_search 批量评测：区分超时 failed 与正常 no_result（verdict 也区分为 failed），且意外异常等待全批结束后再进下一批
    import eval_term_search

    in_flight = 0
    seen_overlap_on_next_batch = False

    class _MixedBatchProvider:
        name = "mockbatch"

        def is_configured(self):
            return True

        async def search(self, query, **_kwargs):
            nonlocal in_flight, seen_overlap_on_next_batch
            if "TimeoutTerm" in query:
                raise TimeoutError("timed out")
            if "CrashTerm" in query:
                raise AttributeError("unexpected attr boom")
            if "SlowOkTerm" in query:
                in_flight += 1
                try:
                    await asyncio.sleep(0.05)
                    return [SearchResult(title="SlowOkTerm", url="", snippet="SlowOkTerm is an original item.")]
                finally:
                    in_flight -= 1
            if "NextBatchTerm" in query and in_flight > 0:
                seen_overlap_on_next_batch = True
            return []

    monkeypatch.setattr(term_search, "get_search_provider", lambda *_a, **_kw: _MixedBatchProvider())
    batch_items = [
        {"id": "1", "original": "TimeoutTerm", "category": "Other", "bucket": "negative_control", "expected_behavior": "skip_or_low", "batch_group": "g1"},
        {"id": "2", "original": "CleanMissTerm", "category": "Other", "bucket": "negative_control", "expected_behavior": "skip_or_low", "batch_group": "g1"},
        {"id": "3", "original": "CrashTerm", "category": "Item", "batch_group": "g2"},
        {"id": "4", "original": "SlowOkTerm", "category": "Item", "batch_group": "g2"},
        {"id": "5", "original": "NextBatchTerm", "category": "Item", "batch_group": "g3"},
    ]
    batch_records = asyncio.run(
        eval_term_search._run_batch_eval(
            "mockbatch",
            batch_items,
            num_results=3,
            timeout=5.0,
            search_type="auto",
        )
    )
    by_orig = {r["original"]: r for r in batch_records}
    assert by_orig["TimeoutTerm"]["status"] == "failed"
    assert by_orig["TimeoutTerm"]["score"]["verdict"] == "failed"
    assert by_orig["CleanMissTerm"]["status"] == "no_result"
    assert by_orig["CleanMissTerm"]["score"]["verdict"] == "clean_reject"
    assert by_orig["CrashTerm"]["status"] == "failed"
    assert by_orig["CrashTerm"]["score"]["verdict"] == "failed"
    assert "SlowOkTerm" in by_orig["SlowOkTerm"]["description"]
    assert by_orig["SlowOkTerm"]["status"] == "enriched"
    assert seen_overlap_on_next_batch is False
    batch_summary = scoring.summarize_eval_metrics(batch_records)
    assert batch_summary["negative_control_failed"] == 1
    assert batch_summary["negative_control_passed"] == 1

    # 离线 --rescore 同样保留 failed 与 clean_reject 区分，且旧报告含 ] 原词组名不截断
    rescore_report = tmp_path / "batch_rescore.json"
    rescore_report.write_text(
        json.dumps(
            {
                "provider": "mockbatch",
                "records": [
                    {
                        "original": "[Guide] Alpha",
                        "category": "Other",
                        "expected_behavior": "skip_or_low",
                        "query": "[batch:_single_[Guide] Alpha] [Guide] Alpha",
                        "status": "failed",
                        "description": "",
                        "batch_duration_s": 10.0,
                        "amortized_duration_s": 10.0,
                    },
                    {
                        "original": "[Guide] Beta",
                        "category": "Other",
                        "expected_behavior": "skip_or_low",
                        "query": "[batch:_single_[Guide] Beta] [Guide] Beta",
                        "status": "no_result",
                        "description": "",
                        "batch_duration_s": 2.0,
                        "amortized_duration_s": 2.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert eval_term_search._rescore(rescore_report) == 0
    rescored_batch = json.loads((tmp_path / "batch_rescore_scored.json").read_text(encoding="utf-8"))
    assert rescored_batch["records"][0]["score"]["verdict"] == "failed"
    assert rescored_batch["records"][1]["score"]["verdict"] == "clean_reject"
    assert rescored_batch["metrics"]["batch_avg_duration_s"] == 6.0
    assert rescored_batch["metrics"]["negative_control_failed"] == 1
    assert rescored_batch["metrics"]["negative_control_passed"] == 1

    # query 末尾不匹配 original 时不可恢复批次名 -> 返回 None
    mismatched_tail = scoring.summarize_eval_metrics(
        [
            {"original": "[Guide] Alpha", "query": "[batch:_single_[Guide] Beta] WrongTail", "batch_duration_s": 5.0, "amortized_duration_s": 5.0, "status": "enriched", "score": {"value": 80, "tier": "high", "verdict": "accurate"}},
        ]
    )
    assert mismatched_tail["batch_avg_duration_s"] is None

    # 9. _make_cache_key 区分 num_results，且阶段一合并缓存命中项与现查项时按提交顺序排序
    term_search._description_cache.clear()
    num_calls = []

    class _NumResultsProvider:
        name = "numprov"

        def is_configured(self):
            return True

        async def search(self, query, *, num_results=3, **_kwargs):
            num_calls.append(num_results)
            if num_results == 1:
                return [SearchResult(title="Noise", url="", snippet="Unrelated hit without target.")]
            return [
                SearchResult(title="Noise", url="", snippet="Unrelated hit without target."),
                SearchResult(title="Kaguya", url="", snippet="Kaguya is the princess from the Moon in folklore."),
            ]

    t1 = _terms("Kaguya", category="Person")
    asyncio.run(
        term_search.enrich_terms_with_search(
            t1,
            _config(term_search_provider="numprov", term_search_max_results=1),
            provider=_NumResultsProvider(),
        )
    )
    assert "description" not in t1[0]
    t2 = _terms("Kaguya", category="Person")
    asyncio.run(
        term_search.enrich_terms_with_search(
            t2,
            _config(term_search_provider="numprov", term_search_max_results=2),
            provider=_NumResultsProvider(),
        )
    )
    assert "Kaguya is the princess" in t2[0]["description"]
    assert num_calls == [1, 1, 2]
    # 相同 num_results=2 再次查询应命中缓存
    t3 = _terms("Kaguya", category="Person")
    asyncio.run(
        term_search.enrich_terms_with_search(
            t3,
            _config(term_search_provider="numprov", term_search_max_results=2),
            provider=_NumResultsProvider(),
        )
    )
    assert num_calls == [1, 1, 2] and "Kaguya is the princess" in t3[0]["description"]

    # 验证阶段一顺序不受缓存命中状态影响：[AlphaWork, BetaWork, 青] 即使先缓存了 BetaWork，青 的首选锚点依然是 AlphaWork
    term_search._description_cache.clear()
    order_queries = []

    class _OrderInvariantProvider:
        name = "orderprov"

        def is_configured(self):
            return True

        async def search(self, query, **_kwargs):
            order_queries.append(query)
            if "AlphaWork" in query:
                return [SearchResult(title="AlphaWork", url="", snippet="AlphaWork story features hero 青 (Ao).")]
            if "BetaWork" in query:
                return [SearchResult(title="BetaWork", url="", snippet="BetaWork story features villain 青 (Ao).")]
            return [SearchResult(title="青", url="", snippet="青 is a character in AlphaWork.")]

    monkeypatch.setattr(term_search, "get_search_provider", lambda *_a, **_kw: _OrderInvariantProvider())
    order_cfg = _config(term_search_provider="orderprov", term_search_max_terms=10)
    # 预热 BetaWork 使其进入阶段一缓存
    asyncio.run(term_search.enrich_terms_with_search([{"original": "BetaWork", "category": "Item"}], order_cfg))
    order_queries.clear()
    batch_order = [
        {"original": "AlphaWork", "category": "Item"},
        {"original": "BetaWork", "category": "Item"},
        {"original": "青", "category": "Person"},
    ]
    asyncio.run(term_search.enrich_terms_with_search(batch_order, order_cfg))
    ao_queries = [q for q in order_queries if q.startswith("青")]
    assert ao_queries and "AlphaWork" in ao_queries[0] and "BetaWork" not in ao_queries[0]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
