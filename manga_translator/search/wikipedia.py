"""Wikipedia (MediaWiki API) 免密钥搜索服务实现。"""

from __future__ import annotations

import os
import re

import httpx

from . import (
    DEFAULT_SEARCH_TYPE,
    SearchProviderBase,
    SearchProviderError,
    SearchResult,
    hash_api_base_for_cache,
)
from ._http import request_json

DEFAULT_WIKIPEDIA_API_BASE = "https://ja.wikipedia.org"
_EXTRACT_MAX_CHARS = 800
_JAPANESE_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _resolve_default_wiki_base(query: str) -> str:
    if _JAPANESE_KANA_RE.search(query):
        return "https://ja.wikipedia.org"
    if _CJK_RE.search(query):
        return "https://zh.wikipedia.org"
    return "https://en.wikipedia.org"


class WikipediaSearchProvider(SearchProviderBase):
    name = "wikipedia"
    display_name = "Wikipedia"
    default_api_base = DEFAULT_WIKIPEDIA_API_BASE
    api_key_env = ""
    api_base_env = "WIKIPEDIA_API_BASE"
    requires_api_key = False

    def __init__(self, api_key: str | None = None, api_base: str | None = None):
        super().__init__(api_key=api_key, api_base=api_base)
        explicit_source = (
            api_base if api_base is not None else os.getenv(self.api_base_env, "")
        )
        self._explicit_api_base = bool(str(explicit_source or "").strip())

    def cache_identity(self) -> str:
        base_hash = hash_api_base_for_cache(self._api_base or self.default_api_base or "")
        if self._explicit_api_base and base_hash:
            return f"{self.name}@explicit:{base_hash}"
        return f"{self.name}@auto"

    async def search(
        self,
        query: str,
        *,
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
    ) -> list[SearchResult]:
        del search_type, objective
        query = (query or "").strip()
        if not query:
            return []

        base = self._api_base if self._explicit_api_base else _resolve_default_wiki_base(query)
        endpoint = f"{base.rstrip('/')}/w/api.php"
        limit = max(1, min(int(num_results), 10))
        params = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "generator": "search",
            "gsrsearch": query,
            "gsrlimit": str(limit),
            "prop": "extracts|info",
            "inprop": "url",
            "exintro": "1",
            "explaintext": "1",
            "exchars": str(_EXTRACT_MAX_CHARS),
        }
        headers = {
            "User-Agent": "MangaTranslatorUI/3.0 (https://github.com/hgmzhn/manga-translator-ui; manga-translator-term-search)",
            "Api-User-Agent": "MangaTranslatorUI/3.0 (https://github.com/hgmzhn/manga-translator-ui)",
            "Accept": "application/json",
        }

        data = await request_json(
            "GET",
            endpoint,
            provider_label="Wikipedia",
            timeout=timeout,
            pool_key_base=base.rstrip("/"),
            params=params,
            headers=headers,
            httpx_module=httpx,
        )

        api_error = data.get("error")
        if api_error:
            detail = (
                api_error.get("info") or api_error.get("code") or str(api_error)
                if isinstance(api_error, dict)
                else str(api_error)
            )
            raise SearchProviderError(f"Wikipedia API error: {detail}")

        query_obj = data.get("query")
        if query_obj is None:
            raw_pages = []
        elif not isinstance(query_obj, dict):
            raise SearchProviderError("Wikipedia returned invalid query payload")
        else:
            raw_pages = query_obj.get("pages")

        if raw_pages is None:
            pages = []
        elif isinstance(raw_pages, dict):
            pages = list(raw_pages.values())
        elif isinstance(raw_pages, list):
            pages = raw_pages
        else:
            raise SearchProviderError("Wikipedia returned invalid pages payload")

        def _page_sort_key(item: dict) -> tuple[int, int]:
            idx = item.get("index")
            if isinstance(idx, int) and not isinstance(idx, bool):
                return (0, idx)
            if isinstance(idx, str):
                text = idx.strip()
                if re.fullmatch(r"[+-]?[0-9]+", text):
                    try:
                        return (0, int(text, 10))
                    except ValueError:
                        pass
            return (1, 9999)

        pages = sorted(
            (p for p in pages if isinstance(p, dict)),
            key=_page_sort_key,
        )

        results: list[SearchResult] = []
        for page in pages[:limit]:
            title = str(page.get("title") or "").strip()
            result_url = str(page.get("fullurl") or page.get("canonicalurl") or "").strip()
            snippet = str(page.get("extract") or "").strip()[:_EXTRACT_MAX_CHARS]
            if not (title or result_url or snippet):
                continue
            results.append(SearchResult(title=title, url=result_url, snippet=snippet))
        return results
