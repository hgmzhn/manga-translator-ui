"""搜索服务共享的异步 HTTP 客户端与瞬时错误重试工具。"""

from __future__ import annotations

import asyncio
import ssl
import threading
import time
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx as _default_httpx

from ..utils.system_proxy import is_system_proxy_enabled, resolve_system_proxy_url
from . import SearchProviderError

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
# 按事件循环复用真实 httpx.AsyncClient 连接池，避免跨 loop 复用已关闭连接。
_LOOP_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, str], Any]
] = weakref.WeakKeyDictionary()
_PROXY_CACHE_LOCK = threading.Lock()
_PROXY_CACHE: dict[tuple[str, str, bool], tuple[float, str | None]] = {}
_PROXY_CACHE_TTL_S = 15.0
_UNSET = object()
_SSL_CTX_LOCK = threading.Lock()
_SSL_CONTEXT: Any = _UNSET


def _build_default_ssl_context() -> ssl.SSLContext | None:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return None


def _get_cached_ssl_context() -> ssl.SSLContext | None:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not _UNSET:
        return _SSL_CONTEXT
    with _SSL_CTX_LOCK:
        if _SSL_CONTEXT is _UNSET:
            _SSL_CONTEXT = _build_default_ssl_context()
        return _SSL_CONTEXT


async def _get_ssl_context_async() -> ssl.SSLContext | None:
    """在后台线程一次性构建共享 SSLContext，避免新建多个 AsyncClient 时重复阻塞事件循环。"""
    if _SSL_CONTEXT is not _UNSET:
        return _SSL_CONTEXT
    return await asyncio.to_thread(_get_cached_ssl_context)


def _resolve_proxy_with_cache(url: str) -> str | None:
    enabled = is_system_proxy_enabled()
    if not enabled:
        return None
    parsed = urlsplit(str(url or ""))
    cache_key = (parsed.scheme.lower(), parsed.netloc.lower(), enabled)
    now = time.monotonic()
    with _PROXY_CACHE_LOCK:
        cached = _PROXY_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _PROXY_CACHE_TTL_S:
            return cached[1]
        result = resolve_system_proxy_url(url)
        _PROXY_CACHE[cache_key] = (time.monotonic(), result)
        return result


async def _resolve_proxy_async(url: str) -> str | None:
    # 若测试替换了 resolve_system_proxy_url，绕过缓存保持每次调用可见性；真实 Qt 查询放到线程避免 WPAD 阻塞事件循环
    if getattr(resolve_system_proxy_url, "__module__", "") != "manga_translator.utils.system_proxy":
        return resolve_system_proxy_url(url)
    if not is_system_proxy_enabled():
        return None
    return await asyncio.to_thread(_resolve_proxy_with_cache, url)


def _is_real_httpx_client_cls(client_cls: Any) -> bool:
    return getattr(client_cls, "__module__", "").startswith("httpx")


def _build_request_timeout(httpx_mod: Any, timeout: float) -> Any:
    """建连阶段采用快速超时（<=6s）以便混合级联及时切换引擎，正文读取保留完整超时。"""
    timeout_cls = getattr(httpx_mod, "Timeout", None)
    if callable(timeout_cls) and _is_real_httpx_client_cls(getattr(httpx_mod, "AsyncClient", None)):
        return timeout_cls(timeout, connect=min(float(timeout), 6.0))
    return timeout


def _get_pooled_client(
    httpx_mod: Any,
    loop: asyncio.AbstractEventLoop,
    pool_key_base: str,
    proxy_url: str | None,
    timeout: Any,
    ssl_ctx: Any = None,
) -> Any:
    pool = _LOOP_CLIENTS.setdefault(loop, {})
    key = (pool_key_base, proxy_url or "")
    client = pool.get(key)
    if client is not None and not getattr(client, "is_closed", False):
        return client
    client_kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": False}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
    if ssl_ctx is not None:
        client_kwargs["verify"] = ssl_ctx
    client = httpx_mod.AsyncClient(**client_kwargs)
    pool[key] = client
    return client


