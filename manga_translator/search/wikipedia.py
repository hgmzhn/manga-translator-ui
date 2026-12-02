"""Wikipedia (MediaWiki API) 免密钥搜索服务实现。"""

from __future__ import annotations

import os
import re

import httpx

from . import DEFAULT_SEARCH_TYPE, SearchProviderBase, SearchResult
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
        self._explicit_api_base = bool(
            (api_base or "").strip() or os.getenv(self.api_base_env, "").strip()
        )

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

        pages = (data.get("query") or {}).get("pages") or []
        if isinstance(pages, dict):
            pages = list(pages.values())
        if isinstance(pages, list):
            pages = sorted(
                (p for p in pages if isinstance(p, dict)),
                key=lambda item: item.get("index", 9999),
            )
        else:
            pages = []

        results: list[SearchResult] = []
        for page in pages[:limit]:
            title = str(page.get("title") or "").strip()
            result_url = str(page.get("fullurl") or page.get("canonicalurl") or "").strip()
            snippet = str(page.get("extract") or "").strip()[:_EXTRACT_MAX_CHARS]
            if not (title or result_url or snippet):
                continue
            results.append(SearchResult(title=title, url=result_url, snippet=snippet))
        return results
