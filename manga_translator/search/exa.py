"""Exa 搜索服务实现。"""

from __future__ import annotations

import httpx

from . import (
    DEFAULT_SEARCH_TYPE,
    SEARCH_TYPES,
    SearchProviderBase,
    SearchProviderError,
    SearchResult,
)
from ._http import request_json

DEFAULT_EXA_API_BASE = "https://api.exa.ai"
_TEXT_MAX_CHARS = 800


def _normalize_search_type(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in SEARCH_TYPES else DEFAULT_SEARCH_TYPE


class ExaSearchProvider(SearchProviderBase):
    name = "exa"
    display_name = "Exa"
    default_api_base = DEFAULT_EXA_API_BASE
    api_key_env = "EXA_API_KEY"
    api_base_env = "EXA_API_BASE"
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
        query = (query or "").strip()
        if not query:
            return []
        self._require_configured()

        url = f"{self._api_base}/search"
        # 抓取足够多的正文前段以越过网页顶部导航栏/目录，再交由摘要层清洗提炼。
        payload: dict = {
            "query": query,
            "numResults": max(1, int(num_results)),
            "type": _normalize_search_type(search_type),
            "contents": {
                "text": {"maxCharacters": _TEXT_MAX_CHARS},
            },
        }
        objective = str(objective or "").strip()
        if objective:
            payload["objective"] = objective
        headers = {"x-api-key": self._api_key, "content-type": "application/json"}

        data = await request_json(
            "POST",
            url,
            provider_label="Exa",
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
            raise SearchProviderError("Exa returned invalid results format")

        results: list[SearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            result_url = str(item.get("url") or "").strip()
            snippet = str(item.get("text") or "").strip()
            if not (title or result_url or snippet):
                continue
            results.append(SearchResult(title=title, url=result_url, snippet=snippet))
        return results
