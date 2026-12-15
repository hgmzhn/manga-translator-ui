"""多搜索引擎术语检索统一评测脚本。

支持单源评测、多源横向对比、作品上下文消歧、批内两阶段协同评测以及历史报告离线重评分。

用法示例:
    # 生产链路评测（Exa / Tavily / Serper / Wikipedia）
    .venv/Scripts/python.exe test/eval_term_search.py --provider exa
    .venv/Scripts/python.exe test/eval_term_search.py --provider wikipedia --limit 10
    .venv/Scripts/python.exe test/eval_term_search.py --provider all --limit 10

    # 带作品上下文锚点测消歧效果，或 --mode batch 测同页批内 Phase 1 -> Phase 2 协同
    .venv/Scripts/python.exe test/eval_term_search.py --provider exa --with-context
    .venv/Scripts/python.exe test/eval_term_search.py --provider tavily --mode batch

    # 双策略对比：裸词 vs 类别上下文 vs 带作品锚点消歧
    .venv/Scripts/python.exe test/eval_term_search.py --provider exa --compare

    # 离线用 v2 语义评分规则重评分已有报告（不调用任何 API）
    .venv/Scripts/python.exe test/eval_term_search.py --rescore result/term_search_eval_xxx.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from term_search_scoring import score_description, summarize_eval_metrics  # noqa: E402

DATASET_PATH = ROOT / "test" / "data" / "term_search_dataset.json"
REPORT_DIR = ROOT / "result"

BARE_TEMPLATE = "{original}"


def _category_templates() -> dict[str, str]:
    from manga_translator.translators.term_search import CATEGORY_QUERY_HINTS

    return {
        category: f"{{original}} {hint}" for category, hint in CATEGORY_QUERY_HINTS.items()
    }


class _CollectLogger:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    def info(self, message):
        self.messages.append(("info", str(message)))

    def warning(self, message):
        self.messages.append(("warning", str(message)))

    def last_warning(self) -> str:
        for level, message in reversed(self.messages):
            if level == "warning":
                return message
        return ""


def _load_dotenv() -> None:
    env_path = ROOT / ".env"
    if env_path.exists():
        from dotenv import dotenv_values

        for key, value in dotenv_values(env_path, encoding="utf-8").items():
            if value is not None and key not in os.environ:
                os.environ[key] = value

    # 同步只读读取 config/config.json 中的系统代理开关，与主程序联网环境保持一致
    cfg_path = ROOT / "config" / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            use_proxy = bool(((cfg.get("app") or {}) if isinstance(cfg, dict) else {}).get("use_system_proxy"))
            if use_proxy:
                from manga_translator.utils.system_proxy import set_system_proxy_enabled

                set_system_proxy_enabled(True)
        except Exception:
            pass


def _load_dataset(dataset_path: Path = DATASET_PATH) -> dict:
    return json.loads(dataset_path.read_text(encoding="utf-8"))


def _dataset_index(dataset: dict) -> dict[str, dict]:
    return {
        str(term.get("original") or ""): term
        for term in (dataset.get("terms") or [])
        if term.get("original")
    }


def _load_terms(
    *,
    limit: int = 0,
    bucket: str = "",
    category: str = "",
    dataset_path: Path = DATASET_PATH,
) -> list[dict]:
    terms = list(_load_dataset(dataset_path).get("terms") or [])
    if bucket:
        terms = [t for t in terms if str(t.get("bucket") or "").lower() == bucket.lower()]
    if category:
        terms = [t for t in terms if str(t.get("category") or "").lower() == category.lower()]
    return terms[:limit] if limit > 0 else terms


def _apply_score(record: dict, spec: dict | None = None) -> None:
    spec = spec or {}
    expected_signals = record.get("expected_signals") or spec.get("expected_signals") or []
    forbidden_signals = record.get("forbidden_signals") or spec.get("forbidden_signals") or []
    context_terms = record.get("context_terms") or spec.get("context_terms") or []
    expected_behavior = record.get("expected_behavior") or spec.get("expected_behavior") or "enrich"

    if not record.get("bucket") and spec.get("bucket"):
        record["bucket"] = spec.get("bucket")
    if expected_behavior and not record.get("expected_behavior"):
        record["expected_behavior"] = expected_behavior

    record["score"] = score_description(
        record.get("original", ""),
        record.get("translations") or spec.get("translations") or [],
        record.get("category") or spec.get("category") or "",
        record.get("description", ""),
        expected_signals=expected_signals,
        forbidden_signals=forbidden_signals,
        context_terms=context_terms,
        expected_behavior=expected_behavior,
        status=str(record.get("status") or ""),
    )


def _render_query(template: str, term: dict) -> str:
    translations = term.get("translations") or [""]
    context_terms = term.get("context_terms") or []
    try:
        query = template.format(
            original=term.get("original", ""),
            category=term.get("category", ""),
            translation=translations[0],
            context=context_terms[0] if context_terms else "",
        )
    except (KeyError, IndexError):
        query = term.get("original", "")
    return query.strip() or str(term.get("original") or "")


def _print_summary(records: list[dict], elapsed: float | None = None) -> None:
    metrics = summarize_eval_metrics(records)
    tiers = {"high": [], "mid": [], "low": []}
    for record in records:
        tiers[record["score"]["tier"]].append(record)

    print("\n=== 评测汇总 ===")
    summary_line = (
        f"词条: {metrics['total']}  有结果: {metrics['enriched_count']}  "
        f"平均分: {metrics['avg_score']:.1f}  "
        f"耗时 P50/P95: {metrics['p50_duration_s']:.2f}s / {metrics['p95_duration_s']:.2f}s"
    )
    batch_avg = metrics.get("batch_avg_duration_s")
    amortized_avg = metrics.get("amortized_avg_duration_s", 0.0)
    if batch_avg is None:
        summary_line += f"  批次均耗: 不可用 (均摊: {amortized_avg:.2f}s/词)"
    elif batch_avg or amortized_avg:
        summary_line += (
            f"  批次均耗: {batch_avg:.2f}s "
            f"(均摊: {amortized_avg:.2f}s/词)"
        )
    print(summary_line)
    if elapsed is not None:
        print(f"总耗时: {elapsed:.1f}s")

    names = {"high": "高分段(>=65)", "mid": "中分段(35-64)", "low": "低分段(<35)"}
    for tier in ("high", "mid", "low"):
        items = tiers[tier]
        if not items:
            print(f"{names[tier]}: 0")
            continue
        detail = ", ".join(
            f"{r['original']}({r['score']['value']}:{r['score']['verdict']})" for r in items
        )
        print(f"{names[tier]}: {len(items)} -> {detail}")

    print("\n=== v2 质量与消歧指标 ===")
    print(
        f"高分段精确率: {metrics['precision_at_high']:.0%} "
        f"(误判/噪声混入高分: {metrics['wrong_in_high']}/{metrics['high_count']})  "
        f"全集错配数: {metrics['wrong_entity_count']}"
    )
    if metrics["disambiguation_total"]:
        print(
            f"同名/跨作品消歧准确率: {metrics['disambiguation_accuracy']:.0%} "
            f"({metrics['disambiguation_accurate']}/{metrics['disambiguation_total']})"
        )
    if metrics["negative_control_total"]:
        print(
            f"负样本噪声防御率: {metrics['negative_control_pass_rate']:.0%} "
            f"({metrics['negative_control_passed']}/{metrics['negative_control_total']})"
        )
    if metrics["by_bucket"]:
        print("\n=== 分桶统计 ===")
        for bucket, stats in metrics["by_bucket"].items():
            print(
                f"  {bucket:<26} count={stats['count']:<2} avg={stats['avg_score']:>5.1f} "
                f"high={stats['high']:<2} wrong_entity={stats['wrong_entity']}"
            )


def _write_report(report: dict, prefix: str) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    for suffix_idx in range(1000):
        suffix = "" if suffix_idx == 0 else f"_{suffix_idx:02d}"
        candidate = REPORT_DIR / f"{prefix}_{stamp}{suffix}.json"
        try:
            with candidate.open("x", encoding="utf-8") as fh:
                fh.write(payload)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError(f"Unable to allocate unique report path for prefix {prefix!r}")


def _build_record(
    item: dict,
    *,
    query: str,
    objective: str = "",
    status: str,
    description: str,
    duration: float | None = None,
    batch_duration: float | None = None,
    amortized_duration: float | None = None,
    batch_id: str | None = None,
    note: str = "",
) -> dict:
    record = {
        "id": item.get("id", ""),
        "original": str(item.get("original") or "").strip(),
        "category": item.get("category", ""),
        "bucket": item.get("bucket", ""),
        "work_context": item.get("work_context", ""),
        "translations": item.get("translations") or [],
        "expected": item.get("expected", ""),
        "expected_behavior": item.get("expected_behavior", "enrich"),
        "query": query,
        "objective": objective,
        "status": status,
        "description": description,
        "duration_s": round(duration, 2) if duration is not None else None,
        "note": note,
    }
    if batch_id:
        record["batch_id"] = batch_id
    if batch_duration is not None:
        record["batch_duration_s"] = round(batch_duration, 2)
    if amortized_duration is not None:
        record["amortized_duration_s"] = round(amortized_duration, 2)
    _apply_score(record, item)
    return record


async def _run_raw_strategy(
    provider,
    terms: list[dict],
    template_for,
    num_results: int,
    timeout: float,
    search_type: str,
    label: str,
) -> list[dict]:
    from manga_translator.search import summarize_term_search_results

    records = []
    for index, item in enumerate(terms, 1):
        original = str(item.get("original") or "").strip()
        query = _render_query(template_for(item), item)
        started = time.perf_counter()
        description = ""
        error = ""
        try:
            results = await asyncio.wait_for(
                provider.search(
                    query,
                    num_results=num_results,
                    timeout=timeout,
                    search_type=search_type,
                ),
                timeout=timeout + 5,
            )
            description = summarize_term_search_results(
                results,
                term=original,
                category=str(item.get("category") or ""),
                context_terms=item.get("context_terms") or (),
                search_hint=str(item.get("search_hint") or ""),
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        duration = time.perf_counter() - started

        if description:
            status = "enriched"
        elif error:
            status = "failed"
        else:
            status = "no_result"

        record = _build_record(
            item,
            query=query,
            status=status,
            description=description,
            duration=duration,
            note=error,
        )
        records.append(record)

        preview = description[:50].replace("\n", " ")
        detail = f" {preview}..." if preview else f" [{error[:80]}]"
        print(
            f"[{label}] [{index}/{len(terms)}] score={record['score']['value']:>3} "
            f"({record['score']['verdict']}) {duration:5.2f}s {query}{detail}"
        )
    return records


def _build_custom_prompt_from_item(item: dict) -> dict | None:
    work_context = str(item.get("work_context") or "").strip()
    anchors = [str(a).strip() for a in (item.get("context_terms") or []) if str(a).strip()]
    if not work_context and not anchors:
        return None
    prompt: dict = {}
    if work_context:
        prompt["project_data"] = {"title": work_context}
    if anchors:
        prompt["glossary"] = {
            "Item": [{"original": anchor, "translation": anchor} for anchor in anchors]
        }
    return prompt


async def _run_prod_eval(
    provider_name: str,
    terms: list[dict],
    *,
    num_results: int,
    timeout: float,
    search_type: str,
    with_context: bool,
    use_cache: bool,
    concurrency: int = 1,
) -> list[dict]:
    from manga_translator.search import adapt_query_for_provider, get_search_provider_spec
    from manga_translator.translators import term_search as ts_mod

    config = SimpleNamespace(
        term_search_provider=provider_name,
        term_search_type=search_type,
        term_search_max_terms=max(len(terms), 10),
        term_search_max_results=num_results,
        term_search_timeout=timeout,
    )

    spec = get_search_provider_spec(provider_name)
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def _eval_one(index: int, item: dict) -> dict:
        original = str(item.get("original") or "").strip()
        logger = _CollectLogger()
        term_payload: dict = {
            "original": original,
            "category": item.get("category", ""),
        }
        if with_context and item.get("search_hint"):
            term_payload["search_hint"] = item["search_hint"]
        custom_prompt = _build_custom_prompt_from_item(item) if with_context else None
        anchors = item.get("context_terms") or () if with_context else ()
        candidates = ts_mod._build_query_candidates(
            original,
            str(item.get("category") or ""),
            search_hint=str(term_payload.get("search_hint") or ""),
            context_anchors=anchors,
        )
        base_query = candidates[0][0] if candidates else original
        primary_query = (
            adapt_query_for_provider(
                provider_name,
                original=original,
                category=str(item.get("category") or ""),
                base_query=base_query,
                context_anchors=anchors,
                search_hint=str(term_payload.get("search_hint") or ""),
            )
            if spec is not None and not spec.is_hybrid
            else base_query
        )
        objective = ts_mod._build_objective(original, item.get("category"))
        async with sem:
            started = time.perf_counter()
            error = ""
            try:
                await ts_mod.enrich_terms_with_search(
                    [term_payload],
                    config,
                    logger,
                    custom_prompt_json=custom_prompt,
                )
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            duration = time.perf_counter() - started

        description = str(term_payload.get("description") or "").strip()
        if description:
            status = "enriched"
        elif error or logger.last_warning():
            status = "failed"
        else:
            status = "no_result"

        record = _build_record(
            item,
            query=primary_query,
            objective=objective,
            status=status,
            description=description,
            duration=duration,
            note=error or logger.last_warning(),
        )
        preview = description[:55].replace("\n", " ")
        detail = f" {preview}..." if preview else f" [{record['note'][:90]}]"
        print(
            f"[{provider_name}] [{index}/{len(terms)}] score={record['score']['value']:>3} "
            f"({record['score']['verdict']}) {duration:5.2f}s {original}{detail}"
        )
        return record

    records: list[dict] = []
    # 默认评测模式隔离持久化缓存，避免跨次运行命中旧缓存失真
    prev_cache_enabled = ts_mod._PERSISTENT_CACHE_ENABLED
    prev_cache_path = ts_mod._PERSISTENT_CACHE_PATH
    with tempfile.TemporaryDirectory() as tmp_dir:
        if not use_cache:
            ts_mod._description_cache.clear()
            ts_mod._PERSISTENT_CACHE_ENABLED = False
            ts_mod._PERSISTENT_CACHE_PATH = os.path.join(tmp_dir, "eval_cache.json")
        try:
            records = list(
                await asyncio.gather(
                    *[_eval_one(idx, item) for idx, item in enumerate(terms, 1)]
                )
            )
        finally:
            ts_mod._PERSISTENT_CACHE_ENABLED = prev_cache_enabled
            ts_mod._PERSISTENT_CACHE_PATH = prev_cache_path
            if not use_cache:
                ts_mod._description_cache.clear()
                ts_mod._persistent_entries.clear()
                ts_mod._persistent_loaded = False
    return records


async def _run_batch_eval(
    provider_name: str,
    terms: list[dict],
    *,
    num_results: int,
    timeout: float,
    search_type: str,
) -> list[dict]:
    """按 batch_group 分组调用 enrich_terms_with_search，验证同页并发 + 两阶段锚点协同。"""
    from manga_translator.translators import term_search as ts_mod

    groups: dict[str, list[dict]] = {}
    for item in terms:
        group_name = str(item.get("batch_group") or f"_single_{item.get('original')}")
        groups.setdefault(group_name, []).append(item)

    prev_cache_enabled = ts_mod._PERSISTENT_CACHE_ENABLED
    prev_cache_path = ts_mod._PERSISTENT_CACHE_PATH
    records: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        ts_mod._description_cache.clear()
        ts_mod._PERSISTENT_CACHE_ENABLED = False
        ts_mod._PERSISTENT_CACHE_PATH = os.path.join(tmp_dir, "eval_batch_cache.json")
        try:
            for batch_idx, (group_name, group_items) in enumerate(groups.items(), 1):
                batch_id = f"batch_{batch_idx}:{group_name}"
                logger = _CollectLogger()
                payloads = [
                    {
                        "original": str(it.get("original") or "").strip(),
                        "category": it.get("category", ""),
                    }
                    for it in group_items
                ]
                cfg = SimpleNamespace(
                    term_search_provider=provider_name,
                    term_search_type=search_type,
                    term_search_max_terms=max(len(payloads), 5),
                    term_search_max_results=num_results,
                    term_search_timeout=timeout,
                )
                started = time.perf_counter()
                error = ""
                outcomes: dict[int, dict[str, str]] = {}
                try:
                    await ts_mod.enrich_terms_with_search(
                        payloads,
                        cfg,
                        logger,
                        term_outcomes=outcomes,
                    )
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                batch_duration = time.perf_counter() - started
                amortized_duration = batch_duration / max(len(group_items), 1)
                for item, payload in zip(group_items, payloads):
                    desc = str(payload.get("description") or "").strip()
                    outcome = outcomes.get(id(payload)) or {}
                    outcome_status = outcome.get("status", "")
                    outcome_error = outcome.get("error", "")
                    if desc:
                        status = "enriched"
                    elif outcome_status == "failed" or error:
                        status = "failed"
                    else:
                        status = "no_result"
                    note = outcome_error or error or ("" if status == "no_result" else logger.last_warning())
                    record = _build_record(
                        item,
                        query=f"[batch:{group_name}] {payload['original']}",
                        status=status,
                        description=desc,
                        duration=None,
                        batch_duration=batch_duration,
                        amortized_duration=amortized_duration,
                        batch_id=batch_id,
                        note=note,
                    )
                    records.append(record)
                    detail = f" [{note[:60]}]" if status == "failed" and note else ""
                    print(
                        f"[{provider_name}:batch:{group_name}] {payload['original']} "
                        f"status={status} score={record['score']['value']:>3} ({record['score']['verdict']}) "
                        f"batch_t={batch_duration:.2f}s{detail}"
                    )
        finally:
            ts_mod._PERSISTENT_CACHE_ENABLED = prev_cache_enabled
            ts_mod._PERSISTENT_CACHE_PATH = prev_cache_path
            ts_mod._description_cache.clear()
            ts_mod._persistent_entries.clear()
            ts_mod._persistent_loaded = False
    return records


def _compare_strategies(bare: list[dict], category: list[dict], context_records: list[dict] | None = None) -> dict:
    bare_stats = summarize_eval_metrics(bare)
    cat_stats = summarize_eval_metrics(category)
    ctx_stats = summarize_eval_metrics(context_records) if context_records is not None else None

    print("\n=== 策略对比 ===")
    display_rows = [("裸词", bare_stats), ("类别提示", cat_stats)]
    if ctx_stats is not None:
        display_rows.append(("类别+上下文消歧", ctx_stats))
    for name, stats in display_rows:
        print(
            f"{name:<14}: 平均分 {stats['avg_score']:>5.1f}  "
            f"高分段 {stats['high_count']}/{stats['total']}  "
            f"高分精确率 {stats['precision_at_high']:.0%}  "
            f"消歧准确率 {stats['disambiguation_accuracy']:.0%}  "
            f"误判进高分 {stats['wrong_in_high']}"
        )
    return {"bare": bare_stats, "category": cat_stats, "context": ctx_stats}


def _compare_providers_summary(provider_reports: dict[str, dict]) -> None:
    print("\n=== 多 Provider 横向对比 ===")
    for name, data in provider_reports.items():
        m = data["metrics"]
        print(
            f"{name:<12}: 平均分 {m['avg_score']:>5.1f}  "
            f"高分段 {m['high_count']}/{m['total']}  "
            f"高分精确率 {m['precision_at_high']:.0%}  "
            f"消歧 {m['disambiguation_accuracy']:.0%}  "
            f"P50耗时 {m['p50_duration_s']:.2f}s"
        )


def _rescore_records(records: list[dict], dataset_by_original: dict[str, dict]) -> None:
    for record in records:
        spec = dataset_by_original.get(str(record.get("original") or ""), {})
        if not record.get("expected") and spec.get("expected"):
            record["expected"] = spec["expected"]
        _apply_score(record, spec)


def _rescore(report_path: Path) -> int:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        print(f"不支持的报告格式: {report_path}")
        return 1
    dataset_by_original = _dataset_index(_load_dataset())
    out_path = report_path.with_name(f"{report_path.stem}_scored{report_path.suffix}")

    is_compare_report = (
        isinstance(report.get("bare"), dict)
        and isinstance(report.get("category"), dict)
        and isinstance(report.get("context_prod"), dict)
    )
    if is_compare_report:
        bare_records = list(report["bare"].get("records") or [])
        cat_records = list(report["category"].get("records") or [])
        ctx_records = list(report["context_prod"].get("records") or [])
        for subset in (bare_records, cat_records, ctx_records):
            _rescore_records(subset, dataset_by_original)
        report["bare"]["records"] = bare_records
        report["category"]["records"] = cat_records
        report["context_prod"]["records"] = ctx_records
        report["summary"] = _compare_strategies(bare_records, cat_records, ctx_records)
        report["scored_at"] = datetime.now().isoformat(timespec="seconds")
        report["scoring_version"] = 2
        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"评分报告: {out_path}")
        return 0

    if not isinstance(report.get("records"), list):
        print(f"报告缺少可重评分的 records / compare 结构: {report_path}")
        return 1

    records = list(report.get("records") or [])
    _rescore_records(records, dataset_by_original)
    report["records"] = records
    report["scored_at"] = datetime.now().isoformat(timespec="seconds")
    report["scoring_version"] = 2
    report["metrics"] = summarize_eval_metrics(records)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _print_summary(records)
    print(f"评分报告: {out_path}")
    return 0


def _resolve_target_providers(provider_arg: str) -> list[str]:
    from manga_translator.search import (
        get_search_provider,
        get_search_provider_spec,
        list_search_providers,
    )

    raw = (provider_arg or "hybrid_parallel").strip().lower()
    if raw == "all":
        configured = []
        for name in list_search_providers():
            prov = get_search_provider(name)
            if prov is not None and prov.is_configured():
                configured.append(name)
        return configured
    if raw == "singles":
        configured = []
        for name in list_search_providers():
            spec = get_search_provider_spec(name)
            if spec and spec.is_hybrid:
                continue
            prov = get_search_provider(name)
            if prov is not None and prov.is_configured():
                configured.append(name)
        return configured
    if raw == "hybrids":
        configured = []
        for name in list_search_providers():
            spec = get_search_provider_spec(name)
            if not spec or not spec.is_hybrid:
                continue
            prov = get_search_provider(name)
            if prov is not None and prov.is_configured():
                configured.append(name)
        return configured
    if "," in raw:
        items = [part.strip() for part in raw.split(",") if part.strip()]
        return items or ["hybrid_parallel"]
    return [raw]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        default="hybrid_parallel",
        help="搜索服务名（hybrid_parallel/hybrid_cascade/wikipedia/exa/tavily/serper，或逗号串联多源依次对比，或 all/singles/hybrids）",
    )
    parser.add_argument(
        "--mode",
        choices=("prod", "batch", "raw"),
        default="prod",
        help="评测模式：prod=生产单条链路，batch=按 batch_group 同页并发协同，raw=直接按模板请求",
    )
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 个词条")
    parser.add_argument("--bucket", default="", help="只评测指定 bucket 分桶")
    parser.add_argument("--category", default="", help="只评测指定术语分类")
    parser.add_argument("--num-results", type=int, default=3, help="每个词条的检索结果数")
    parser.add_argument("--timeout", type=float, default=15.0, help="单次检索超时（秒）")
    parser.add_argument("--concurrency", type=int, default=4, help="prod 模式词条评测并发数（默认 4）")
    parser.add_argument(
        "--search-type",
        choices=("auto", "lite", "deep-lite", "deep", "deep-reasoning"),
        default="auto",
        help="搜索深度类型",
    )
    parser.add_argument(
        "--with-context",
        action="store_true",
        help="传入数据集自带的 work_context/context_terms/search_hint 测试消歧链路",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="保留本地缓存（默认评测关闭持久化缓存以确保测真实线上表现）",
    )
    parser.add_argument(
        "--query-template",
        help="自定义查询模板，支持 {original}/{category}/{translation}/{context} 占位符",
    )
    parser.add_argument(
        "--compare", action="store_true", help="对比裸词 / 类别提示 / 上下文消歧策略"
    )
    parser.add_argument("--rescore", type=Path, help="只对已有报告按 v2 规则离线评分")
    args = parser.parse_args(argv)

    if args.query_template:
        if args.mode == "batch":
            parser.error("--query-template 不能与 --mode batch 混用；自定义模板走 raw 单条查询模式。")
        try:
            args.query_template.format(
                original="test",
                category="Item",
                translation="测试",
                context="context",
            )
        except (ValueError, KeyError, IndexError) as exc:
            parser.error(
                f"--query-template 模板格式无效（{exc}）；仅支持 {{original}}、{{category}}、{{translation}}、{{context}}。"
            )

    if args.rescore:
        return _rescore(args.rescore)

    _load_dotenv()
    from manga_translator.search import get_search_provider

    target_providers = _resolve_target_providers(args.provider)
    if not target_providers:
        print("没有可用的已配置搜索服务；可用 wikipedia（免密钥）或在 .env 中配置 API Key。")
        return 1

    terms = _load_terms(limit=args.limit, bucket=args.bucket, category=args.category)
    if not terms:
        print("筛选后没有待评测词条。")
        return 1

    if args.compare:
        provider_name = target_providers[0]
        provider = get_search_provider(provider_name)
        if provider is None or not provider.is_configured():
            print(f"搜索服务 '{provider_name}' 未配置或不可用。")
            return 1
        started_all = time.perf_counter()
        bare_records = asyncio.run(
            _run_raw_strategy(
                provider, terms, lambda t: BARE_TEMPLATE, args.num_results, args.timeout, args.search_type, f"{provider_name}:bare"
            )
        )
        cat_templates = _category_templates()
        cat_records = asyncio.run(
            _run_raw_strategy(
                provider,
                terms,
                lambda t: cat_templates.get(t.get("category", ""), BARE_TEMPLATE),
                args.num_results,
                args.timeout,
                args.search_type,
                f"{provider_name}:category",
            )
        )
        ctx_records = asyncio.run(
            _run_prod_eval(
                provider_name,
                terms,
                num_results=args.num_results,
                timeout=args.timeout,
                search_type=args.search_type,
                with_context=True,
                use_cache=args.use_cache,
                concurrency=args.concurrency,
            )
        )
        elapsed = time.perf_counter() - started_all
        summary = _compare_strategies(bare_records, cat_records, ctx_records)
        report = {
            "provider": provider_name,
            "dataset": str(DATASET_PATH.relative_to(ROOT)),
            "elapsed_s": round(elapsed, 1),
            "bare": {"records": bare_records},
            "category": {"records": cat_records},
            "context_prod": {"records": ctx_records},
            "summary": summary,
        }
        print(f"对比报告: {_write_report(report, 'term_search_compare')}")
        return 0

    provider_reports: dict[str, dict] = {}
    for provider_name in target_providers:
        provider = get_search_provider(provider_name)
        if provider is None or not provider.is_configured():
            print(f"跳过未配置的搜索服务 '{provider_name}'。")
            continue

        started_all = time.perf_counter()
        effective_mode = "raw" if args.query_template else args.mode
        if effective_mode == "raw":
            tpl = args.query_template or "{original}"
            records = asyncio.run(
                _run_raw_strategy(
                    provider, terms, lambda _t, _tpl=tpl: _tpl, args.num_results, args.timeout, args.search_type, provider_name
                )
            )
        elif effective_mode == "batch":
            records = asyncio.run(
                _run_batch_eval(
                    provider_name,
                    terms,
                    num_results=args.num_results,
                    timeout=args.timeout,
                    search_type=args.search_type,
                )
            )
        else:
            records = asyncio.run(
                _run_prod_eval(
                    provider_name,
                    terms,
                    num_results=args.num_results,
                    timeout=args.timeout,
                    search_type=args.search_type,
                    with_context=args.with_context,
                    use_cache=args.use_cache,
                    concurrency=args.concurrency,
                )
            )
        elapsed = time.perf_counter() - started_all
        _print_summary(records, elapsed)
        metrics = summarize_eval_metrics(records)
        report = {
            "provider": provider_name,
            "mode": effective_mode,
            "with_context": args.with_context,
            "dataset": str(DATASET_PATH.relative_to(ROOT)),
            "search_type": args.search_type,
            "num_results": args.num_results,
            "timeout": args.timeout,
            "total": len(records),
            "elapsed_s": round(elapsed, 1),
            "metrics": metrics,
            "records": records,
        }
        report_path = _write_report(report, f"term_search_eval_{provider_name}")
        print(f"报告: {report_path}")
        provider_reports[provider_name] = {"metrics": metrics, "path": str(report_path)}

    if not provider_reports:
        return 1
    if len(provider_reports) > 1:
        _compare_providers_summary(provider_reports)
        summary_path = _write_report({"providers": provider_reports}, "term_search_matrix")
        print(f"多源对比汇总: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
