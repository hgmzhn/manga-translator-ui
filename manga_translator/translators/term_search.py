"""在术语提取后通过联网搜索补充未知词条的信息。"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from typing import Any, Sequence

import httpx

from ..runtime_paths import get_config_path
from ..search import (
    DEFAULT_SEARCH_PROVIDER,
    DEFAULT_SEARCH_TYPE,
    SEARCH_TYPES,
    SearchProvider,
    SearchProviderError,
    adapt_query_for_provider,
    get_provider_cache_identity,
    get_search_provider,
    get_search_provider_spec,
    mentions_term as _mentions_term,
    summarize_ranked_search_results,
    summarize_term_search_results,
)

_description_cache: dict[tuple, tuple[float, str]] = {}
_warned_unconfigured_providers: set[str] = set()
_cache_lock = threading.RLock()
_persistent_loaded = False
_persistent_entries: dict[str, dict[str, Any]] = {}

_MAX_MEMORY_CACHE_ENTRIES = 2000
_POSITIVE_CACHE_TTL_S = 30 * 24 * 3600
_NEGATIVE_CACHE_TTL_S = 12 * 3600
_SEARCH_CONCURRENCY_LIMIT = 4
_PERSISTENT_CACHE_PATH: str | None = None
_PERSISTENT_CACHE_ENABLED = True


def _config_value(translator_config, name: str, default):
    value = getattr(translator_config, name, default)
    return default if value is None else value


def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


CATEGORY_QUERY_HINTS = {
    "Person": "キャラクター 人物",
    "Location": "地名 舞台 場所",
    "Org": "会社 ブランド バンド",
    "Item": "ゲーム ソフト 作品",
    "Skill": "技 スキル 魔法 能力",
    "Creature": "妖怪 伝説 生物",
}

_CJK_CHAR_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_GLOSSARY_CAT_KEYS = ("Person", "Location", "Org", "Item", "Skill", "Creature")
_ANCHOR_CAT_PRIORITY = ("Org", "Item", "Location", "Creature", "Skill", "Person")
_ZH_GENERIC_HINT_TERMS = frozenset(
    {
        "虚拟艺术家", "虚拟偶像", "创作者", "插画师", "画师", "漫画家",
        "声优", "作者", "角色", "人物", "组织", "作品", "轻小说",
        "小说", "动画", "漫画", "游戏", "歌曲", "乐队",
    }
)
_JP_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_QUOTED_TERM_RE = re.compile(r"[『「《]([^』」》\n]{2,24})[』」》]")
_ASCII_BRAND_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*\b")
_ALNUM_BRAND_RE = re.compile(r"\b\d+(?:st|nd|rd|th)?\s*[A-Za-z][A-Za-z0-9._-]{2,}\b")
_ALNUM_UNIT_TAILS = frozenset(
    {
        "px", "dp", "dpi", "pt", "em", "rem", "kb", "mb", "gb", "tb",
        "hz", "khz", "mhz", "ghz", "fps", "bpm", "kg", "km", "cm", "mm", "ml",
        "vol", "ver", "no", "st", "nd", "rd", "th",
    }
)
_GENERIC_ANCHOR_NOISE = frozenset(
    {
        "youtube", "twitter", "instagram", "tumblr", "facebook", "pixiv",
        "http", "https", "www", "html", "com", "net", "org", "jp",
        "hp", "mv", "pv", "tv", "cd", "bd", "dvd", "live", "vol",
        "interview", "profile", "official", "original", "special", "ver",
        "staff", "cast", "comment", "new", "and", "the", "for", "with",
        "place", "god", "series", "works", "work", "project", "book", "books",
        "page", "part", "cover", "art", "arts", "design", "story", "music",
        "sound", "track", "voice", "video", "movie", "drama", "game", "games",
        "world", "guide", "index", "about", "note", "info", "news", "menu",
        "link", "next", "prev", "back", "top", "end", "all", "one", "two",
        "edition", "limited", "illust", "illustration", "color", "black",
        "white", "blue", "red", "dark", "light", "star", "love", "life",
        "time", "year", "day", "night",
    }
)
_SENTENCE_END_NOISE_RE = re.compile(r"[。！？!?]|(?:です|ます|した|でした|ません|ください)$")


def _normalize_key_text(value: Any) -> str:
    return re.sub(
        r"\s+",
        " ",
        unicodedata.normalize("NFKC", str(value or "")).replace("\u3000", " "),
    ).strip()


def _normalize_match_text(value: Any) -> str:
    return _normalize_key_text(value).casefold()


def _build_query(original: str, category) -> tuple[str, bool]:
    """类别提示词帮助检索区分同名实体的常见义项，返回 (查询词, 是否带提示词)。"""
    hint = CATEGORY_QUERY_HINTS.get(str(category or "").strip())
    if not hint:
        return original, False
    return f"{original} {hint}", True


def _build_objective(original: str, category) -> str:
    """告诉搜索服务消歧目标：要的是漫画/游戏里的实体义项，而非同名日常词。"""
    category = str(category or "").strip()
    if category:
        return (
            f"识别日本漫画/游戏中术语 '{original}'（类别：{category}）的实体含义，"
            "排除同名日常词义。"
        )
    return f"识别日本漫画/游戏中术语 '{original}' 的实体含义，排除同名日常词义。"


def _is_ambiguous_short_term(original: str) -> bool:
    """判断是否为极易跨作品撞名的短词或泛化人名/缩写。"""
    norm = _normalize_key_text(original)
    if not norm:
        return False
    compact = norm.replace(" ", "")
    if _CJK_CHAR_RE.search(compact):
        # 纯 2-4 字假名/极短名（如 マツリ、アイゼン、しづ）跨作品重名概率很高
        if len(compact) <= 4 and not re.search(r"[\u4e00-\u9fff]", compact):
            return True
        return len(compact) <= 2
    # 短英文单词或大写缩写（如 Baph、SAI、FLOW、Neru）容易命中日常英语/软件/其他领域
    return len(compact) <= 5


def _extract_source_text_anchors(
    source_texts: Sequence[str] | None,
    *,
    exclude_terms: set[str] | None = None,
    limit: int = 4,
) -> list[str]:
    """从当前页待译文本中抽取书名号/引号专名与高区分度品牌词作为页面局部锚点。"""
    if not source_texts:
        return []
    excluded = {ex.casefold() for ex in (exclude_terms or set()) if ex}
    candidates: list[str] = []
    seen: set[str] = set()

    def _matches_excluded_variant(cf: str) -> bool:
        for ex in excluded:
            if cf == ex:
                return True
            if len(ex) >= 3 and (cf.startswith(ex + "/") or (ex in cf and len(cf) - len(ex) <= 3)):
                return True
        return False

    def _try_add(raw: str) -> None:
        text = _normalize_key_text(raw)
        if not text or len(text) < 2 or len(text) > 24:
            return
        cf = text.casefold()
        if cf in seen or cf in _GENERIC_ANCHOR_NOISE or _matches_excluded_variant(cf):
            return
        if "http" in cf or text.isdigit() or _SENTENCE_END_NOISE_RE.search(text):
            return
        # 纯短片假名/平假名容易本身就是歧义词，仅在至少 4 字符或含汉字/字母时作为页面自主锚点
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", text) and len(text.replace(" ", "")) < 4:
            return
        seen.add(cf)
        candidates.append(text)

    joined = "\n".join(str(t or "") for t in source_texts if t)
    for quoted in _QUOTED_TERM_RE.findall(joined):
        q_clean = quoted.strip()
        if any(ch.isspace() for ch in q_clean) and len(q_clean) > 12:
            continue
        # 纯 ASCII 短引号词（如「GOD」）若非带分隔/数字且未通过噪音词筛选，不充当专名锚点
        if not _CJK_CHAR_RE.search(q_clean) and len(q_clean.replace(" ", "")) < 3:
            continue
        _try_add(q_clean)
    for alnum_tok in _ALNUM_BRAND_RE.findall(joined):
        tail_match = re.search(r"([A-Za-z][A-Za-z0-9._-]*)$", alnum_tok)
        if not tail_match:
            continue
        tail = tail_match.group(1)
        if tail.casefold() in _ALNUM_UNIT_TAILS:
            continue
        # 避免 "2026 top" 等常见通用尾词被当成混合品牌，只有带分隔、高字母比或独立全大写专名词尾才收录
        if len(tail) >= 3 and (
            any(c in "._-" for c in alnum_tok)
            or tail.isupper()
            or tail.casefold() not in _GENERIC_ANCHOR_NOISE
        ):
            _try_add(alnum_tok)
    for token in _ASCII_BRAND_RE.findall(joined):
        is_camel_or_mixed = any(c.islower() for c in token) and any(c.isupper() for c in token[1:])
        has_delim = any(c in "._-" for c in token)
        is_long_caps = token.isupper() and len(token) >= 6
        if len(token) >= 4 and (has_delim or is_camel_or_mixed or is_long_caps or len(token) >= 7):
            _try_add(token)
    return candidates[:limit]


def _extract_prompt_context(
    custom_prompt_json: dict | None,
    source_texts: Sequence[str] | None = None,
    *,
    exclude_terms: set[str] | None = None,
) -> tuple[list[str], set[tuple[str, str]], int]:
    """抽取作品上下文锚点及已收录词条；若给出当页文本则优先选用本页实际出现的锚点。"""
    project_anchors: list[str] = []
    matched_glossary_anchors: list[str] = []
    matched_weak_page_anchors: list[str] = []
    fallback_glossary_anchors: list[str] = []
    existing_originals: set[tuple[str, str]] = set()
    page_corpus = "\n".join(str(t or "") for t in source_texts if t) if source_texts else ""
    page_has_jp = bool(page_corpus and _JP_KANA_RE.search(page_corpus))

    def _append_unique(bucket: list[str], candidate: Any) -> None:
        text = _normalize_key_text(candidate)
        if not text or len(text) < 2 or len(text) > 40:
            return
        cf = text.casefold()
        compact_cf = re.sub(r"\s+", "", cf)
        if any(
            a.casefold() == cf or re.sub(r"\s+", "", a).casefold() == compact_cf
            for a in bucket
        ):
            return
        bucket.append(text)

    if isinstance(custom_prompt_json, dict):
        project_data = custom_prompt_json.get("project_data")
        if isinstance(project_data, dict):
            for key in ("title", "project_title", "series", "work", "name", "franchise"):
                val = project_data.get(key)
                if isinstance(val, str):
                    _append_unique(project_anchors, val)

        glossary = custom_prompt_json.get("glossary")
        if isinstance(glossary, dict):
            for cat in _ANCHOR_CAT_PRIORITY:
                entries = glossary.get(cat)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    orig = _normalize_key_text(entry.get("original"))
                    if not orig:
                        continue
                    existing_originals.add((cat.casefold(), _normalize_match_text(orig)))
                    desc = _normalize_key_text(entry.get("description"))
                    is_strong_anchor = bool(desc or (cat in ("Item", "Org", "Person") and not _is_ambiguous_short_term(orig)))
                    entry_forms = [orig]
                    for alias in entry.get("aliases") or []:
                        if isinstance(alias, dict) and alias.get("original"):
                            entry_forms.append(_normalize_key_text(alias.get("original")))

                    if page_corpus:
                        hits_page = any(_mentions_term(page_corpus, form) for form in entry_forms if form)
                        if hits_page and is_strong_anchor:
                            _append_unique(matched_glossary_anchors, orig)
                        elif hits_page and page_has_jp and cat in ("Item", "Org", "Person") and len(orig.replace(" ", "")) >= 2:
                            # 当页明确出现的已知词典作者/短名（如「しづ」）保留作弱锚点，可为纯英文短词提供日语区定位
                            _append_unique(matched_weak_page_anchors, orig)
                        elif is_strong_anchor and len(fallback_glossary_anchors) < 4 and (desc or cat in ("Item", "Org")):
                            _append_unique(fallback_glossary_anchors, orig)
                    else:
                        if is_strong_anchor and len(fallback_glossary_anchors) < 4 and (desc or cat in ("Item", "Org")):
                            _append_unique(fallback_glossary_anchors, orig)

    merged: list[str] = []
    for item in project_anchors:
        _append_unique(merged, item)
    for item in matched_glossary_anchors:
        _append_unique(merged, item)
    page_local_count = len(merged)

    if page_corpus and len(merged) < 4:
        for item in _extract_source_text_anchors(source_texts, exclude_terms=exclude_terms):
            _append_unique(merged, item)
        page_local_count = len(merged)

    if page_corpus and matched_weak_page_anchors and len(merged) < 4:
        for item in matched_weak_page_anchors:
            _append_unique(merged, item)
        page_local_count = len(merged)

    # 仅当本页未提供原文，或本页零命中局部锚点时，才回退全局词典锚点，避免大词典跨作品干扰
    if not page_corpus or page_local_count == 0:
        for item in fallback_glossary_anchors:
            _append_unique(merged, item)

    return merged[:4], existing_originals, page_local_count


def _build_query_candidates(
    original: str,
    category: str,
    *,
    search_hint: str = "",
    context_anchors: Sequence[str] = (),
) -> list[tuple[str, bool]]:
    """构造按精度从高到低的检索 Query 候选序列（含多词 hint 容错与跨语种日文锚点回退）。"""
    candidates: list[tuple[str, bool]] = []
    seen: set[str] = set()

    def _push(q: str, hinted: bool) -> None:
        q = _normalize_key_text(q)
        if not q:
            return
        key = q.casefold()
        if key in seen:
            return
        seen.add(key)
        candidates.append((q, hinted))

    hint_clean = _normalize_key_text(search_hint)
    matched_anchors = [
        _normalize_key_text(a)
        for a in context_anchors
        if _normalize_key_text(a) and _normalize_match_text(a) != _normalize_match_text(original)
    ]

    # 1. 若同时有明确同作品锚点且当前词易歧义，或同时带 LLM 提取的语境提示，优先精确组合查询
    if hint_clean and matched_anchors and _is_ambiguous_short_term(original):
        anchor_0 = matched_anchors[0]
        if _mentions_term(hint_clean, anchor_0):
            _push(f"{original} {hint_clean}", True)
        else:
            _push(f"{original} {anchor_0} {hint_clean}", True)
            _push(f"{original} {hint_clean}", True)
        _push(f"{original} {anchor_0}", True)
    elif matched_anchors and _is_ambiguous_short_term(original):
        _push(f"{original} {matched_anchors[0]}", True)
    elif hint_clean:
        _push(f"{original} {hint_clean}", True)

    # 1.5 多词 hint 可能混入 OCR 错字作者名（如 "土橋奥二郎 ラノベ"），补充纯结尾领域词供回退
    hint_tokens = hint_clean.split()
    if len(hint_tokens) >= 2 and len(hint_tokens[-1]) >= 2:
        _push(f"{original} {hint_tokens[-1]}", True)

    # 1.6 对不含汉字/假名的外文短词，若当页存在含日文字符的锚点（如作者/作品名），插入日文锚点作跨区精准回退
    if not _CJK_CHAR_RE.search(original) and matched_anchors:
        for extra_anchor in matched_anchors[1:]:
            if _CJK_CHAR_RE.search(extra_anchor):
                _push(f"{original} {extra_anchor}", True)
                break

    # 2. 类别常规提示词（保证无额外线索时行为与基线一致）
    cat_query, cat_hinted = _build_query(original, category)
    _push(cat_query, cat_hinted)

    # 3. 裸词兜底
    _push(original, False)
    return candidates


def _resolve_persistent_cache_path() -> str:
    if _PERSISTENT_CACHE_PATH is not None:
        return _PERSISTENT_CACHE_PATH
    return get_config_path("term_search_cache.json")


def _load_persistent_cache_locked() -> None:
    global _persistent_loaded
    if _persistent_loaded or not _PERSISTENT_CACHE_ENABLED:
        return
    _persistent_loaded = True
    path = _resolve_persistent_cache_path()
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return
        now = time.time()
        for key, item in data.items():
            if not isinstance(item, dict):
                continue
            summary = str(item.get("summary") or "")
            ts = float(item.get("ts") or 0.0)
            ttl = _POSITIVE_CACHE_TTL_S if summary else _NEGATIVE_CACHE_TTL_S
            if ts > 0 and now - ts <= ttl:
                _persistent_entries[key] = {"summary": summary, "ts": ts}
    except Exception:
        # 缓存文件损坏不影响检索主流程
        return


def _save_persistent_cache_locked() -> None:
    if not _PERSISTENT_CACHE_ENABLED:
        return
    path = _resolve_persistent_cache_path()
    if not path:
        return
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        now = time.time()
        pruned = {
            k: v
            for k, v in _persistent_entries.items()
            if now - float(v.get("ts") or 0.0)
            <= (_POSITIVE_CACHE_TTL_S if v.get("summary") else _NEGATIVE_CACHE_TTL_S)
        }
        if len(pruned) > _MAX_MEMORY_CACHE_ENTRIES:
            ordered = sorted(pruned.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))
            pruned = dict(ordered[-_MAX_MEMORY_CACHE_ENTRIES:])
        _persistent_entries.clear()
        _persistent_entries.update(pruned)

        payload = json.dumps(pruned, ensure_ascii=False, indent=2)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".term_search_cache.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    except Exception:
        return


def _make_cache_key(
    provider_name: str,
    search_type: str,
    original: str,
    category: str,
    anchor_sig: str = "",
    hint_sig: str = "",
    *,
    num_results: int,
) -> tuple:
    if not anchor_sig and not hint_sig:
        return (provider_name, search_type, original, category, num_results)
    return (provider_name, search_type, original, category, anchor_sig, hint_sig, num_results)


def _persistent_key_str(cache_key: tuple) -> str:
    return json.dumps(list(cache_key), ensure_ascii=False)


def _read_cache(cache_key: tuple, *, use_persistent: bool) -> tuple[bool, str]:
    now = time.time()
    with _cache_lock:
        mem_entry = _description_cache.get(cache_key)
        if mem_entry is not None:
            if isinstance(mem_entry, tuple) and len(mem_entry) == 2:
                ts, summary = mem_entry
                ttl = _POSITIVE_CACHE_TTL_S if summary else _NEGATIVE_CACHE_TTL_S
                if float(ts or 0.0) > 0 and now - float(ts or 0.0) <= ttl:
                    return True, summary
                _description_cache.pop(cache_key, None)
            else:
                _description_cache.pop(cache_key, None)
        if use_persistent:
            _load_persistent_cache_locked()
            p_key = _persistent_key_str(cache_key)
            entry = _persistent_entries.get(p_key)
            if isinstance(entry, dict):
                summary = str(entry.get("summary") or "")
                ts = float(entry.get("ts") or 0.0)
                ttl = _POSITIVE_CACHE_TTL_S if summary else _NEGATIVE_CACHE_TTL_S
                if ts > 0 and now - ts <= ttl:
                    _description_cache[cache_key] = (ts, summary)
                    return True, summary
                _persistent_entries.pop(p_key, None)
    return False, ""


def _write_cache(cache_key: tuple, summary: str, *, use_persistent: bool) -> None:
    now = time.time()
    with _cache_lock:
        if cache_key not in _description_cache and len(_description_cache) >= _MAX_MEMORY_CACHE_ENTRIES:
            oldest_key = next(iter(_description_cache))
            _description_cache.pop(oldest_key, None)
        _description_cache[cache_key] = (now, summary)
        if use_persistent:
            _load_persistent_cache_locked()
            _persistent_entries[_persistent_key_str(cache_key)] = {
                "summary": summary,
                "ts": now,
            }
            _save_persistent_cache_locked()


async def _search_summary(
    provider,
    query: str,
    num_results: int,
    timeout: float,
    search_type: str,
    objective: str,
    *,
    original: str = "",
    category: str = "",
    context_terms: Sequence[str] = (),
    search_hint: str = "",
    allow_query_context_injection: bool = True,
) -> str:
    if hasattr(provider, "search_hybrid_ranked"):
        hybrid_kwargs: dict[str, Any] = {}
        if not allow_query_context_injection:
            if "allow_context_injection" in inspect.signature(provider.search_hybrid_ranked).parameters:
                hybrid_kwargs["allow_context_injection"] = False
        hybrid_timeout = (
            max(timeout * 3 + 5, timeout + 25)
            if str(getattr(provider, "mode", "") or "").lower() == "cascade"
            else timeout + 12
        )
        ranked = await asyncio.wait_for(
            provider.search_hybrid_ranked(
                query,
                original=original,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
                num_results=num_results,
                timeout=timeout,
                search_type=search_type,
                objective=objective,
                **hybrid_kwargs,
            ),
            timeout=hybrid_timeout,
        )
        if original:
            return summarize_ranked_search_results(
                ranked,
                term=original,
                context_terms=context_terms,
                search_hint=search_hint,
            )
        from ..search import summarize_search_results

        return summarize_search_results([res for _score, res, _text in ranked])

    if hasattr(provider, "search_hybrid"):
        hybrid_kwargs = {}
        if not allow_query_context_injection:
            if "allow_context_injection" in inspect.signature(provider.search_hybrid).parameters:
                hybrid_kwargs["allow_context_injection"] = False
        hybrid_timeout = (
            max(timeout * 3 + 5, timeout + 25)
            if str(getattr(provider, "mode", "") or "").lower() == "cascade"
            else timeout + 12
        )
        results = await asyncio.wait_for(
            provider.search_hybrid(
                query,
                original=original,
                category=category,
                context_terms=context_terms,
                search_hint=search_hint,
                num_results=num_results,
                timeout=timeout,
                search_type=search_type,
                objective=objective,
                **hybrid_kwargs,
            ),
            timeout=hybrid_timeout,
        )
    else:
        backend_name = str(getattr(provider, "name", "") or "").strip().lower()
        effective_query = (
            adapt_query_for_provider(
                backend_name,
                original=original or query,
                category=category,
                base_query=query,
                context_anchors=context_terms,
                search_hint=search_hint,
                allow_context_injection=allow_query_context_injection,
            )
            if backend_name and get_search_provider_spec(backend_name) is not None
            else query
        )
        results = await asyncio.wait_for(
            provider.search(
                effective_query,
                num_results=num_results,
                timeout=timeout,
                search_type=search_type,
                objective=objective,
            ),
            timeout=timeout + 5,
        )
    if original:
        return summarize_term_search_results(
            results,
            term=original,
            category=category,
            context_terms=context_terms,
            search_hint=search_hint,
        )
    # 兼容未传 original 的直接调用
    from ..search import summarize_search_results

    return summarize_search_results(results)


_HINT_STOPWORDS = frozenset(
    {
        "the", "and", "or", "of", "for", "with", "series", "god",
        "vol", "no", "part", "page", "info", "all", "new",
    }
)


def _sanitize_search_hint(
    original: str,
    search_hint: str,
    source_texts: Sequence[str] | None = None,
) -> str:
    """清理重复原词、中式泛职业词及无义英文停用词，避免把日系检索拉偏。"""
    hint_clean = _normalize_key_text(search_hint)
    if not hint_clean:
        return ""
    tokens = hint_clean.split()
    orig_alnum = re.sub(r"[\W_]+", "", original).casefold()
    orig_cf = _normalize_match_text(original)
    has_jp_ctx = bool(_JP_KANA_RE.search(original)) or (
        bool(source_texts) and any(_JP_KANA_RE.search(str(t or "")) for t in source_texts)
    )
    kept: list[str] = []
    for tok in tokens:
        tok_cf = tok.casefold()
        tok_alnum = re.sub(r"[\W_]+", "", tok).casefold()
        if tok_cf == orig_cf or (len(orig_alnum) >= 2 and tok_alnum == orig_alnum):
            continue
        if has_jp_ctx and (tok in _ZH_GENERIC_HINT_TERMS or tok_cf in _HINT_STOPWORDS):
            continue
        kept.append(tok)
    return " ".join(kept) if kept else ""


def _rank_anchors_for_term(
    original: str,
    base_anchors: Sequence[str],
    source_texts: Sequence[str] | None = None,
) -> list[str]:
    """为单个待查词将与其在同一句子/文本块共现的锚点排到最前。"""
    orig_match = _normalize_match_text(original)
    deduped: list[str] = []
    seen: set[str] = set()
    for anchor in base_anchors:
        clean = _normalize_key_text(anchor)
        if not clean:
            continue
        cf = clean.casefold()
        if cf == orig_match or cf in seen:
            continue
        if len(orig_match) >= 3 and (
            cf.startswith(orig_match + "/")
            or (orig_match in cf and len(cf) - len(orig_match) <= 2)
        ):
            continue
        seen.add(cf)
        deduped.append(clean)

    if not source_texts or len(deduped) <= 1:
        return deduped

    co_segments = [
        str(t or "") for t in source_texts if t and _mentions_term(str(t), original)
    ]
    if not co_segments:
        return deduped

    co_anchors = [a for a in deduped if any(_mentions_term(seg, a) for seg in co_segments)]
    other_anchors = [a for a in deduped if a not in co_anchors]
    return co_anchors + other_anchors


def _resolve_anchor_sig(original: str, context_anchors: Sequence[str]) -> str:
    """将影响查询与摘要评分的规范化锚点序列编码进缓存身份，防止同名长词/短词跨作品混用。"""
    orig_match = _normalize_match_text(original)
    sigs: list[str] = []
    seen: set[str] = set()
    for anchor in context_anchors:
        clean = _normalize_key_text(anchor)
        match = _normalize_match_text(clean)
        if clean and match != orig_match and match not in seen:
            seen.add(match)
            sigs.append(clean)
            if len(sigs) >= 4:
                break
    return json.dumps(sigs, ensure_ascii=False, separators=(",", ":")) if sigs else ""


async def _lookup_single_term(
    term: dict,
    *,
    provider: SearchProvider,
    provider_name: str,
    provider_cache_id: str = "",
    num_results: int,
    timeout: float,
    search_type: str,
    context_anchors: Sequence[str],
    use_persistent: bool,
    semaphore: asyncio.Semaphore,
    source_texts: Sequence[str] | None = None,
    logger=None,
    outcome_out: dict[str, str] | None = None,
) -> str:
    def _set_outcome(status: str, error: str = "") -> None:
        if outcome_out is not None:
            outcome_out["status"] = status
            outcome_out["error"] = error

    original = str(term.get("original") or "").strip()
    category = str(term.get("category") or "").strip()
    raw_hint = _normalize_key_text(term.get("search_hint") or "")
    search_hint = _sanitize_search_hint(original, raw_hint, source_texts=source_texts)
    term_anchors = _rank_anchors_for_term(original, context_anchors, source_texts=source_texts)
    objective = _build_objective(original, category)

    candidates = _build_query_candidates(
        original,
        category,
        search_hint=search_hint,
        context_anchors=term_anchors,
    )
    if not candidates:
        _set_outcome("no_result")
        return ""

    primary_query, primary_hinted = candidates[0]
    fallback_query = candidates[-1][0] if len(candidates) > 1 else ""
    if len(candidates) >= 3 and (
        (_is_ambiguous_short_term(original) and (search_hint or term_anchors))
        or len(search_hint.split()) >= 2
    ):
        # 优先试带语境/多词提示的查询，未命中则保留干净次选（短领域词/同类别或裸词），总请求最多 2 次
        fallback_query = candidates[1][0] if candidates[1][0] != primary_query else candidates[-1][0]

    # 对 Wikipedia 等百科单源，若适配后的首选与兜底 Query 完全相同，跳过冗余二次请求
    backend_name = str(getattr(provider, "name", "") or "").strip().lower()
    if (
        not hasattr(provider, "search_hybrid")
        and backend_name
        and get_search_provider_spec(backend_name) is not None
        and fallback_query
    ):
        eff_primary = adapt_query_for_provider(
            backend_name,
            original=original,
            category=category,
            base_query=primary_query,
            context_anchors=term_anchors,
            search_hint=search_hint,
        )
        eff_fallback = adapt_query_for_provider(
            backend_name,
            original=original,
            category=category,
            base_query=fallback_query,
            context_anchors=term_anchors,
            search_hint=search_hint,
            allow_context_injection=False,
        )
        if eff_primary.casefold() == eff_fallback.casefold():
            fallback_query = ""

    anchor_sig = _resolve_anchor_sig(original, term_anchors)
    effective_cache_provider = provider_cache_id or get_provider_cache_identity(
        provider, fallback_name=provider_name
    )
    cache_key = _make_cache_key(
        effective_cache_provider,
        search_type,
        original,
        category,
        anchor_sig=anchor_sig,
        hint_sig=search_hint,
        num_results=num_results,
    )

    hit, cached = _read_cache(cache_key, use_persistent=use_persistent)
    if hit:
        if cached:
            term["description"] = cached
            term["description_source"] = "search"
        _set_outcome("enriched" if cached else "no_result")
        return cached

    summary = ""
    fallback_failed = False
    fallback_err = ""
    _search_exc_types = (
        SearchProviderError,
        httpx.HTTPError,
        TimeoutError,
        asyncio.TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
    )
    async with semaphore:
        try:
            summary = await _search_summary(
                provider,
                primary_query,
                num_results,
                timeout,
                search_type,
                objective,
                original=original,
                category=category,
                context_terms=term_anchors,
                search_hint=search_hint,
            )
        except asyncio.CancelledError:
            raise
        except _search_exc_types as exc:
            err = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
            if logger:
                logger.warning(f"Term search failed for '{original}': {err}")
            _set_outcome("failed", err)
            return ""

        if primary_hinted and (not summary or not _mentions_term(summary, original)) and fallback_query and fallback_query != primary_query:
            try:
                fallback = await _search_summary(
                    provider,
                    fallback_query,
                    num_results,
                    timeout,
                    search_type,
                    objective,
                    original=original,
                    category=category,
                    context_terms=term_anchors,
                    search_hint=search_hint,
                    allow_query_context_injection=False,
                )
            except asyncio.CancelledError:
                raise
            except _search_exc_types as exc:
                fallback = ""
                fallback_failed = True
                fallback_err = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
                if logger:
                    logger.warning(f"Term search fallback failed for '{original}': {fallback_err}")
            if fallback and _mentions_term(fallback, original):
                summary = fallback
                if logger:
                    logger.info(
                        f"[TERM SEARCH] {original}: category query missed the term, used bare fallback"
                    )
            else:
                summary = ""
                if not fallback_failed and logger:
                    logger.info(
                        f"[TERM SEARCH] {original}: no query summary mentions the term, skipped"
                    )

    if summary and not _mentions_term(summary, original):
        summary = ""

    if fallback_failed and not summary:
        _set_outcome("failed", fallback_err)
        return ""

    # 成功与明确无效/未命中均写入缓存（传输异常失败保持可重试，不写负缓存）
    _write_cache(cache_key, summary, use_persistent=use_persistent)
    if summary:
        term["description"] = summary
        term["description_source"] = "search"
        if logger:
            logger.info(f"[TERM SEARCH] {original} -> {summary}")
    _set_outcome("enriched" if summary else "no_result")
    return summary


def _instantiate_runtime_search_provider(
    provider_name: str,
    *,
    runtime_config: Any = None,
) -> SearchProvider | None:
    allow_server_keys = bool(getattr(runtime_config, "_allow_server_api_keys", True))
    overrides = getattr(runtime_config, "_runtime_api_overrides", None)
    search_overrides = overrides.get("search") if isinstance(overrides, dict) else None
    params = inspect.signature(get_search_provider).parameters
    kwargs: dict[str, Any] = {}
    if "allow_server_env_keys" in params:
        kwargs["allow_server_env_keys"] = allow_server_keys
    if "runtime_overrides" in params:
        kwargs["runtime_overrides"] = search_overrides
    return get_search_provider(provider_name, **kwargs)


def _build_phase2_anchors_for_term(
    original: str,
    *,
    prompt_anchors: Sequence[str],
    phase1_discoveries: Sequence[tuple[str, str, list[str]]],
    source_texts: Sequence[str] | None,
) -> list[str]:
    """为单个阶段二短词构造专属消歧锚点：优先使用直接提及该词的阶段一发现，不混用无关短词的发现。"""
    orig_match = _normalize_match_text(original)
    direct_anchors: list[str] = []
    fallback_anchors: list[str] = []
    seen_direct: set[str] = set()
    seen_fallback: set[str] = set()

    def _push_unique(bucket: list[str], seen: set[str], value: str) -> None:
        clean = _normalize_key_text(value)
        match = _normalize_match_text(clean)
        if clean and match != orig_match and match not in seen:
            seen.add(match)
            bucket.append(clean)

    for rep_orig, rep_summary, summary_anchors in phase1_discoveries:
        if _mentions_term(rep_summary, original):
            _push_unique(direct_anchors, seen_direct, rep_orig)
            for s_anchor in summary_anchors:
                _push_unique(direct_anchors, seen_direct, s_anchor)
        else:
            _push_unique(fallback_anchors, seen_fallback, rep_orig)

    combined: list[str] = list(direct_anchors)
    seen_all = {_normalize_match_text(a) for a in combined}
    for item in prompt_anchors:
        _push_unique(combined, seen_all, item)
    if not direct_anchors:
        for item in fallback_anchors:
            if len(combined) >= 3:
                break
            _push_unique(combined, seen_all, item)

    return _rank_anchors_for_term(original, combined, source_texts=source_texts)[:3]


async def enrich_terms_with_search(
    new_terms,
    translator_config,
    logger=None,
    *,
    provider: SearchProvider | None = None,
    custom_prompt_json: dict | None = None,
    source_texts: Sequence[str] | None = None,
    runtime_config: Any = None,
    term_outcomes: dict[int, dict[str, str]] | None = None,
) -> list:
    """为缺少 description 的新词条并发补充联网检索摘要。

    检索失败只记录日志，绝不中断翻译流程。
    """
    if not new_terms:
        return new_terms

    enabled_flag = getattr(translator_config, "term_search_enabled", None)
    if enabled_flag is False:
        return new_terms

    provider_name = str(
        _config_value(translator_config, "term_search_provider", "") or ""
    ).strip().lower()
    if enabled_flag is True and not provider_name:
        provider_name = DEFAULT_SEARCH_PROVIDER
    if not provider_name:
        return new_terms

    provider_was_explicit = provider is not None
    if provider is None:
        provider = _instantiate_runtime_search_provider(
            provider_name, runtime_config=runtime_config
        )
    if provider is None:
        if logger:
            logger.warning(f"Unknown term search provider: {provider_name}")
        return new_terms
    if not provider.is_configured():
        if logger and provider_name not in _warned_unconfigured_providers:
            _warned_unconfigured_providers.add(provider_name)
            logger.warning(
                f"Term search provider '{provider_name}' is not configured; set its API key in API Management."
            )
        return new_terms

    max_terms = max(_to_int(_config_value(translator_config, "term_search_max_terms", 5), 5), 0)
    num_results = max(_to_int(_config_value(translator_config, "term_search_max_results", 3), 3), 1)
    timeout = max(_to_float(_config_value(translator_config, "term_search_timeout", 15.0), 15.0), 1.0)
    search_type = str(
        _config_value(translator_config, "term_search_type", DEFAULT_SEARCH_TYPE) or ""
    ).strip().lower()
    if search_type not in SEARCH_TYPES:
        search_type = DEFAULT_SEARCH_TYPE

    exclude_batch_terms = {
        _normalize_match_text(t.get("original"))
        for t in new_terms
        if isinstance(t, dict) and str(t.get("original") or "").strip()
    }
    prompt_anchors, existing_originals, page_local_count = _extract_prompt_context(
        custom_prompt_json,
        source_texts,
        exclude_terms=exclude_batch_terms,
    )
    use_persistent = not provider_was_explicit
    cache_provider_id = get_provider_cache_identity(provider, fallback_name=provider_name)

    # 筛选待查词条：按 (category, original) 识别已收录项；待阶段二消歧的短词延后查缓存
    phase1_grouped: dict[tuple[str, str, str, str], list[dict]] = {}
    phase1_keys: list[tuple[str, str, str, str]] = []
    phase1_key_order: dict[tuple[str, str, str, str], int] = {}
    cached_phase1_discoveries: list[tuple[int, str, str]] = []
    phase2_candidates: list[dict] = []

    for term_idx, term in enumerate(new_terms):
        if not isinstance(term, dict):
            continue
        original = str(term.get("original") or "").strip()
        if not original or str(term.get("description") or "").strip():
            continue
        norm_orig = _normalize_match_text(original)
        category = str(term.get("category") or "").strip()
        if existing_originals and (category.casefold(), norm_orig) in existing_originals:
            continue
        search_hint = _sanitize_search_hint(
            original,
            _normalize_key_text(term.get("search_hint") or ""),
            source_texts=source_texts,
        )
        if _is_ambiguous_short_term(original) and page_local_count == 0 and not search_hint:
            phase2_candidates.append(term)
            continue

        term_anchors = _rank_anchors_for_term(original, prompt_anchors, source_texts=source_texts)
        anchor_sig = _resolve_anchor_sig(original, term_anchors)
        base_cache_key = _make_cache_key(
            cache_provider_id,
            search_type,
            original,
            category,
            anchor_sig=anchor_sig,
            hint_sig=search_hint,
            num_results=num_results,
        )
        hit, cached = _read_cache(base_cache_key, use_persistent=use_persistent)
        if hit:
            if cached:
                term["description"] = cached
                term["description_source"] = "search"
                cached_phase1_discoveries.append((term_idx, original, cached))
            if term_outcomes is not None:
                term_outcomes[id(term)] = {
                    "status": "enriched" if cached else "no_result",
                    "error": "",
                }
            continue

        group_key = (norm_orig, category.casefold(), anchor_sig, search_hint.casefold())
        if group_key not in phase1_grouped:
            if len(phase1_keys) >= max_terms:
                continue
            phase1_grouped[group_key] = []
            phase1_keys.append(group_key)
            phase1_key_order[group_key] = term_idx
        phase1_grouped[group_key].append(term)

    # 若既无阶段一强词查词也无已缓存强词发现，阶段二短词退化为一轮常规查询（不浪费轮次）
    if not phase1_keys and not cached_phase1_discoveries and phase2_candidates:
        for term in phase2_candidates:
            original = str(term.get("original") or "").strip()
            category = str(term.get("category") or "").strip()
            norm_orig = _normalize_match_text(original)
            term_anchors = _rank_anchors_for_term(original, prompt_anchors, source_texts=source_texts)
            anchor_sig = _resolve_anchor_sig(original, term_anchors)
            base_cache_key = _make_cache_key(
                cache_provider_id,
                search_type,
                original,
                category,
                anchor_sig=anchor_sig,
                hint_sig="",
                num_results=num_results,
            )
            hit, cached = _read_cache(base_cache_key, use_persistent=use_persistent)
            if hit:
                if cached:
                    term["description"] = cached
                    term["description_source"] = "search"
                if term_outcomes is not None:
                    term_outcomes[id(term)] = {
                        "status": "enriched" if cached else "no_result",
                        "error": "",
                    }
                continue
            group_key = (norm_orig, category.casefold(), anchor_sig, "")
            if group_key not in phase1_grouped:
                if len(phase1_keys) >= max_terms:
                    continue
                phase1_grouped[group_key] = []
                phase1_keys.append(group_key)
            phase1_grouped[group_key].append(term)
        phase2_candidates = []

    if not phase1_keys and not phase2_candidates:
        return new_terms

    total_budget = max(len(phase1_keys), len(phase2_candidates), 1)
    semaphore = asyncio.Semaphore(min(_SEARCH_CONCURRENCY_LIMIT, total_budget))

    async def _run_group_batch(
        keys: list[tuple[str, str, str, str]],
        grouped: dict[tuple[str, str, str, str], list[dict]],
        anchors_by_key: dict[tuple[str, str, str, str], list[str]],
    ) -> list[tuple[tuple[str, str, str, str], str, str]]:
        if not keys:
            return []
        accepts_outcome_out = "outcome_out" in inspect.signature(_lookup_single_term).parameters
        outcome_boxes: list[dict[str, str]] = [{} for _ in keys]
        coros = []
        for key, out_box in zip(keys, outcome_boxes):
            extra_kwargs = {"outcome_out": out_box} if accepts_outcome_out else {}
            coros.append(
                _lookup_single_term(
                    grouped[key][0],
                    provider=provider,
                    provider_name=provider_name,
                    provider_cache_id=cache_provider_id,
                    num_results=num_results,
                    timeout=timeout,
                    search_type=search_type,
                    context_anchors=anchors_by_key[key],
                    use_persistent=use_persistent,
                    semaphore=semaphore,
                    source_texts=source_texts,
                    logger=logger,
                    **extra_kwargs,
                )
            )
        # 始终等待同组全部协程完成后再返回或继续下一批，避免在途任务泄漏污染缓存/耗时
        raw_results = await asyncio.gather(*coros, return_exceptions=True)
        discovered_pairs: list[tuple[tuple[str, str, str, str], str, str]] = []
        cancelled_exc: asyncio.CancelledError | None = None
        for key, raw_res, out_box in zip(keys, raw_results, outcome_boxes):
            rep = grouped[key][0]
            rep_orig = str(rep.get("original") or "").strip()
            if isinstance(raw_res, asyncio.CancelledError):
                if cancelled_exc is None:
                    cancelled_exc = raw_res
                continue
            if isinstance(raw_res, BaseException):
                err = (
                    f"{type(raw_res).__name__}: {raw_res}"
                    if str(raw_res).strip()
                    else type(raw_res).__name__
                )
                if logger:
                    logger.warning(f"Term search failed for '{rep_orig}': {err}")
                if term_outcomes is not None:
                    for item in grouped[key]:
                        term_outcomes[id(item)] = {"status": "failed", "error": err}
                continue

            summary = str(raw_res or "")
            resolved_status = out_box.get("status") or ("enriched" if summary else "no_result")
            resolved_error = out_box.get("error", "")
            if summary:
                for dup_term in grouped[key][1:]:
                    dup_term["description"] = summary
                    dup_term["description_source"] = "search"
                discovered_pairs.append((key, rep_orig, summary))
            if term_outcomes is not None:
                for item in grouped[key]:
                    term_outcomes[id(item)] = {
                        "status": resolved_status,
                        "error": resolved_error,
                    }
        if cancelled_exc is not None:
            raise cancelled_exc
        return discovered_pairs

    phase1_results = await _run_group_batch(
        phase1_keys,
        phase1_grouped,
        {k: prompt_anchors for k in phase1_keys},
    )

    if phase2_candidates:
        merged_phase1 = sorted(
            [
                *cached_phase1_discoveries,
                *(
                    (phase1_key_order.get(key, len(new_terms)), orig, summ)
                    for key, orig, summ in phase1_results
                    if summ
                ),
            ],
            key=lambda entry: entry[0],
        )
        phase1_discoveries = [
            (orig, summ, _extract_source_text_anchors([summ], limit=2))
            for _pos, orig, summ in merged_phase1
            if summ
        ]
        remaining_budget = max(max_terms - len(phase1_keys), 0)
        phase2_grouped: dict[tuple[str, str, str, str], list[dict]] = {}
        phase2_keys: list[tuple[str, str, str, str]] = []
        phase2_anchors_by_key: dict[tuple[str, str, str, str], list[str]] = {}

        for term in phase2_candidates:
            original = str(term.get("original") or "").strip()
            category = str(term.get("category") or "").strip()
            norm_orig = _normalize_match_text(original)
            term_anchors = _build_phase2_anchors_for_term(
                original,
                prompt_anchors=prompt_anchors,
                phase1_discoveries=phase1_discoveries,
                source_texts=source_texts,
            )
            anchor_sig = _resolve_anchor_sig(original, term_anchors)
            p2_cache_key = _make_cache_key(
                cache_provider_id,
                search_type,
                original,
                category,
                anchor_sig=anchor_sig,
                hint_sig="",
                num_results=num_results,
            )
            hit, cached = _read_cache(p2_cache_key, use_persistent=use_persistent)
            if hit:
                if cached:
                    term["description"] = cached
                    term["description_source"] = "search"
                if term_outcomes is not None:
                    term_outcomes[id(term)] = {
                        "status": "enriched" if cached else "no_result",
                        "error": "",
                    }
                continue

            group_key = (norm_orig, category.casefold(), anchor_sig, "")
            if group_key not in phase2_grouped:
                if len(phase2_keys) >= remaining_budget:
                    continue
                phase2_grouped[group_key] = []
                phase2_keys.append(group_key)
                phase2_anchors_by_key[group_key] = term_anchors
            phase2_grouped[group_key].append(term)

        await _run_group_batch(phase2_keys, phase2_grouped, phase2_anchors_by_key)

    return new_terms
