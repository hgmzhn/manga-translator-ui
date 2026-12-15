"""Serper (Google Search) 搜索服务实现。"""

from __future__ import annotations

import re

import httpx

from . import DEFAULT_SEARCH_TYPE, SearchProviderBase, SearchProviderError, SearchResult
from ._http import request_json

DEFAULT_SERPER_API_BASE = "https://google.serper.dev"
_JAPANESE_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_SNIPPET_MAX_CHARS = 800


class SerperSearchProvider(SearchProviderBase):
    name = "serper"
    display_name = "Serper (Google)"
    default_api_base = DEFAULT_SERPER_API_BASE
    api_key_env = "SERPER_API_KEY"
    api_base_env = "SERPER_API_BASE"
    requires_api_key = True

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
        self._require_configured()

        url = f"{self._api_base}/search"
        payload: dict = {
            "q": query,
            "num": max(1, int(num_results)),
        }
        if _JAPANESE_KANA_RE.search(query):
            payload["gl"] = "jp"
            payload["hl"] = "ja"

        headers = {
            "x-api-key": self._api_key,
            "content-type": "application/json",
        }

        data = await request_json(
            "POST",
            url,
            provider_label="Serper",
            timeout=timeout,
            pool_key_base=self._api_base,
            json_payload=payload,
            headers=headers,
            httpx_module=httpx,
        )

        results: list[SearchResult] = []
        max_items = max(1, int(num_results))

        kg = data.get("knowledgeGraph")
        if isinstance(kg, dict):
            kg_title = str(kg.get("title") or "").strip()
            kg_type = str(kg.get("type") or "").strip()
            kg_desc = str(kg.get("description") or "").strip()
            kg_url = str(kg.get("descriptionLink") or kg.get("website") or "").strip()
            parts = [p for p in (kg_title, f"({kg_type})" if kg_type else "", kg_desc) if p]
            kg_snippet = " ".join(parts)[:_SNIPPET_MAX_CHARS].strip()
            if kg_snippet:
                results.append(
                    SearchResult(title=kg_title, url=kg_url, snippet=kg_snippet)
                )

        raw_organic = data.get("organic")
        if raw_organic is None:
            raw_organic = []
        elif not isinstance(raw_organic, list):
            raise SearchProviderError("Serper returned invalid organic format")

        for item in raw_organic:
            if len(results) >= max_items:
                break
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            result_url = str(item.get("link") or item.get("url") or "").strip()
            snippet = str(item.get("snippet") or "").strip()[:_SNIPPET_MAX_CHARS]
            if not (title or result_url or snippet):
                continue
            results.append(SearchResult(title=title, url=result_url, snippet=snippet))
        return results[:max_items]
