"""Tavily 搜索服务实现。"""

from __future__ import annotations

import httpx

from . import DEFAULT_SEARCH_TYPE, SearchProviderBase, SearchProviderError, SearchResult
from ._http import request_json

DEFAULT_TAVILY_API_BASE = "https://api.tavily.com"
_CONTENT_MAX_CHARS = 800


def _map_search_depth(search_type: str | None) -> str:
    normalized = str(search_type or "").strip().lower()
    if normalized in {"deep", "deep-lite", "deep-reasoning", "advanced"}:
        return "advanced"
    return "basic"


class TavilySearchProvider(SearchProviderBase):
    name = "tavily"
    display_name = "Tavily"
    default_api_base = DEFAULT_TAVILY_API_BASE
    api_key_env = "TAVILY_API_KEY"
    api_base_env = "TAVILY_API_BASE"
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
        del objective  # Tavily /search 暂不使用独立 objective 字段
        query = (query or "").strip()
        if not query:
            return []
        self._require_configured()

        url = f"{self._api_base}/search"
        payload = {
            "api_key": self._api_key,
            "query": query,
            "max_results": max(1, int(num_results)),
            "search_depth": _map_search_depth(search_type),
            "include_answer": False,
            "include_raw_content": False,
        }
        headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {self._api_key}",
        }

        data = await request_json(
            "POST",
            url,
            provider_label="Tavily",
            timeout=timeout,
            pool_key_base=self._api_base,
            json_payload=payload,
            headers=headers,
            httpx_module=httpx,
        )

        raw_results = data.get("results")
        if raw_results is None:
            raw_results = []
        elif not isinstance(raw_results, list):
            raise SearchProviderError("Tavily returned invalid results format")

        results: list[SearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            result_url = str(item.get("url") or "").strip()
            raw_text = str(item.get("content") or item.get("snippet") or "").strip()
            snippet = raw_text[:_CONTENT_MAX_CHARS].strip()
            if not (title or result_url or snippet):
                continue
            results.append(SearchResult(title=title, url=result_url, snippet=snippet))
        return results
