"""可插拔联网搜索服务，用于术语检索。

内置 Exa、Tavily、Serper (Google)、Wikipedia；
新增服务时实现 SearchProvider 协议/SearchProviderBase 并调用 register_search_provider 注册。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)


DEFAULT_SEARCH_TYPE = "auto"
DEFAULT_SEARCH_PROVIDER = "hybrid_parallel"
SEARCH_TYPES = ("auto", "lite", "deep-lite", "deep", "deep-reasoning")


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


class SearchProviderError(RuntimeError):
    """搜索服务调用失败（网络错误、鉴权失败、响应格式异常等）。"""


class SearchProvider(Protocol):
    name: str

    def is_configured(self) -> bool: ...

    async def search(
        self,
        query: str,
        *,
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
    ) -> list[SearchResult]: ...


class SearchProviderBase:
    """内置与扩展搜索服务的共享配置基类。"""

    name: str = ""
    display_name: str = ""
    default_api_base: str = ""
    api_key_env: str = ""
    api_base_env: str = ""
    requires_api_key: bool = True

    def __init__(self, api_key: str | None = None, api_base: str | None = None):
        explicit_base = api_base is not None and bool(str(api_base).strip())
        if api_key is not None:
            raw_key = api_key
        elif self.requires_api_key and explicit_base:
            # 仅覆盖自定义 api_base 而未显式传入 api_key 时，禁止读取环境变量密钥外发
            raw_key = ""
        else:
            raw_key = os.getenv(self.api_key_env, "") if self.api_key_env else ""
        raw_base = api_base if api_base is not None else (os.getenv(self.api_base_env, "") if self.api_base_env else "")
        self._api_key = str(raw_key or "").strip()
        self._api_base = (str(raw_base or "").strip() or self.default_api_base).rstrip("/")

    def is_configured(self) -> bool:
        return (not self.requires_api_key) or bool(self._api_key)

    def _require_configured(self) -> None:
        if self.requires_api_key and not self._api_key:
            env_name = self.api_key_env or f"{self.name.upper()}_API_KEY"
            raise SearchProviderError(f"{env_name} is not configured")

    def cache_identity(self) -> str:
        """返回用于缓存分桶的脱敏端点标识，不包含任何明文 URL 或密钥。"""
        p_name = str(getattr(self, "name", "") or "").strip().lower()
        base_hash = hash_api_base_for_cache(getattr(self, "_api_base", "") or self.default_api_base or "")
        return f"{p_name}@{base_hash}" if base_hash else p_name


@dataclass(frozen=True)
class SearchProviderSpec:
    """单个搜索服务的声明式元数据与工厂定义。"""

    name: str
    display_name: str
    default_api_base: str = ""
    api_key_env: str = ""
    api_base_env: str = ""
    env_prefix: str = ""
    requires_api_key: bool = True
    supports_search_type: bool = False
    supports_objective: bool = False
    query_style: str = "semantic"
    is_hybrid: bool = False
    module_path: str = ""
    class_name: str = ""
    factory: Callable[..., SearchProvider] | None = None


_HYBRID_BACKEND_ORDER = ("wikipedia", "serper", "tavily", "exa")
_LEXICAL_HINT_LIMIT = 2
_GENERIC_CATEGORY_HINT_TOKENS = frozenset(
    {
        "キャラクター", "人物", "地名", "舞台", "場所",
        "会社", "ブランド", "バンド", "ゲーム", "ソフト", "作品",
        "技", "スキル", "魔法", "能力", "妖怪", "伝説", "生物",
    }
)


def adapt_query_for_provider(
    provider_name: str,
    *,
    original: str,
    category: str = "",
    base_query: str = "",
    context_anchors: Sequence[str] = (),
    search_hint: str = "",
    allow_context_injection: bool = True,
) -> str:
    """按引擎类型生成最适配的异构检索词（同时尊重外层的降级/裸词回退意图）。"""
    orig = re.sub(r"\s+", " ", str(original or "")).strip()
    base_clean = re.sub(r"\s+", " ", str(base_query or "")).strip()
    if not orig:
        return base_clean

    spec = get_search_provider_spec(provider_name)
    style = spec.query_style if spec is not None else "semantic"

    # 若外层已明确切回纯裸词兜底，所有引擎保持裸词，不得重塞曾失败的锚点或提示
    if base_clean and base_clean.casefold() == orig.casefold():
        return orig

    anchors = [
        re.sub(r"\s+", " ", str(a or "")).strip()
        for a in context_anchors
        if str(a or "").strip() and str(a or "").strip().casefold() != orig.casefold()
    ]
    hint_clean = re.sub(r"\s+", " ", str(search_hint or "")).strip()

    tail_tokens: list[str] = []
    if base_clean and base_clean.casefold() != orig.casefold():
        raw_tail = (
            base_clean[len(orig) :].strip()
            if base_clean.casefold().startswith(orig.casefold())
            else base_clean.replace(orig, "", 1).strip()
        )
        tail_tokens = [tok for tok in raw_tail.split() if tok]

    # 判断 base_query 是否为外层指定的回退查询（或明确禁止重注入失败的主查询上下文）
    is_pure_category_base = bool(tail_tokens) and all(
        tok in _GENERIC_CATEGORY_HINT_TOKENS for tok in tail_tokens
    )
    hint_head = hint_clean.split()[0].casefold() if hint_clean else ""
    base_cf = base_clean.casefold()
    has_primary_anchor = bool(anchors and anchors[0].casefold() in base_cf)
    has_hint_head = bool(hint_head and hint_head in base_cf)
    is_explicit_fallback = bool(
        tail_tokens
        and (
            not allow_context_injection
            or (
                not is_pure_category_base
                and (anchors or hint_clean)
                and not has_primary_anchor
                and not has_hint_head
            )
        )
    )

    if style == "encyclopedia":
        if is_explicit_fallback:
            return f"{orig} {tail_tokens[0]}".strip()
        # MediaWiki 搜索对多个近义词并列非常敏感，保留主词 + 最多 1 个精准作品锚点效果最佳
        if anchors:
            return f"{orig} {anchors[0]}".strip()
        if hint_clean:
            hint_head_pair = " ".join(hint_clean.split()[:2])
            return f"{orig} {hint_head_pair}".strip()
        return orig

    if style == "lexical":
        parts = [orig]
        if is_explicit_fallback:
            parts.extend(tail_tokens[:_LEXICAL_HINT_LIMIT])
        elif anchors and hint_clean:
            parts.append(anchors[0])
            for tok in hint_clean.split()[:2]:
                if tok.casefold() != anchors[0].casefold() and tok.casefold() != orig.casefold():
                    parts.append(tok)
                    break
        elif anchors:
            parts.append(anchors[0])
        elif hint_clean:
            parts.extend(hint_clean.split()[:3])
        elif tail_tokens:
            parts.extend(tail_tokens[:_LEXICAL_HINT_LIMIT])
        return " ".join(dict.fromkeys(p for p in parts if p))

    return base_clean or orig


def _normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw.casefold()
    host = (parsed.netloc or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.casefold().startswith("utm_")
        and k.casefold() not in {"spm", "ref", "fbclid", "gclid"}
    ]
    clean_query = urlencode(sorted(query_pairs))
    scheme = "https" if parsed.scheme.casefold() in {"http", "https", ""} else parsed.scheme.casefold()
    return urlunsplit((scheme, host, path, clean_query, ""))


def _canonicalize_api_base(raw_base: Any) -> str:
    raw = str(raw_base or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    if parsed.scheme and parsed.netloc:
        try:
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            hostname = None
            port = None
        if hostname:
            host_norm = f"[{hostname.casefold()}]" if ":" in hostname else hostname.casefold()
            if port is not None:
                host_norm = f"{host_norm}:{port}"
            if "@" in parsed.netloc:
                userinfo, _, _ = parsed.netloc.rpartition("@")
                norm_netloc = f"{userinfo}@{host_norm}"
            else:
                norm_netloc = host_norm
        else:
            norm_netloc = parsed.netloc
        return urlunsplit(
            (
                parsed.scheme.casefold(),
                norm_netloc,
                (parsed.path or "").rstrip("/"),
                parsed.query,
                "",
            )
        ).rstrip("/")
    return raw


def hash_api_base_for_cache(raw_base: Any) -> str:
    """对规范化后的端点地址生成不可逆摘要，避免将 URL 中的用户名/密码/查询令牌写入持久缓存。"""
    canonical = _canonicalize_api_base(raw_base)
    if not canonical:
        return ""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def get_provider_cache_identity(provider: Any, *, fallback_name: str = "") -> str:
    """提取不包含任何凭据或明文 URL 参数的搜索配置身份，区分端点和混合成员。"""
    if provider is None:
        return (fallback_name or "").strip().lower()
    custom_fn = getattr(provider, "cache_identity", None)
    if callable(custom_fn):
        ident = str(custom_fn() or "").strip()
        if ident:
            return ident
    p_name = str(getattr(provider, "name", "") or fallback_name or "").strip().lower()
    raw_base = (
        getattr(provider, "_api_base", None)
        or getattr(provider, "api_base", None)
        or getattr(provider, "base_url", None)
        or ""
    )
    base_hash = hash_api_base_for_cache(raw_base)
    if base_hash and p_name:
        return f"{p_name}@{base_hash}"
    return base_hash or p_name


def _find_runtime_override(
    runtime_overrides: Mapping[str, Mapping[str, str]] | None,
    *candidate_keys: str,
) -> Mapping[str, str]:
    if not isinstance(runtime_overrides, Mapping):
        return {}
    normalized = [str(k or "").strip().lower() for k in candidate_keys if str(k or "").strip()]
    for key in normalized:
        match = runtime_overrides.get(key)
        if isinstance(match, Mapping):
            return match
    if normalized:
        candidate_set = set(normalized)
        for raw_key, match in runtime_overrides.items():
            if str(raw_key or "").strip().lower() in candidate_set and isinstance(match, Mapping):
                return match
    return {}


def _instantiate_spec_with_policy(
    spec: SearchProviderSpec,
    *,
    registry_key: str = "",
    api_key: str | None = None,
    api_base: str | None = None,
    allow_server_env_keys: bool = True,
    runtime_overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> SearchProvider:
    if spec.is_hybrid:
        if spec.factory is not None:
            return spec.factory(
                allow_server_env_keys=allow_server_env_keys,
                runtime_overrides=runtime_overrides,
            )
        module = importlib.import_module(spec.module_path)
        cls = getattr(module, spec.class_name)
        return cls(
            allow_server_env_keys=allow_server_env_keys,
            runtime_overrides=runtime_overrides,
        )

    override = _find_runtime_override(runtime_overrides, registry_key, spec.name)
    override_key = str(override.get("api_key") or "").strip() if isinstance(override, Mapping) else ""
    override_base = str(override.get("api_base") or "").strip() if isinstance(override, Mapping) else ""

    eff_base = api_base
    if eff_base is None:
        if override_base:
            eff_base = override_base
        elif not allow_server_env_keys:
            eff_base = ""

    # 防范服务器搜索密钥外泄：若请求仅覆盖 api_base 但未同时提供自己的 api_key，
    # 严禁回落读取服务器环境变量里的密钥。
    custom_base_without_key = bool(override_base and not override_key) or (
        api_base is not None
        and bool(str(api_base).strip())
        and api_key is None
    )

    eff_key = api_key
    if eff_key is None and spec.requires_api_key:
        if override_key:
            eff_key = override_key
        elif not allow_server_env_keys or custom_base_without_key:
            if custom_base_without_key:
                logger.warning(
                    "Refusing server API key fallback for search provider '%s' because api_base was overridden without a matching api_key.",
                    spec.name or registry_key,
                )
            # 传入空串明确阻止回落读取服务器环境变量中的搜索密钥
            eff_key = ""

    return _instantiate_spec(spec, api_key=eff_key, api_base=eff_base)


def _resolve_hybrid_backends(
    *,
    allow_server_env_keys: bool = True,
    runtime_overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> list[tuple[str, SearchProvider]]:
    _ensure_builtin_providers()
    backends: list[tuple[str, SearchProvider]] = []
    seen_keys: set[str] = set()
    ordered_entries: list[tuple[str, SearchProviderSpec]] = []

    for backend_name in _HYBRID_BACKEND_ORDER:
        spec = _PROVIDER_REGISTRY.get(backend_name)
        if spec is not None and not spec.is_hybrid and backend_name not in seen_keys:
            seen_keys.add(backend_name)
            ordered_entries.append((backend_name, spec))

    for reg_key, spec in _PROVIDER_REGISTRY.items():
        if spec.is_hybrid or reg_key in seen_keys:
            continue
        seen_keys.add(reg_key)
        ordered_entries.append((reg_key, spec))

    for reg_key, spec in ordered_entries:
        try:
            instance = _instantiate_spec_with_policy(
                spec,
                registry_key=reg_key,
                allow_server_env_keys=allow_server_env_keys,
                runtime_overrides=runtime_overrides,
            )
        except Exception:
            continue
        if instance.is_configured():
            backends.append((reg_key, instance))
    return backends


class _HybridBaseProvider:
    """多搜索源混合编排基类，提供异构 Query 适配与 RRF 跨源融合排序。"""

    name: str = ""
    mode: str = "cascade"
    cascade_accept_score: int = 60

    def __init__(
        self,
        providers: Sequence[tuple[str, SearchProvider]] | None = None,
        *,
        allow_server_env_keys: bool = True,
        runtime_overrides: Mapping[str, Mapping[str, str]] | None = None,
    ):
        self._explicit_providers = list(providers) if providers is not None else None
        self._allow_server_env_keys = bool(allow_server_env_keys)
        self._runtime_overrides = runtime_overrides

    def _active_backends(self) -> list[tuple[str, SearchProvider]]:
        if self._explicit_providers is not None:
            return [(name, p) for name, p in self._explicit_providers if p is not None and p.is_configured()]
        return _resolve_hybrid_backends(
            allow_server_env_keys=self._allow_server_env_keys,
            runtime_overrides=self._runtime_overrides,
        )

    def is_configured(self) -> bool:
        return bool(self._active_backends())

    def cache_identity(self) -> str:
        """返回反映当前启用成员及各成员端点的混合搜索配置身份（不含任何密钥）。"""
        p_name = str(getattr(self, "name", "") or "").strip().lower()
        mode = str(getattr(self, "mode", "") or "").strip().lower()
        backends = [
            get_provider_cache_identity(
                backend_prov,
                fallback_name=str(backend_name or "").strip().lower(),
            )
            for backend_name, backend_prov in self._active_backends()
        ]
        return json.dumps(
            {
                "provider": p_name,
                "mode": mode,
                "backends": backends,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    async def _query_backend(
        self,
        backend_name: str,
        provider: SearchProvider,
        *,
        query: str,
        original: str,
        category: str,
        context_terms: Sequence[str],
        search_hint: str,
        num_results: int,
        timeout: float,
        search_type: str,
        objective: str | None,
        allow_context_injection: bool = True,
    ) -> list[SearchResult]:
        adapted_query = adapt_query_for_provider(
            backend_name,
            original=original or query,
            category=category,
            base_query=query,
            context_anchors=context_terms,
            search_hint=search_hint,
            allow_context_injection=allow_context_injection,
        )
        spec = get_search_provider_spec(backend_name)
        effective_objective = objective if (spec is None or spec.supports_objective) else None
        return await asyncio.wait_for(
            provider.search(
                adapted_query,
                num_results=num_results,
                timeout=timeout,
                search_type=search_type,
                objective=effective_objective,
            ),
            timeout=timeout + 2,
        )

    async def search_hybrid_ranked(
        self,
        query: str,
        *,
        original: str = "",
        category: str = "",
        context_terms: Sequence[str] = (),
        search_hint: str = "",
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
        allow_context_injection: bool = True,
    ) -> list[tuple[int, SearchResult, str]]:
        backends = self._active_backends()
        if not backends:
            return []

        term = (original or query).strip()
        if self.mode == "parallel":
            tasks = [
                self._query_backend(
                    b_name,
                    b_prov,
                    query=query,
                    original=term,
                    category=category,
                    context_terms=context_terms,
                    search_hint=search_hint,
                    num_results=num_results,
                    timeout=timeout,
                    search_type=search_type,
                    objective=objective,
                    allow_context_injection=allow_context_injection,
                )
                for b_name, b_prov in backends
            ]
            raw_batches = await asyncio.gather(*tasks, return_exceptions=True)
            collected: list[tuple[str, list[SearchResult]]] = []
            last_error: Exception | None = None
            for (b_name, _), outcome in zip(backends, raw_batches):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                if isinstance(outcome, Exception):
                    last_error = outcome
                    continue
                if outcome:
                    collected.append((b_name, list(outcome)))
            if not collected:
                if last_error is not None:
                    raise last_error
                return []
            fused = fuse_and_rank_search_results(
                collected,
                term=term,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
            )
            if fused:
                return fused
            return rank_term_search_results(
                collected[0][1],
                term=term,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
            )

        # 质量门控级联：低成本百科源先行探测，未达置信门槛（或只返回噪声）再递进商业源并入 RRF 融合池
        collected = []
        last_error = None
        min_accept = max(self.cascade_accept_score, 68 if (context_terms or search_hint) else self.cascade_accept_score)
        for b_name, b_prov in backends:
            try:
                batch = await self._query_backend(
                    b_name,
                    b_prov,
                    query=query,
                    original=term,
                    category=category,
                    context_terms=context_terms,
                    search_hint=search_hint,
                    num_results=num_results,
                    timeout=timeout,
                    search_type=search_type,
                    objective=objective,
                    allow_context_injection=allow_context_injection,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                continue

            if not batch:
                continue
            collected.append((b_name, list(batch)))
            current_ranked = rank_term_search_results(
                batch,
                term=term,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
            )
            top_score = current_ranked[0][0] if current_ranked else 0
            # 当上下文锚点已知且仅靠百科首查尚未命中锚点时，或首位仅命中法律条款/二创商店壳页，强制级联升级
            top_text = current_ranked[0][2] if current_ranked else ""
            has_boilerplate_top = bool(
                top_text and any(sig.casefold() in top_text.casefold() for sig in _BOILERPLATE_PAGE_SIGNALS)
            )
            needs_anchor_upgrade = bool(
                b_name == "wikipedia"
                and context_terms
                and top_text
                and not any(
                    mentions_term(top_text, str(a))
                    for a in context_terms
                    if str(a or "").strip() and str(a).strip() != term
                )
            )
            if top_score >= min_accept and not needs_anchor_upgrade and not has_boilerplate_top:
                break

        if not collected:
            if last_error is not None:
                raise last_error
            return []

        fused = fuse_and_rank_search_results(
            collected,
            term=term,
            category=category,
            context_terms=context_terms,
            search_hint=search_hint,
        )
        if fused:
            return fused
        return rank_term_search_results(
            collected[0][1],
            term=term,
            category=category,
            context_terms=context_terms,
            search_hint=search_hint,
        )

    async def search_hybrid(
        self,
        query: str,
        *,
        original: str = "",
        category: str = "",
        context_terms: Sequence[str] = (),
        search_hint: str = "",
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
        allow_context_injection: bool = True,
    ) -> list[SearchResult]:
        ranked = await self.search_hybrid_ranked(
            query,
            original=original,
            category=category,
            context_terms=context_terms,
            search_hint=search_hint,
            num_results=num_results,
            timeout=timeout,
            search_type=search_type,
            objective=objective,
            allow_context_injection=allow_context_injection,
        )
        return [res for _score, res, _text in ranked]

    async def search(
        self,
        query: str,
        *,
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
    ) -> list[SearchResult]:
        return await self.search_hybrid(
            query,
            num_results=num_results,
            timeout=timeout,
            search_type=search_type,
            objective=objective,
        )


class HybridCascadeSearchProvider(_HybridBaseProvider):
    name = "hybrid_cascade"
    mode = "cascade"


class HybridParallelSearchProvider(_HybridBaseProvider):
    name = "hybrid_parallel"
    mode = "parallel"


class CompositeSearchProvider(_HybridBaseProvider):
    """按优先级串联多个已配置的搜索源；标准 search 保持非空顺序回退，混合模式走质量门控融合。"""

    def __init__(self, providers: Sequence[SearchProvider]):
        named = [
            (str(getattr(p, "name", "") or f"provider_{idx}"), p)
            for idx, p in enumerate(providers)
            if p is not None
        ]
        super().__init__(named)
        self._providers = [p for _, p in named]
        self.mode = "cascade"
        self.name = ",".join(getattr(p, "name", "") for p in self._providers if getattr(p, "name", ""))

    def is_configured(self) -> bool:
        return any(provider.is_configured() for provider in self._providers)

    async def search(
        self,
        query: str,
        *,
        num_results: int = 3,
        timeout: float = 15.0,
        search_type: str = DEFAULT_SEARCH_TYPE,
        objective: str | None = None,
    ) -> list[SearchResult]:
        last_error: Exception | None = None
        configured = [p for p in self._providers if p.is_configured()]
        for provider in configured:
            try:
                results = await provider.search(
                    query,
                    num_results=num_results,
                    timeout=timeout,
                    search_type=search_type,
                    objective=objective,
                )
            except Exception as exc:
                last_error = exc
                continue
            if results:
                return results
        if last_error is not None:
            raise last_error
        return []


_PROVIDER_REGISTRY: dict[str, SearchProviderSpec] = {}
_BUILTINS_LOADED = False


def _ensure_builtin_providers() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    builtins = (
        SearchProviderSpec(
            name="hybrid_parallel",
            display_name="Hybrid (Parallel RRF)",
            requires_api_key=False,
            supports_search_type=True,
            supports_objective=True,
            query_style="semantic",
            is_hybrid=True,
            factory=lambda **kw: HybridParallelSearchProvider(**kw),
        ),
        SearchProviderSpec(
            name="hybrid_cascade",
            display_name="Hybrid (Wiki First)",
            requires_api_key=False,
            supports_search_type=True,
            supports_objective=True,
            query_style="semantic",
            is_hybrid=True,
            factory=lambda **kw: HybridCascadeSearchProvider(**kw),
        ),
        SearchProviderSpec(
            name="wikipedia",
            display_name="Wikipedia",
            default_api_base="https://ja.wikipedia.org",
            api_key_env="",
            api_base_env="WIKIPEDIA_API_BASE",
            env_prefix="",
            requires_api_key=False,
            supports_search_type=False,
            supports_objective=False,
            query_style="encyclopedia",
            module_path="manga_translator.search.wikipedia",
            class_name="WikipediaSearchProvider",
        ),
        SearchProviderSpec(
            name="exa",
            display_name="Exa",
            default_api_base="https://api.exa.ai",
            api_key_env="EXA_API_KEY",
            api_base_env="EXA_API_BASE",
            env_prefix="EXA",
            requires_api_key=True,
            supports_search_type=True,
            supports_objective=True,
            query_style="semantic",
            module_path="manga_translator.search.exa",
            class_name="ExaSearchProvider",
        ),
        SearchProviderSpec(
            name="tavily",
            display_name="Tavily",
            default_api_base="https://api.tavily.com",
            api_key_env="TAVILY_API_KEY",
            api_base_env="TAVILY_API_BASE",
            env_prefix="TAVILY",
            requires_api_key=True,
            supports_search_type=True,
            supports_objective=False,
            query_style="semantic",
            module_path="manga_translator.search.tavily",
            class_name="TavilySearchProvider",
        ),
        SearchProviderSpec(
            name="serper",
            display_name="Serper (Google)",
            default_api_base="https://google.serper.dev",
            api_key_env="SERPER_API_KEY",
            api_base_env="SERPER_API_BASE",
            env_prefix="SERPER",
            requires_api_key=True,
            supports_search_type=False,
            supports_objective=False,
            query_style="lexical",
            module_path="manga_translator.search.serper",
            class_name="SerperSearchProvider",
        ),
    )
    for spec in builtins:
        _PROVIDER_REGISTRY.setdefault(spec.name, spec)


def normalize_term_search_translator_data(data: Any) -> Any:
    """迁移旧配置中的 term_search_provider，确保新默认关闭且默认引擎为 hybrid_parallel。"""
    if not isinstance(data, dict):
        return data

    normalized = dict(data)
    has_provider = "term_search_provider" in normalized
    raw_provider = str(normalized.get("term_search_provider") or "").strip() if has_provider else ""
    if "term_search_enabled" not in normalized and has_provider:
        normalized["term_search_enabled"] = bool(raw_provider)
    if has_provider and not raw_provider:
        normalized["term_search_provider"] = DEFAULT_SEARCH_PROVIDER
    return normalized


def normalize_term_search_app_data(data: Any) -> Any:
    """对完整配置字典中的 translator 小节执行向后兼容归一化。"""
    if not isinstance(data, dict):
        return data
    translator = data.get("translator")
    if not isinstance(translator, dict):
        return data
    migrated_translator = normalize_term_search_translator_data(translator)
    if migrated_translator == translator:
        return data
    updated = dict(data)
    updated["translator"] = migrated_translator
    return updated


def register_search_provider(spec: SearchProviderSpec) -> None:
    """注册或覆盖一个搜索服务规格。"""
    _ensure_builtin_providers()
    normalized = (spec.name or "").strip().lower()
    if not normalized:
        raise ValueError("SearchProviderSpec.name cannot be empty")
    _PROVIDER_REGISTRY[normalized] = spec


def get_search_provider_spec(name: str) -> SearchProviderSpec | None:
    _ensure_builtin_providers()
    normalized = (name or "").strip().lower()
    return _PROVIDER_REGISTRY.get(normalized)


def list_search_provider_specs() -> list[SearchProviderSpec]:
    _ensure_builtin_providers()
    return list(_PROVIDER_REGISTRY.values())


def get_search_provider_env_prefixes() -> tuple[str, ...]:
    _ensure_builtin_providers()
    return tuple(spec.env_prefix for spec in _PROVIDER_REGISTRY.values() if spec.env_prefix)


def get_search_provider_by_env_prefix(prefix: str) -> SearchProviderSpec | None:
    _ensure_builtin_providers()
    normalized = (prefix or "").strip().upper()
    if not normalized:
        return None
    for spec in _PROVIDER_REGISTRY.values():
        if spec.env_prefix.upper() == normalized:
            return spec
    return None


def _instantiate_spec(
    spec: SearchProviderSpec,
    *,
    api_key: str | None = None,
    api_base: str | None = None,
) -> SearchProvider:
    if spec.factory is not None:
        if api_key is not None or api_base is not None:
            return spec.factory(api_key=api_key, api_base=api_base)
        return spec.factory()
    module = importlib.import_module(spec.module_path)
    cls = getattr(module, spec.class_name)
    if api_key is not None or api_base is not None:
        return cls(api_key=api_key, api_base=api_base)
    return cls()


def get_search_provider(
    name: str,
    *,
    api_key: str | None = None,
    api_base: str | None = None,
    allow_server_env_keys: bool = True,
    runtime_overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> SearchProvider | None:
    _ensure_builtin_providers()
    raw = (name or "").strip().lower()
    if not raw:
        return None
    if "," in raw:
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        matched_entries: list[tuple[str, SearchProviderSpec]] = []
        for part in parts:
            spec = _PROVIDER_REGISTRY.get(part)
            if spec is not None:
                matched_entries.append((part, spec))
        if not matched_entries:
            return None
        if len(matched_entries) == 1:
            part, spec = matched_entries[0]
            return _instantiate_spec_with_policy(
                spec,
                registry_key=part,
                api_key=api_key,
                api_base=api_base,
                allow_server_env_keys=allow_server_env_keys,
                runtime_overrides=runtime_overrides,
            )
        providers = [
            _instantiate_spec_with_policy(
                spec,
                registry_key=part,
                allow_server_env_keys=allow_server_env_keys,
                runtime_overrides=runtime_overrides,
            )
            for part, spec in matched_entries
        ]
        return CompositeSearchProvider(providers)

    spec = _PROVIDER_REGISTRY.get(raw)
    if spec is None:
        return None
    return _instantiate_spec_with_policy(
        spec,
        registry_key=raw,
        api_key=api_key,
        api_base=api_base,
        allow_server_env_keys=allow_server_env_keys,
        runtime_overrides=runtime_overrides,
    )


def list_search_providers() -> list[str]:
    _ensure_builtin_providers()
    return list(_PROVIDER_REGISTRY.keys())


_WHITESPACE_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?:|data:|#|/)[^)]*\)")
_RAW_URL_RE = re.compile(r"https?://\S+")
_BARE_SHORT_URL_RE = re.compile(r"(?<![A-Za-z0-9_])(?:youtu\.be|be|bit\.ly|t\.co|goo\.gl)/[A-Za-z0-9_-]{5,}\b", re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"(?:\|\s*:?-{2,}:?\s*)+\|?")
_HEADING_MARK_RE = re.compile(r"(?:^|\s)#+\s+")
_COPYRIGHT_RE = re.compile(
    r"(?:Copyright\s*)?©\s*\d{4}[^\n]*?(?:All\s+Rights\s+Reserved\.?|(?:Co\.,?\s*Ltd\.?|Inc\.?)(?:\s*All\s+Rights\s+Reserved\.?)?)",
    re.IGNORECASE,
)
_TOC_NOISE_RE = re.compile(r"(?:目次\s*(?:\d+\.\s*\S+\s*){1,4}|Skip to content|Top\s*/\s*Menu)", re.IGNORECASE)
_WIKI_HATNOTE_RE = re.compile(
    r"(?:"
    r"この項目では、[^。\n]{1,60}について説明しています。?"
    r"|(?:その他の用法|曖昧さ回避|[^。\n]{1,40})については[「『][^」』\n]{1,60}[」』]を?ご覧ください。?"
    r"|(?:独自研究|出典(?:は|の明記)|特筆性|雑多な内容|正確な記述|この存命人物|あまり重要でない事項|過剰に含まれて|整理が求め)[^。\n]{0,80}(?:おそれがあります|求められています|含まれています)。?(?:\s*[（(]\s*\d{4}年\d{1,2}月\s*[)）])?"
    r"|(?:提示[:：]\s*この記事の解説対象は以下ではありません[:：]\s*)"
    r"|(?:^\s*(?:This article is about|For other uses,\s*see|Not to be confused with)[^.\n]*\.)"
    r")",
    re.IGNORECASE,
)
_YOUTUBE_UI_RE = re.compile(
    r"(?:(?:[•·|]\s*)?\b\d+(?:\.\d+)?[KMBkmb]?\s+views\b(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?|(?:[•·|]\s*)?\b\d{1,2}:\d{2}(?::\d{2})?\b(?=\s*(?:views|ago|History\b|[•·|]|$)))",
    re.IGNORECASE,
)
_PROFILE_UI_NOISE_RE = re.compile(
    r"(?:フォロー\s*[:：]\s*\d+|フォロワー\s*[:：]\s*\d+|過去最高ランク\s*[:：]\s*\S+|評価\s*[:：](?:\s*\d+)+|電話番号認証済み|コミッション\s*\d+件|opt販売\s*\d+件|販売実績|過去実績)",
    re.IGNORECASE,
)
_SITE_BOILERPLATE_RE = re.compile(
    r"(?:みんなのレビュー\s*[:：]|ブクログ\s*レビューを見る[;)\s]*|honto電子書籍ストア\s*[:：]?|【ネタバレ注意】|\[ネタバレ注意\]|攻略\s*Wiki\*?)",
    re.IGNORECASE,
)
_LYRIC_PROMO_RE = re.compile(r"無料歌詞検索[、, ]*音楽情報[^。.\n]*[。.]?", re.IGNORECASE)
_REPEAT_STORE_SEP_RE = re.compile(r"([^\s:：/|-]{2,20})\s*[-–—]\s*\1\s*[:：]\s*")
_IMAGE_PLACEHOLDER_RE = re.compile(r"\bImage\s+\d+(?::\s*[^\s]+)?\b", re.IGNORECASE)
_UPPER_NAV_RE = re.compile(r"\b[A-Z]{2,}(?:\s+[A-Z]{2,}){3,}\b")
_SNS_TAG_OR_REACT_RE = re.compile(r"(?:#\S+|いいね\s*[!！]?|\bpost details\b|\bupvotes\b|\bcomments\b)", re.IGNORECASE)
_DATE_RE = re.compile(r"\b20\d{2}[./年-]\d{1,2}(?:[./月-]\d{1,2})?")

_AUTHORITY_DOMAIN_SIGNALS = (
    "wikipedia.org",
    "dic.pixiv.net",
    "dic.nicovideo.jp",
    "moegirl.org",
    "zh.moegirl.org",
    "bangumi.tv",
    "bgm.tv",
    "vndb.org",
    "myanimelist.net",
    "anilist.co",
    "kotobank.jp",
    "kai-you.net",
    "animatetimes.com",
    "natalie.mu",
    "fandom.com",
    "baike.baidu.com",
    "weblio.jp",
    "atwiki.jp",
    "w.atwiki.jp",
    "vocadb.net",
    "bookwalker.jp",
    "dengekibunko.jp",
    "kadokawa.co.jp",
    "1stplace.co.jp",
    "ja.wikipedia.org",
)

_DEFINITION_SIGNALS = (
    "とは", "である", "です", "ます", "キャラクター", "登場人物", "漫画", "アニメ",
    "ゲーム", "作品", "声優", "イラストレーター", "作家", "漫画家", "バンド", "ブランド",
    "制作会社", "スタジオ", "ソフトウェア", "ペイントソフト", "ツール", "妖怪", "伝説",
    "物語", "主人公", "シリーズ", "楽曲", "アルバム", "画集", "小説", "グループ",
    "is a ", "is an ", "character", "manga", "anime",
    "software", "developer", "illustrator", "是", "角色", "作品", "漫画", "动画", "软件",
)

_NOISE_DOMAIN_SIGNALS = (
    "law.cornell.edu",
    "finalfantasyxiv.com/lodestone",
    "mogai.miraheze.org",
)

_NOISE_TEXT_SIGNALS = (
    "クラス・ジョブ", "ミニオン", "マウント", "フェイスアクセサリー",
    "xenogender", "legal information institute", "in a case",
    "チケットプレイガイド", "当日券販売のご案内", "システムメンテナンスのお知らせ",
    "工業（エンジニアリング）", "プロペラシャフト", "クランクシャフト", "アイゼンはシュタイクアイゼン",
    "練習用なので手抜き作業", "的当てゲーム用の絵を作る",
    "meme coin", "solana", "blockchain", "cryptocurrency", "crypto token",
    "法人番号", "法人基本情報", "会社情報dx", "会社概要",
    "画数別なまえ漢字", "漢字一覧", "書き順と画数", "ローマ字:",
    "漢字ポータル", "常用漢字のポータルサイト", "辞書などには登録されていない",
    "ホームゲーム", "サッカー部", "関東大学サッカー",
)

_GAME_CHART_UI_SIGNALS = (
    "歌詞ふりがな付き", "無料歌詞検索", "歌い出し", "bpm ", "lv.", "解禁方法", "対戦相手",
    "配信停止", "通常配信", "フォロー:", "フォロワー:", "電話番号認証済み", "販売実績",
)

_BOILERPLATE_PAGE_SIGNALS = (
    "2次創作ガイドライン", "二次創作ガイドライン", "ガイドラインを事前にご確認",
    "利用規約", "プライバシーポリシー", "特定商取引法に基づく表記", "ショッピングカート",
    "terms of service", "privacy policy", "cookie policy", "add to cart",
)

_CATEGORY_POSITIVE_SIGNALS: dict[str, tuple[str, ...]] = {
    "Person": (
        "キャラクター", "登場人物", "主人公", "声優", "cv", "イラストレーター", "漫画家",
        "アーティスト", "ボーカル", "ギタリスト", "作家", "人物", "プロフィール",
        "character", "voice actor", "illustrator", "角色", "声优", "人物",
    ),
    "Location": (
        "市", "町", "村", "県", "都", "区", "駅", "学校", "学園", "神社", "城", "舞台",
        "架空", "地名", "場所", "city", "town", "location", "place", "地点", "城市",
    ),
    "Org": (
        "株式会社", "制作会社", "アニメ制作", "スタジオ", "ブランド", "会社", "企業",
        "グループ", "バンド", "ユニット", "レーベル", "事務所", "コミュニティ", "プラットフォーム",
        "studio", "company", "brand", "band", "organization", "公司", "工作室", "乐队", "品牌",
    ),
    "Item": (
        "作品", "プロジェクト", "メディアミックス", "漫画", "アニメ", "ゲーム", "小説",
        "ソフトウェア", "ペイントソフト", "画像編集", "ツール", "アプリ", "製品", "アイテム",
        "武器", "魔法道具", "software", "editor", "series", "project", "game", "软件", "作品", "工具",
    ),
    "Skill": (
        "技", "必殺技", "スキル", "魔法", "呪文", "術式", "能力", "奥義", "特性",
        "skill", "ability", "spell", "technique", "move", "技能", "能力", "招式",
    ),
    "Creature": (
        "妖怪", "怪物", "モンスター", "魔物", "精霊", "伝説", "神話", "生物", "動物",
        "伝承", "神獣", "monster", "creature", "yokai", "legend", "妖怪", "怪物", "生物",
    ),
}


def _to_hiragana(text: str) -> str:
    return "".join(
        chr(ord(ch) - 0x60) if "\u30a1" <= ch <= "\u30f6" else ch
        for ch in text
    )


_SHORT_KATAKANA_RE = re.compile(r"^[\u30a1-\u30fa\u30fc]+$")
# 片假名字母范围特意排除中点分隔符 `・` (\u30fb)，避免 `ライラ・オー・ヒトリ` 被误判为复合连词
_KATAKANA_LETTER_RE = re.compile(r"[\u30a1-\u30fa\u30fc]")


def _contains_isolated_kana_term(haystack: str, needle: str) -> bool:
    start = 0
    n_len = len(needle)
    while True:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        left_ok = idx == 0 or not _KATAKANA_LETTER_RE.match(haystack[idx - 1])
        right_idx = idx + n_len
        right_ok = right_idx >= len(haystack) or not _KATAKANA_LETTER_RE.match(haystack[right_idx])
        if left_ok and right_ok:
            return True
        start = idx + 1


def mentions_term(text: str, term: str) -> bool:
    """判断文本是否包含术语；拉丁词按整词匹配，短片假名防止复合外来词中缀误匹配。"""
    if not text or not term:
        return False
    normalized = (
        unicodedata.normalize("NFKC", str(text)).replace("\u3000", " ").casefold()
    )
    target = (
        unicodedata.normalize("NFKC", str(term)).replace("\u3000", " ").casefold()
    )
    if not target:
        return False
    if _CJK_RE.search(target):
        norm_compact = normalized.replace(" ", "")
        target_compact = target.replace(" ", "")
        # 2-3 字纯片假名（如 オー、ライラ）先在保留空格文本中检查词边界（支持「オー ヒトリ」），再检查紧凑文本防中缀误匹配
        if len(target_compact) <= 3 and _SHORT_KATAKANA_RE.match(target_compact):
            if _contains_isolated_kana_term(normalized, target):
                return True
            if _contains_isolated_kana_term(norm_compact, target_compact):
                return True
            hiragana_target = _to_hiragana(target_compact)
            return hiragana_target != target_compact and hiragana_target in norm_compact
        if target in normalized or target_compact in norm_compact:
            return True
        if len(target_compact) >= 2 and any("\u3041" <= ch <= "\u30f6" for ch in target_compact):
            return _to_hiragana(target_compact) in _to_hiragana(norm_compact)
        return False
    words = target.split()
    compact = "".join(words)
    if (
        len(compact) >= 5
        and re.search(r"\d", compact)
        and re.search(r"[a-z]", compact)
        and re.fullmatch(r"[0-9a-z]+", compact)
    ):
        word_patterns = [
            r"\s*".join(re.escape(p) for p in re.findall(r"[0-9]+(?:st|nd|rd|th)?|[a-z]+", w))
            for w in words
        ]
        # 仅当 1-2 个数字/字母混合词（如 1stPLACE <-> 1st PLACE）才跨词界允许省略空白，多词全称保持词间空白
        joiner = r"\s*" if len(word_patterns) <= 2 else r"\s+"
        flex_pat = r"(?<![0-9a-z])" + joiner.join(p for p in word_patterns if p) + r"(?![0-9a-z])"
        return re.search(flex_pat, normalized) is not None
    pattern = r"(?<![0-9a-z])" + re.escape(target) + r"(?![0-9a-z])"
    return re.search(pattern, normalized) is not None


def clean_search_snippet(raw: str) -> str:
    """清理网页抓取片段中的 Markdown 表格、图片链接、维基消歧导语、版权声明与平台 UI 噪音。"""
    text = unicodedata.normalize("NFKC", str(raw or "")).replace("\u3000", " ")
    if not text.strip():
        return ""

    # 先剥离 Markdown 图片与链接壳，保留锚文本
    text = _MD_IMAGE_RE.sub(" ", text)
    # 处理嵌套图片链接残留如 [!\[...\]](url)
    text = re.sub(r"\[\s*\]\([^)]*\)", " ", text)
    text = _MD_LINK_RE.sub(r" \1 ", text)
    text = _RAW_URL_RE.sub(" ", text)
    text = _BARE_SHORT_URL_RE.sub(" ", text)
    text = _COPYRIGHT_RE.sub(" ", text)
    text = _TOC_NOISE_RE.sub(" ", text)
    text = _WIKI_HATNOTE_RE.sub(" ", text)
    text = _IMAGE_PLACEHOLDER_RE.sub(" ", text)
    text = _YOUTUBE_UI_RE.sub(" ", text)
    text = _PROFILE_UI_NOISE_RE.sub(" ", text)
    text = _REPEAT_STORE_SEP_RE.sub(" ", text)
    text = _SITE_BOILERPLATE_RE.sub(" ", text)
    text = _LYRIC_PROMO_RE.sub(" ", text)
    text = _TABLE_SEP_RE.sub(" ", text)
    text = _HEADING_MARK_RE.sub(" ", text)
    # 去掉孤立表格管道、反斜杠与视频标题常见符号残留
    text = text.replace("|", " ").replace("\\", " ").replace("•", " ")
    text = re.sub(r"(?:\s*-\s+){3,}", " ", text)
    text = re.sub(r"\[\s*\]", " ", text)
    text = re.sub(r"(?:\s*/\s*){2,}", " / ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" -/·•#")
    return text


def _normalize_dedup_text(text: str) -> str:
    norm = unicodedata.normalize("NFKC", str(text or "")).casefold()
    norm = re.sub(r"[\s\W_]+", "", norm)
    return _to_hiragana(norm)


def _is_near_duplicate_snippet(first: str, candidate: str) -> bool:
    """判断两条候选摘要是否高度复读或近乎包含，避免重复占满字数预算。"""
    norm_a = _normalize_dedup_text(first)
    norm_b = _normalize_dedup_text(candidate)
    if not norm_a or not norm_b:
        return False
    shorter, longer = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    if len(shorter) >= 18 and shorter in longer:
        return True
    if len(shorter) < 12:
        return False
    grams_a = {norm_a[i : i + 4] for i in range(len(norm_a) - 3)} if len(norm_a) >= 4 else {norm_a}
    grams_b = {norm_b[i : i + 4] for i in range(len(norm_b) - 3)} if len(norm_b) >= 4 else {norm_b}
    overlap = len(grams_a & grams_b)
    return overlap / max(1, min(len(grams_a), len(grams_b))) >= 0.55


def _count_context_and_hint_hits(
    text: str,
    *,
    term: str,
    context_terms: Sequence[str],
    hint_tokens: Sequence[str],
) -> tuple[int, int]:
    context_hits = 0
    for anchor in context_terms:
        anchor = str(anchor or "").strip()
        if not anchor or anchor.casefold() == term.casefold():
            continue
        if mentions_term(text, anchor):
            context_hits += 1
    hint_hits = sum(1 for tok in hint_tokens if mentions_term(text, tok))
    return context_hits, hint_hits


def _truncate_at_sentence(text: str, max_chars: int) -> str:
    """优先在句界处截断，避免在词或半句中间腰斩。"""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    window = text[:max_chars]
    min_cut = int(max_chars * 0.45)
    for sep in ("。", "！", "？", ". ", "! ", "? ", "；", "; "):
        idx = window.rfind(sep)
        if idx >= min_cut:
            return window[: idx + 1].strip()
    # 英文按空格边界回退，避免截断单词
    space_idx = window.rfind(" ")
    if space_idx >= int(max_chars * 0.7):
        return window[:space_idx].strip()
    return window.strip()


def _extract_term_window(text: str, term: str, max_chars: int = 260) -> str:
    """长文本若头部仅是前情简介或菜单且未提及目标词，则定位并聚焦包含目标词的语句窗口。"""
    if not term or len(text) <= 190 or mentions_term(text[:190], term):
        return text
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[。！？!?])|(?<=\.)\s+|\s+/\s+", text)
        if s and s.strip()
    ]
    for idx, sent in enumerate(sentences):
        if mentions_term(sent, term):
            picked: list[str] = []
            if (
                idx > 0
                and len(sentences[idx - 1]) <= 45
                and not _UPPER_NAV_RE.search(sentences[idx - 1])
            ):
                picked.append(sentences[idx - 1])
            total_len = sum(len(x) for x in picked)
            for tail_sent in sentences[idx:]:
                picked.append(tail_sent)
                total_len += len(tail_sent) + 1
                if total_len >= max_chars:
                    break
            return " ".join(picked).strip()
    return text


def rank_term_search_results(
    results: list[SearchResult],
    *,
    term: str,
    category: str = "",
    context_terms: Sequence[str] = (),
    search_hint: str = "",
) -> list[tuple[int, SearchResult, str]]:
    """对联网检索结果清洗、去噪并按与目标术语及上下文的相关度排序。"""
    ranked: list[tuple[int, SearchResult, str]] = []
    category_key = str(category or "").strip()
    hint_tokens = [
        tok for tok in re.split(r"[\s,;/、，]+", str(search_hint or "").strip()) if len(tok) >= 2
    ]

    for result in results:
        cleaned_title = clean_search_snippet(result.title or "")
        cleaned_snippet = clean_search_snippet(result.snippet or "")
        if not cleaned_snippet:
            cleaned_snippet = cleaned_title
        if not cleaned_snippet:
            continue

        combined = f"{cleaned_title} {cleaned_snippet}".strip()
        if term and not mentions_term(combined, term):
            continue

        score = 20
        combined_lower = combined.casefold()
        url_lower = str(result.url or "").casefold()

        title_mentions = bool(term and cleaned_title and mentions_term(cleaned_title, term))
        lead_mentions = bool(term and mentions_term(cleaned_snippet[:130], term))
        has_noise_domain = any(dom in url_lower for dom in _NOISE_DOMAIN_SIGNALS)
        has_noise_text = any(sig.casefold() in combined_lower for sig in _NOISE_TEXT_SIGNALS)
        has_sns_noise = bool(_SNS_TAG_OR_REACT_RE.search(combined))

        # 上下文锚点命中是消歧同名实体的最强信号
        context_hits, hint_hits = _count_context_and_hint_hits(
            combined,
            term=term,
            context_terms=context_terms,
            hint_tokens=hint_tokens,
        )
        if context_hits:
            score += min(context_hits, 3) * 35

        if hint_hits:
            score += hint_hits * 15

        has_authority = any(domain in url_lower for domain in _AUTHORITY_DOMAIN_SIGNALS)
        has_site_marker = any(sig in combined_lower for sig in ("official", "公式", "wiki", "百科", "辞典"))
        if has_authority:
            score += 20
        elif has_site_marker:
            score += 8

        cat_signals = _CATEGORY_POSITIVE_SIGNALS.get(category_key, ())
        cat_hits = sum(1 for kw in cat_signals if kw.casefold() in combined_lower)
        if cat_hits:
            score += min(cat_hits, 3) * 10

        has_def = any(sig.casefold() in combined_lower for sig in _DEFINITION_SIGNALS)
        if has_def:
            score += 12

        has_strict_def = any(
            sig in combined_lower
            for sig in ("とは", "である", "キャラクター", "登場人物", "漫画", "アニメ", "小説", "作品", "シリーズ", "wiki", "百科")
        )
        has_substantive_evidence = bool(
            context_hits
            or hint_hits
            or has_authority
            or has_site_marker
            or (not has_sns_noise and (has_def or cat_hits))
            or (has_sns_noise and has_strict_def)
        )
        if not (has_noise_domain or has_noise_text) and not (has_sns_noise and not has_substantive_evidence):
            if title_mentions:
                score += 20
            if lead_mentions:
                score += 6
        if term and not title_mentions and not mentions_term(cleaned_snippet[:160], term):
            score -= 18

        # 强噪声/明显跨界词条/官网条款壳页/无证据社媒碎贴惩罚
        if has_noise_domain:
            score -= 45
        if has_noise_text:
            score -= 45
        if has_noise_domain or has_noise_text:
            score = min(score, -10)
        if any(sig.casefold() in combined_lower for sig in _BOILERPLATE_PAGE_SIGNALS):
            score -= 45 if not has_strict_def else 25
            if not has_strict_def:
                score = min(score, -10)
        if _UPPER_NAV_RE.search(cleaned_snippet[:180]) and not title_mentions:
            score -= 24
        ui_hits = sum(1 for sig in _GAME_CHART_UI_SIGNALS if sig in combined_lower)
        if ui_hits >= 2 and not has_def:
            score -= 24
        elif "無料歌詞検索" in combined_lower or "歌い出し" in combined_lower:
            score -= 28
        if any(
            nav in combined
            for nav in ("この項目では", "については「#", "をご覧ください。")
        ) and len(cleaned_snippet) < 120:
            score -= 22

        # 过多日期条目通常代表巡演日程表/公告列表，对定义贡献极小
        date_count = len(_DATE_RE.findall(cleaned_snippet))
        if date_count >= 3 and not has_def:
            score -= 25

        if has_sns_noise and not has_substantive_evidence:
            score -= 24
        elif not (has_substantive_evidence or title_mentions) and date_count >= 1:
            score -= 16

        if len(cleaned_snippet) < 8:
            score -= 18
        elif len(cleaned_snippet) < 20:
            score -= 10

        # 长页面若前 190 字未出现目标词，将正文窗口对齐到出现目标词的句段；并按需在头部保留标题主语或上下文名
        candidate_text = _extract_term_window(cleaned_snippet, term)
        title_has_ctx = any(
            str(a or "").strip()
            and str(a or "").strip().casefold() != term.casefold()
            and mentions_term(cleaned_title, str(a))
            and not mentions_term(candidate_text, str(a))
            for a in context_terms
        )
        needs_title_term = bool(term and not mentions_term(candidate_text, term) and title_mentions)
        if cleaned_title and (needs_title_term or title_has_ctx):
            if not _is_near_duplicate_snippet(
                cleaned_title,
                candidate_text[: max(len(cleaned_title) + 12, 24)],
            ):
                candidate_text = f"{cleaned_title}：{candidate_text}"

        ranked.append((score, result, candidate_text))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked


_RRF_K = 10.0


def fuse_and_rank_search_results(
    provider_results: Sequence[tuple[str, Sequence[SearchResult]]],
    *,
    term: str,
    category: str = "",
    context_terms: Sequence[str] = (),
    search_hint: str = "",
) -> list[tuple[int, SearchResult, str]]:
    """融合多搜索源结果：URL 归一化去重 + RRF 排名融合 + 领域上下文重排。"""
    merged_groups: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []

    for provider_name, batch in provider_results:
        if not batch:
            continue
        p_weight = 1.2 if provider_name in {"serper", "wikipedia"} else 1.0
        for rank_idx, result in enumerate(batch):
            norm_url = _normalize_url(result.url)
            cleaned_title = clean_search_snippet(result.title or "")
            cleaned_snippet = clean_search_snippet(result.snippet or "")
            if norm_url:
                dedup_key = f"url:{norm_url}"
            elif cleaned_title:
                dedup_key = f"title:{cleaned_title.casefold()}"
            else:
                dedup_key = f"raw:{cleaned_snippet[:48].casefold()}"

            rrf_delta = p_weight / (_RRF_K + rank_idx + 1.0)
            entry = merged_groups.get(dedup_key)
            anchor_hit = any(
                str(anchor or "").strip()
                and str(anchor or "").strip() != term
                and mentions_term(f"{cleaned_title} {cleaned_snippet}", str(anchor))
                for anchor in context_terms
            )
            if entry is None:
                entry = {
                    "sources": {provider_name},
                    "provider_best_rrf": {provider_name: rrf_delta},
                    "rrf": rrf_delta,
                    "best_result": result,
                    "best_rank_score": None,
                    "best_text": "",
                    "anchor_hit": anchor_hit,
                }
                merged_groups[dedup_key] = entry
                ordered_keys.append(dedup_key)
            else:
                entry["sources"].add(provider_name)
                prev_best_rrf = entry["provider_best_rrf"].get(provider_name, 0.0)
                if rrf_delta > prev_best_rrf:
                    entry["rrf"] += rrf_delta - prev_best_rrf
                    entry["provider_best_rrf"][provider_name] = rrf_delta
                entry["anchor_hit"] = entry["anchor_hit"] or anchor_hit

            single_ranked = rank_term_search_results(
                [result],
                term=term,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
            )
            if single_ranked:
                s_score, s_res, s_text = single_ranked[0]
                if entry["best_rank_score"] is None or s_score > entry["best_rank_score"]:
                    entry["best_rank_score"] = s_score
                    entry["best_result"] = s_res
                    entry["best_text"] = s_text
            elif entry["best_rank_score"] is None and not entry["best_text"]:
                entry["best_text"] = cleaned_snippet or cleaned_title

    has_any_anchor_hit = any(
        merged_groups[k]["anchor_hit"] and (merged_groups[k]["best_rank_score"] or 0) > 0
        for k in ordered_keys
    )
    fused_ranked: list[tuple[int, SearchResult, str]] = []
    for key in ordered_keys:
        entry = merged_groups[key]
        base_score = entry["best_rank_score"]
        if base_score is None:
            continue
        if base_score <= 0:
            rrf_bonus = 0
            consensus_bonus = 0
            anchor_mismatch_penalty = 0
        else:
            rrf_bonus = int(round(entry["rrf"] * 220))
            # 当同批候选池已有明确命中当前作品上下文的来源时，防止跨作品高热误匹配凭借多源撞车反超
            if has_any_anchor_hit and not entry["anchor_hit"]:
                consensus_bonus = 0
                anchor_mismatch_penalty = -45
            else:
                consensus_bonus = (len(entry["sources"]) - 1) * 18
                anchor_mismatch_penalty = 0
        total_score = base_score + rrf_bonus + consensus_bonus + anchor_mismatch_penalty
        fused_ranked.append((total_score, entry["best_result"], entry["best_text"]))

    fused_ranked.sort(key=lambda item: item[0], reverse=True)
    return fused_ranked


def summarize_ranked_search_results(
    ranked: Sequence[tuple[int, SearchResult, str]],
    *,
    term: str,
    context_terms: Sequence[str] = (),
    search_hint: str = "",
    max_chars: int = 260,
    min_score: int = 10,
) -> str:
    """消费已排序结果列表（保留混合融合或单源重排分）提炼高密度短摘要。"""
    hint_tokens = [
        tok for tok in re.split(r"[\s,;/、，]+", str(search_hint or "").strip()) if len(tok) >= 2
    ]
    accepted = [(score, text) for score, _res, text in ranked if score >= min_score]
    if not accepted:
        return ""

    first_score, first_text = accepted[0]
    first_ctx_hits, first_hint_hits = _count_context_and_hint_hits(
        first_text,
        term=term,
        context_terms=context_terms,
        hint_tokens=hint_tokens,
    )
    first_anchored = (first_ctx_hits > 0 or first_hint_hits > 0) and first_score >= 50

    # 优先取前 1-2 条最高分不重复片段；若第 1 条已高分命中锚点，禁止硬拼未命中锚点的低分撞车噪音
    selected: list[str] = [first_text]
    for score, text in accepted[1:]:
        if len(selected[0]) >= int(max_chars * 0.7):
            break
        if _is_near_duplicate_snippet(selected[0], text):
            continue
        ctx_hits, hint_hits = _count_context_and_hint_hits(
            text,
            term=term,
            context_terms=context_terms,
            hint_tokens=hint_tokens,
        )
        if first_anchored and (first_score - score >= 25 or (ctx_hits == 0 and hint_hits == 0 and len(first_text) >= 45)):
            break
        if len(first_text) >= 45 and first_score - score >= 30:
            break
        selected.append(text)
        if len(selected) >= 2:
            break

    joined = " / ".join(selected)
    return _truncate_at_sentence(joined, max_chars)


def summarize_term_search_results(
    results: list[SearchResult],
    *,
    term: str,
    category: str = "",
    context_terms: Sequence[str] = (),
    search_hint: str = "",
    max_chars: int = 260,
    min_score: int = 10,
) -> str:
    """对候选搜索结果筛选、重排并提炼成适合写入词典的高密度短摘要。"""
    ranked = rank_term_search_results(
        results,
        term=term,
        category=category,
        context_terms=context_terms,
        search_hint=search_hint,
    )
    return summarize_ranked_search_results(
        ranked,
        term=term,
        context_terms=context_terms,
        search_hint=search_hint,
        max_chars=max_chars,
        min_score=min_score,
    )


def summarize_search_results(
    results: list[SearchResult], *, max_chars: int = 320
) -> str:
    """把检索结果压缩成一行适合写入术语 description 的文本。"""
    snippets: list[str] = []
    for result in results:
        snippet = _WHITESPACE_RE.sub(" ", result.snippet or "").strip()
        if not snippet:
            snippet = _WHITESPACE_RE.sub(" ", result.title or "").strip()
        if snippet:
            snippets.append(snippet)
    if not snippets:
        return ""
    summary = " / ".join(dict.fromkeys(snippets))
    return summary[:max_chars].strip()