def _drop_pooled_client(
    loop: asyncio.AbstractEventLoop,
    pool_key_base: str,
    proxy_url: str | None,
) -> Any | None:
    pool = _LOOP_CLIENTS.get(loop)
    if not pool:
        return None
    return pool.pop((pool_key_base, proxy_url or ""), None)


async def _send_once(
    httpx_mod: Any,
    method: str,
    url: str,
    *,
    pool_key_base: str,
    json_payload: dict[str, Any] | None,
    params: dict[str, Any] | None,
    headers: dict[str, str] | None,
    timeout: float,
    proxy_url: str | None,
) -> Any:
    req_timeout = _build_request_timeout(httpx_mod, timeout)
    client_kwargs: dict[str, Any] = {"timeout": req_timeout, "trust_env": False}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    req_kwargs: dict[str, Any] = {}
    if json_payload is not None:
        req_kwargs["json"] = json_payload
    if params is not None:
        req_kwargs["params"] = params
    if headers is not None:
        req_kwargs["headers"] = headers

    method_upper = method.upper()
    if _is_real_httpx_client_cls(httpx_mod.AsyncClient):
        loop = asyncio.get_running_loop()
        ssl_ctx = await _get_ssl_context_async()
        client = _get_pooled_client(
            httpx_mod, loop, pool_key_base, proxy_url, req_timeout, ssl_ctx=ssl_ctx
        )
        if method_upper == "GET":
            return await client.get(url, timeout=req_timeout, **req_kwargs)
        return await client.post(url, timeout=req_timeout, **req_kwargs)

    async with httpx_mod.AsyncClient(**client_kwargs) as client:
        if method_upper == "GET":
            return await client.get(url, **req_kwargs)
        return await client.post(url, **req_kwargs)


async def request_json(
    method: str,
    url: str,
    *,
    provider_label: str,
    timeout: float,
    pool_key_base: str = "",
    json_payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    httpx_module: Any = None,
) -> dict[str, Any]:
    """执行带连接池复用和瞬时错误轻重试的 JSON HTTP 请求。"""
    httpx_mod = httpx_module or _default_httpx
    # 只使用应用内解析出的系统代理，避免继承格式不规范的环境变量代理配置。
    proxy_url = await _resolve_proxy_async(url)
    base_key = pool_key_base or url

    response = None
    for attempt in range(2):
        try:
            response = await _send_once(
                httpx_mod,
                method,
                url,
                pool_key_base=base_key,
                json_payload=json_payload,
                params=params,
                headers=headers,
                timeout=timeout,
                proxy_url=proxy_url,
            )
        except (httpx_mod.ConnectError, httpx_mod.RemoteProtocolError) as exc:
            if _is_real_httpx_client_cls(httpx_mod.AsyncClient):
                stale = _drop_pooled_client(
                    asyncio.get_running_loop(), base_key, proxy_url
                )
                if stale is not None:
                    try:
                        await stale.aclose()
                    except Exception:
                        pass
            if attempt == 0:
                await asyncio.sleep(0.25)
                continue
            detail = str(exc).strip() or type(exc).__name__
            raise SearchProviderError(
                f"{provider_label} request failed: {detail}"
            ) from exc
        except (httpx_mod.HTTPError, httpx_mod.InvalidURL) as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise SearchProviderError(
                f"{provider_label} request failed: {detail}"
            ) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES and attempt == 0:
            await asyncio.sleep(0.4)
            continue
        break

    if response is None:
        raise SearchProviderError(f"{provider_label} request failed: empty response")

    if response.status_code != 200:
        raise SearchProviderError(
            f"{provider_label} returned HTTP {response.status_code}: {response.text[:200]}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise SearchProviderError(
            f"{provider_label} returned non-JSON response"
        ) from exc
    if not isinstance(data, dict):
        raise SearchProviderError(
            f"{provider_label} returned non-object JSON response"
        )
    return data
