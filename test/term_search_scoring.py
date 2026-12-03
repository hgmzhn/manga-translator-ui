"""术语检索摘要的语义真值与质量综合评分（0-100）。

相比仅凭文本出现频次加分的 v1 评分，v2 结合以下维度：
正向得分：
- term: 摘要明确提及术语原文 (+30，拉丁词按整词匹配)
- ground_truth: 命中数据集 expected_signals / context_terms 语义真值 (+30，2 条及以上共 +35)
- translation: 摘要中出现已知译名 (+10)
- category: 命中对应类别关键词 (+15，支持 Person/Location/Org/Item/Skill/Creature 全 6 类)
- entity_page / definition: 出现百科/官网/定义说明句式特征 (+10)
- substance: 有效且凝练的正文长度 30~320 字符 (+5)

负向惩罚（防止跨作品同名串台与巡演日程/Markdown噪声混进高分段）：
- wrong_entity: 命中数据集 forbidden_signals (-55，直接踢出高分段并标为 wrong_entity)
- schedule_noise: 出现 >=2 个日期或演唱会售票噪声且缺少实体定义 (-30)
- markup_noise: 含未清洗 Markdown 图片/链接/表格分隔/HTML 噪声 (-15)

分段：high >= 65，mid 35-64，low < 35。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Sequence

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Person": (
        "声優", "声优", "歌手", "ミュージシャン", "ボーカル", "ギタリスト",
        "作曲家", "イラストレーター", "漫画家", "アーティスト", "俳優", "役者",
        "キャラクター", "登場人物", "ヒロイン", "主人公", "角色", "人物",
        "プロフィール", "出身", "生年月日", "武将", "大名", "戦国時代",
        "サーヴァント", "voice actor", "character", "illustrator",
    ),
    "Location": (
        "地名", "舞台", "場所", "都市", "街", "歓楽街", "繁華街", "電気街",
        "地域", "地区", "都道府県", "千代田区", "新宿", "架空", "世界",
        "浮遊城", "ダンジョン", "城", "国", "拠点", "city", "town", "district",
        "location", "setting",
    ),
    "Org": (
        "会社", "企業", "公司", "株式会社", "スタジオ", "制作会社", "プロダクション",
        "事務所", "バンド", "ロックバンド", "乐队", "乐团", "ブランド", "品牌",
        "グループ", "团体", "組合", "レーベル", "プラットフォーム", "投稿",
        "products", "community", "コミュニティ", "record label", "studio", "band",
    ),
    "Item": (
        "ソフト", "软件", "ペイント", "ツール", "工具", "ゲーム", "游戏", "作品",
        "アニメ", "动画", "ビジュアルノベル", "プロジェクト", "项目", "製品", "产品",
        "アプリ", "ペンタブレット", "series", "シリーズ", "software", "program",
        "editor", "rpg", "mmorpg", "パズル", "メディアミックス",
    ),
    "Skill": (
        "技", "必殺技", "奥義", "スキル", "魔法", "魔術", "忍術", "術式",
        "宝具", "能力", "呪術", "気功波", "召喚", "攻撃", "発動", "効果",
        "ability", "skill", "spell", "technique", "noble phantasm",
    ),
    "Creature": (
        "妖怪", "ようかい", "伝説", "传说", "神話", "神话", "モンスター",
        "怪物", "魔物", "生物", "動物", "动物", "精霊", "精灵", "節足動物",
        "ドラゴン", "スライム", "monster", "creature",
    ),
}

ENTITY_PAGE_SIGNALS = (
    "wiki", "百科", "official", "公式", "ホームページ", "ポータル",
    "コトバンク", "辞典", "とは", "である", "主人公", "イラストレーター",
    "アニメーション", "キャラクター", "ソフトウェア", "株式会社",
)

_SCHEDULE_DATE_RE = re.compile(r"(?<!\d)20\d{2}[./年-]\d{1,2}(?:[./月-]\d{1,2})?")
_SCHEDULE_NOISE_WORDS = ("チケット", "プレイガイド", "発売決定", "先行スタート", "live tour")
_MARKUP_NOISE_RE = re.compile(r"(?:!\[[^\]]*\]\(|https?://\S+|\|\s*:?-{2,}:?\s*\||(?:^|\s)#+\s+)")
_DEF_SIGNAL_RE = re.compile(r"(?:とは|である|です|ます|is a |is an |は、|として知られる|制作会社|イラストレーター|ソフトウェア)")
_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _normalize(text: object) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or ""))).strip().casefold()


def _contains(haystack: str, needle: str) -> bool:
    needle = _normalize(needle)
    if not needle or not haystack:
        return False
    if _CJK_RE.search(needle):
        if needle in haystack:
            return True
        # 日文姓名/复合词常带空格（如「滝 善充」），去空白再比对
        return needle.replace(" ", "") in haystack.replace(" ", "")
    pattern = r"(?<![0-9a-z])" + re.escape(needle) + r"(?![0-9a-z])"
    return re.search(pattern, haystack) is not None


def score_description(
    original: str,
    translations: list[str] | tuple[str, ...] | None,
    category: str,
    description: str,
    *,
    expected_signals: Sequence[str] = (),
    forbidden_signals: Sequence[str] = (),
    context_terms: Sequence[str] = (),
    expected_behavior: str = "enrich",
    term_spec: dict[str, Any] | None = None,
    status: str = "",
) -> dict[str, Any]:
    if isinstance(term_spec, dict):
        if not expected_signals:
            expected_signals = term_spec.get("expected_signals") or ()
        if not forbidden_signals:
            forbidden_signals = term_spec.get("forbidden_signals") or ()
        if not context_terms:
            context_terms = term_spec.get("context_terms") or ()
        if expected_behavior == "enrich" and term_spec.get("expected_behavior"):
            expected_behavior = str(term_spec.get("expected_behavior"))

    raw_desc = str(description or "").strip()
    if not raw_desc:
        if status == "failed":
            verdict = "failed"
        elif expected_behavior == "skip_or_low":
            verdict = "clean_reject"
        else:
            verdict = "empty"
        return {
            "value": 0,
            "tier": "low",
            "verdict": verdict,
            "signals": {},
            "penalties": {},
            "matched_expected": [],
            "matched_forbidden": [],
        }

    text = _normalize(raw_desc)
    score = 0
    signals: dict[str, int] = {}
    penalties: dict[str, int] = {}

    original_norm = _normalize(original)
    term_matched = bool(original_norm and _contains(text, original))
    if term_matched:
        score += 30
        signals["term"] = 30

    # 语义真值命中（优先以 expected_signals 为准，辅以 context_terms）
    truth_pool = list(dict.fromkeys([*(expected_signals or ()), *(context_terms or ())]))
    matched_expected = [
        sig for sig in truth_pool
        if _normalize(sig) and _normalize(sig) != original_norm and _contains(text, sig)
    ]
    if expected_signals:
        expected_only_hits = [
            sig for sig in expected_signals
            if _normalize(sig) and _normalize(sig) != original_norm and _contains(text, sig)
        ]
        if expected_only_hits:
            bonus = 35 if len(expected_only_hits) >= 2 else 30
            score += bonus
            signals["ground_truth"] = bonus
    elif matched_expected:
        bonus = 30 if len(matched_expected) >= 2 else 25
        score += bonus
        signals["ground_truth"] = bonus

    for translation in translations or []:
        if _normalize(translation) == original_norm:
            continue
        if _contains(text, translation):
            score += 10
            signals["translation"] = 10
            break

    keyword_hits = [
        kw for kw in CATEGORY_KEYWORDS.get(category, ())
        if _contains(text, kw)
    ]
    if keyword_hits:
        cat_bonus = 15 if (len(keyword_hits) >= 2 or not expected_signals) else 12
        score += cat_bonus
        signals["category"] = cat_bonus

    if any(_contains(text, sig) for sig in ENTITY_PAGE_SIGNALS):
        score += 10
        signals["entity_page"] = 10

    if len(raw_desc) >= 30:
        score += 5
        signals["substance"] = 5

    # 未配置真值时按原有实体页+词组补偿，确保老调用兼容 0-100 刻度
    if not truth_pool and term_matched and signals.get("category") and signals.get("entity_page"):
        score += 15
        signals["heuristic_boost"] = 15

    # 惩罚 1：明确串台或命中反例禁忌词
    matched_forbidden = [
        sig for sig in (forbidden_signals or ())
        if _normalize(sig) and _contains(text, sig)
    ]
    if matched_forbidden:
        score -= 55
        penalties["wrong_entity"] = -55

    # 惩罚 2：演唱会/发售日日程列表且无明显实体定义说明
    date_hits = len(_SCHEDULE_DATE_RE.findall(raw_desc))
    has_sched_words = any(_contains(text, w) for w in _SCHEDULE_NOISE_WORDS)
    has_def = _DEF_SIGNAL_RE.search(raw_desc) is not None
    if (date_hits >= 2 and not has_def) or (has_sched_words and date_hits >= 1):
        score -= 30
        penalties["schedule_noise"] = -30

    # 惩罚 3：摘要未清洗干净的 Markdown 链接/图片/表格/标题噪声
    if _MARKUP_NOISE_RE.search(raw_desc):
        score -= 15
        penalties["markup_noise"] = -15

    # 负控制词条：不应得出无关实体的虚假说明
    if expected_behavior == "skip_or_low" and not term_matched:
        score -= 30
        penalties["off_topic_negative"] = -30

    score = max(0, min(score, 100))
    if matched_forbidden:
        score = min(score, 40)

    if score >= 65 and not matched_forbidden:
        tier = "high"
    elif score >= 35:
        tier = "mid"
    else:
        tier = "low"

    if matched_forbidden:
        verdict = "wrong_entity"
    elif penalties.get("schedule_noise"):
        verdict = "noisy"
    elif expected_behavior == "skip_or_low":
        verdict = "clean_reject" if tier == "low" else "false_positive"
    elif tier == "high":
        verdict = "accurate"
    else:
        verdict = "partial"

    return {
        "value": score,
        "tier": tier,
        "verdict": verdict,
        "signals": signals,
        "penalties": penalties,
        "matched_expected": matched_expected,
        "matched_forbidden": matched_forbidden,
    }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return round(ordered[idx], 2)


def _extract_batch_key(rec: dict[str, Any]) -> tuple[str, str] | None:
    b_id = rec.get("batch_id")
    if b_id is not None and str(b_id) != "":
        return ("id", str(b_id))
    query = str(rec.get("query") or "")
    original = str(rec.get("original") or "").strip()
    if not original or not query.startswith("[batch:"):
        return None
    suffix = f"] {original}"
    if not query.endswith(suffix) or len(query) <= len("[batch:") + len(suffix):
        return None
    group_name = query[len("[batch:") : -len(suffix)]
    if not group_name:
        return None
    return ("query", group_name)


def summarize_eval_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """统计新版评测聚合指标，涵盖精确率、消歧准确率、噪声防御与分位数耗时。"""
    total = len(records)
    if total == 0:
        return {
            "total": 0,
            "enriched_count": 0,
            "avg_score": 0.0,
            "high_count": 0,
            "mid_count": 0,
            "low_count": 0,
            "wrong_entity_count": 0,
            "wrong_in_high": 0,
            "precision_at_high": 0.0,
            "disambiguation_total": 0,
            "disambiguation_accurate": 0,
            "disambiguation_accuracy": 0.0,
            "negative_control_total": 0,
            "negative_control_passed": 0,
            "negative_control_failed": 0,
            "negative_control_pass_rate": 0.0,
            "p50_duration_s": 0.0,
            "p95_duration_s": 0.0,
            "batch_avg_duration_s": 0.0,
            "amortized_avg_duration_s": 0.0,
            "by_bucket": {},
            "by_category": {},
        }

    values = [int((r.get("score") or {}).get("value") or 0) for r in records]
    durations = [float(r["duration_s"]) for r in records if r.get("duration_s") is not None]
    batch_durations_by_key: dict[tuple[str, str], float] = {}
    has_batch_durations = False
    has_unrecoverable_batch = False
    for r in records:
        raw_bdur = r.get("batch_duration_s")
        if raw_bdur is None:
            continue
        has_batch_durations = True
        bdur = float(raw_bdur)
        batch_key = _extract_batch_key(r)
        if batch_key is not None:
            batch_durations_by_key.setdefault(batch_key, bdur)
        else:
            has_unrecoverable_batch = True
    if not has_batch_durations:
        batch_avg_duration_s: float | None = 0.0
    elif has_unrecoverable_batch:
        batch_avg_duration_s = None
    else:
        batch_durations = list(batch_durations_by_key.values())
        batch_avg_duration_s = round(sum(batch_durations) / len(batch_durations), 2) if batch_durations else 0.0
    amortized_durations = [float(r["amortized_duration_s"]) for r in records if r.get("amortized_duration_s") is not None]
    high = [r for r in records if (r.get("score") or {}).get("tier") == "high"]
    mid = [r for r in records if (r.get("score") or {}).get("tier") == "mid"]
    low = [r for r in records if (r.get("score") or {}).get("tier") == "low"]

    def _is_wrong(rec: dict[str, Any]) -> bool:
        sc = rec.get("score") or {}
        if sc.get("verdict") in {"wrong_entity", "noisy", "false_positive"}:
            return True
        return rec.get("expected") == "wrong" and rec.get("expected_behavior") != "skip_or_low" and not sc.get("matched_expected")

    wrong_records = [r for r in records if _is_wrong(r)]
    wrong_in_high = sum(1 for r in high if _is_wrong(r))
    precision_at_high = round((len(high) - wrong_in_high) / len(high), 4) if high else 0.0

    disambig = [r for r in records if r.get("bucket") == "ambiguous_disambiguation"]
    disambig_ok = [
        r for r in disambig
        if (r.get("score") or {}).get("tier") == "high"
        and (r.get("score") or {}).get("verdict") == "accurate"
        and not _is_wrong(r)
    ]

    neg_controls = [
        r for r in records
        if r.get("bucket") == "negative_control" or r.get("expected_behavior") == "skip_or_low"
    ]
    neg_failed = [
        r for r in neg_controls
        if r.get("status") == "failed" or (r.get("score") or {}).get("verdict") == "failed"
    ]
    neg_passed = [
        r for r in neg_controls
        if r.get("status") != "failed"
        and (r.get("score") or {}).get("verdict") != "failed"
        and (
            (r.get("score") or {}).get("verdict") == "clean_reject"
            or (r.get("score") or {}).get("tier") == "low"
        )
    ]

    by_bucket: dict[str, dict[str, Any]] = {}
    for rec in records:
        bucket = str(rec.get("bucket") or "uncategorized")
        entry = by_bucket.setdefault(
            bucket,
            {"count": 0, "high": 0, "wrong_entity": 0, "score_sum": 0},
        )
        entry["count"] += 1
        sc = rec.get("score") or {}
        entry["score_sum"] += int(sc.get("value") or 0)
        if sc.get("tier") == "high":
            entry["high"] += 1
        if sc.get("verdict") == "wrong_entity":
            entry["wrong_entity"] += 1
    for entry in by_bucket.values():
        entry["avg_score"] = round(entry.pop("score_sum") / entry["count"], 1)

    by_category: dict[str, dict[str, Any]] = {}
    for rec in records:
        cat = str(rec.get("category") or "Other")
        entry = by_category.setdefault(cat, {"count": 0, "high": 0, "score_sum": 0})
        entry["count"] += 1
        sc = rec.get("score") or {}
        entry["score_sum"] += int(sc.get("value") or 0)
        if sc.get("tier") == "high":
            entry["high"] += 1
    for entry in by_category.values():
        entry["avg_score"] = round(entry.pop("score_sum") / entry["count"], 1)

    return {
        "total": total,
        "enriched_count": sum(1 for r in records if r.get("status") == "enriched"),
        "avg_score": round(sum(values) / total, 1),
        "high_count": len(high),
        "mid_count": len(mid),
        "low_count": len(low),
        "wrong_entity_count": len(wrong_records),
        "wrong_in_high": wrong_in_high,
        "precision_at_high": precision_at_high,
        "disambiguation_total": len(disambig),
        "disambiguation_accurate": len(disambig_ok),
        "disambiguation_accuracy": round(len(disambig_ok) / len(disambig), 4) if disambig else 0.0,
        "negative_control_total": len(neg_controls),
        "negative_control_passed": len(neg_passed),
        "negative_control_failed": len(neg_failed),
        "negative_control_pass_rate": round(len(neg_passed) / len(neg_controls), 4) if neg_controls else 0.0,
        "p50_duration_s": _percentile(durations, 0.50),
        "p95_duration_s": _percentile(durations, 0.95),
        "batch_avg_duration_s": batch_avg_duration_s,
        "amortized_avg_duration_s": round(sum(amortized_durations) / len(amortized_durations), 2) if amortized_durations else 0.0,
        "by_bucket": by_bucket,
        "by_category": by_category,
    }
