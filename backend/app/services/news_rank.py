"""可解释的新闻去重、分类和多维评分。

本模块不依赖 FastAPI 或 eltdx，输入是新闻服务归一化后的 dict。
评分只用于资讯展示和 AI 检索，不进入行情、策略或回测数据。
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher

TIER_LABELS = {
    "policy": "政策",
    "macro": "宏观",
    "market": "市场",
    "industry": "行业",
    "company": "公司",
    "other": "其他",
}
TIER_SCORES = {"policy": 1.0, "macro": 0.9, "market": 0.75, "industry": 0.55, "company": 0.35, "other": 0.1}

# 只用于可解释的规则分类，不承诺语义理解；AI 翻译负责把问题映射到实际行业。
_POLICY = (
    "国务院", "央行", "人民银行", "证监会", "财政部", "发改委", "交易所", "上交所", "深交所",
    "北交所", "金融监管", "银保监会", "工信部", "商务部", "政策", "监管", "条例", "办法", "通知",
    "降准", "降息", "印花税", "退市", "注册制", "IPO", "专项债", "关税", "试点",
)
_MACRO = (
    "GDP", "CPI", "PPI", "PMI", "社融", "信贷", "M2", "通胀", "通缩", "美联储", "加息",
    "就业", "非农", "汇率", "人民币", "美债", "国债收益率", "工业增加值", "零售", "消费数据",
)
_MARKET = (
    "A股", "沪指", "深成指", "创业板", "科创板", "大盘", "两市", "成交额", "北向", "融资余额",
    "涨停潮", "跌停潮", "市场情绪", "股指", "港股通", "收盘",
)
_INDUSTRY = (
    "行业", "板块", "产业链", "半导体", "芯片", "新能源", "医药", "消费", "金融", "地产",
    "军工", "汽车", "有色", "煤炭", "化工", "电子", "计算机", "通信", "人工智能", "机器人",
)
_COMPANY = (
    "公司", "个股", "业绩", "净利润", "营收", "公告", "研报", "评级", "回购", "减持", "增持",
    "重组", "并购", "分红", "股权激励", "董事长", "股东",
)
_OFFICIAL = (
    "证监会", "人民银行", "央行", "财政部", "发改委", "国务院", "上交所", "深交所", "北交所",
    "新华社", "中国政府网", "国家统计局", "工信部", "商务部",
)
_MAINSTREAM = (
    "财联社", "证券时报", "中国证券报", "上海证券报", "经济观察报", "第一财经", "21世纪经济报道",
    "中国基金报", "券商中国", "每日经济新闻", "界面新闻", "新浪财经", "东方财富", "同花顺",
)
_NOISE = ("广告", "免责声明", "风险提示：", "直播", "报名", "课程", "加入我们", "推广")
_EDITORIAL = {"headlines": 1.0, "today_focus": 0.9, "essence": 0.8, "rolling": 0.5}
_WEIGHTS = {
    "brief": {"importance": .40, "recency": .20, "authority": .15, "coverage": .10, "quality": .10, "diversity": .05},
    "stock": {"relevance": .40, "importance": .20, "recency": .15, "sector_match": .10, "authority": .05, "coverage": .05, "quality": .05},
    "industry": {"relevance": .30, "sector_match": .30, "importance": .15, "recency": .15, "authority": .05, "coverage": .03, "quality": .02},
    "macro": {"relevance": .35, "importance": .25, "recency": .20, "authority": .10, "coverage": .05, "quality": .05},
    "theme": {"relevance": .40, "sector_match": .25, "importance": .15, "recency": .15, "authority": .03, "quality": .02},
}


def normalize_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def split_terms(values: Iterable[str] | None) -> list[str]:
    out: list[str] = []
    for value in values or []:
        for term in re.split(r"[\s,，;；、/|]+", str(value or "")):
            normalized = normalize_text(term)
            if len(normalized) >= 2 and normalized not in out:
                out.append(normalized)
    return out


def _has(text: str, words: Iterable[str]) -> bool:
    return any(normalize_text(word) in text for word in words)


def classify_tier(item: dict) -> str:
    raw_kind = str(item.get("kind") or "")
    if raw_kind in {"announcement", "research", "stock_news"}:
        return "company"
    if raw_kind in {"industry_news", "industry_report"}:
        return "industry"
    title = str(item.get("title") or "")
    # 公司公告常含“通知/交易所”等词，不能仅凭这些词升级为政策。
    if re.search(r"[（(]\d{6}[）)]", title) and re.search(r"公告|问询|回复|核查|关联交易|重大资产|回购|减持|业绩|分红|决议|股票", title):
        return "company"
    text = normalize_text(f"{item.get('title', '')} {item.get('summary', '')}")
    if _has(text, _POLICY):
        return "policy"
    if _has(text, _MACRO):
        return "macro"
    if _has(text, _MARKET):
        return "market"
    if _has(text, _INDUSTRY):
        return "industry"
    if _has(text, _COMPANY):
        return "company"
    return "other"


def _authority(item: dict) -> float:
    source = normalize_text(item.get("source", ""))
    if not source:
        return .15
    if _has(source, _OFFICIAL):
        return 1.0
    if _has(source, _MAINSTREAM):
        return .8
    return .4


def _quality(item: dict) -> float:
    title = str(item.get("title") or "").strip()
    text = normalize_text(title)
    if not title:
        return 0.0
    score = .2
    if str(item.get("summary") or "").strip():
        score += .3
    if item.get("url"):
        score += .2
    if len(text) >= 12:
        score += .2
    if _has(text, _NOISE):
        score -= .35
    return max(0.0, min(1.0, score))


def _impact(tier: str, text: str) -> float:
    if tier in {"policy", "macro"}:
        return 1.0
    if tier == "market":
        return .9
    if tier == "industry":
        return .7
    if tier == "company":
        return .4
    return .2 if text else 0.0


def _parse_date(value: object, default_day: date | None = None) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("T", " ").replace("Z", "")
    text = re.sub(r"[+-]\d{2}:?\d{2}$", "", text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d%H%M%S", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    day = default_day or datetime.now().date()
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", text):
        try:
            parsed = datetime.strptime(text, "%H:%M:%S" if text.count(":") == 2 else "%H:%M")
            return datetime.combine(day, parsed.time())
        except ValueError:
            return None
    if re.fullmatch(r"\d{1,2}-\d{1,2}", text):
        try:
            month, day_num = map(int, text.split("-"))
            return datetime(day.year, month, day_num)
        except ValueError:
            return None
    if text.isdigit() and len(text) == 8:
        try:
            return datetime.strptime(text, "%Y%m%d")
        except ValueError:
            return None
    return None


def published_at(item: dict, default_day: date | None = None) -> datetime | None:
    return _parse_date(item.get("published_at") or item.get("published_date"), default_day)


def _session_minutes(day: date, start: datetime, end: datetime) -> float:
    """两个北京墙钟时间之间的连续竞价分钟数；非交易日保守按 0 计。"""
    if day.weekday() >= 5:
        return 0.0
    total = 0.0
    for left, right in ((time(9, 30), time(11, 30)), (time(13, 0), time(15, 0))):
        a = max(start, datetime.combine(day, left))
        b = min(end, datetime.combine(day, right))
        if b > a:
            total += (b - a).total_seconds() / 60
    return total


def effective_age_hours(published: datetime | None, now: datetime) -> float:
    if published is None:
        return 24.0
    if published > now:
        return 0.0
    current = published
    minutes = 0.0
    # 逐日遍历最多 370 天，避免异常旧日期造成无界循环。
    for _ in range(370):
        if current.date() == now.date():
            minutes += _session_minutes(current.date(), current, now)
            break
        day_end = datetime.combine(current.date(), time(23, 59, 59))
        minutes += _session_minutes(current.date(), current, day_end)
        current = datetime.combine(current.date() + timedelta(days=1), time.min)
    else:
        return (now - published).total_seconds() / 3600
    return minutes / 60


def _recency(item: dict, now: datetime) -> float:
    published = published_at(item)
    age = effective_age_hours(published, now)
    if published is not None:
        # 新闻在收盘后仍持续发布；交易时段年龄为 0 时保留少量自然时间衰减，
        # 避免周末所有新闻都得到完全相同的时效分。
        natural_age = max(0.0, (now - published).total_seconds() / 3600)
        age = max(age, natural_age * 0.15)
    return 100 * math.exp(-age / 18)


def _relevance(item: dict, query_terms: list[str]) -> float:
    if not query_terms:
        return .5
    title = normalize_text(item.get("title"))
    summary = normalize_text(item.get("summary"))
    haystack = title + summary
    matched = [term for term in query_terms if term in haystack]
    if not matched:
        return .05
    if any(term in title for term in query_terms) and len(matched) == len(query_terms):
        return 1.0
    if len(matched) == len(query_terms):
        return .9 if any(term in title for term in matched) else .7
    if any(term in title for term in matched):
        return .7
    if any(term in summary for term in matched):
        return .5
    return .3


def _sector_match(item: dict, sector_terms: list[str]) -> float:
    if not sector_terms:
        return .5
    text = normalize_text(f"{item.get('title', '')} {item.get('summary', '')} {item.get('sector', '')}")
    if any(term in text for term in sector_terms):
        if any(term in normalize_text(item.get("title")) for term in sector_terms):
            return 1.0
        return .85
    if str(item.get("channel") or "") == "207":
        return .5
    return .05


def _importance(item: dict, tier: str, authority: float) -> float:
    text = normalize_text(f"{item.get('title', '')} {item.get('summary', '')}")
    editorial = _EDITORIAL.get(str(item.get("kind") or ""), .5)
    return 100 * (
        .45 * TIER_SCORES[tier]
        + .30 * _impact(tier, text)
        + .15 * authority
        + .10 * editorial
    )


def dedupe_news(items: list[dict]) -> list[dict]:
    """去除资讯源或组装分页时产生的完全重复记录，不累计虚假的覆盖度。"""
    result: list[dict] = []
    seen_ids: set[str] = set()
    seen_stories: set[tuple[str, str]] = set()
    for original in items:
        item = dict(original)
        item_id = str(item.get("id") or item.get("rec_id") or "").strip()
        title = normalize_text(item.get("title"))
        stamp = published_at(item)
        story_key = (title, stamp.date().isoformat()) if title and stamp else None
        if (item_id and item_id in seen_ids) or (story_key and story_key in seen_stories):
            continue
        if item_id:
            seen_ids.add(item_id)
        if story_key:
            seen_stories.add(story_key)
        result.append(item)
    return result


def _dedupe(items: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {}
    for item in items:
        key = str(item.get("id") or item.get("rec_id") or "").strip()
        if key and key in by_id:
            old = by_id[key]
            old["also_in"] = sorted(set(old.get("also_in", [])) | set(item.get("also_in", [])))
            old["coverage_count"] = max(int(old.get("coverage_count") or 1), int(item.get("coverage_count") or 1)) + 1
            continue
        if key:
            by_id[key] = item
    remaining = list(by_id.values()) + [item for item in items if not str(item.get("id") or item.get("rec_id") or "").strip()]
    clusters: list[dict] = []
    for item in remaining:
        title = normalize_text(item.get("title"))
        match = next((old for old in clusters if title and (
            SequenceMatcher(None, title, normalize_text(old.get("title"))).ratio() >= .85
            or _jaccard(title, normalize_text(old.get("title"))) >= .8
        )), None)
        if match is None:
            clusters.append(item)
        else:
            match["also_in"] = sorted(set(match.get("also_in", [])) | set(item.get("also_in", [])))
            match["coverage_count"] = int(match.get("coverage_count") or 1) + 1
    return clusters


def _jaccard(left: str, right: str) -> float:
    a = {left[i:i + 2] for i in range(max(0, len(left) - 1))}
    b = {right[i:i + 2] for i in range(max(0, len(right) - 1))}
    return len(a & b) / len(a | b) if a and b else 0.0


def _published_sort_value(item: dict) -> float:
    stamp = published_at(item)
    return stamp.timestamp() if stamp is not None else 0.0


def rank_news(
    items: list[dict],
    *,
    mode: str = "brief",
    query_terms: Iterable[str] | None = None,
    sector_terms: Iterable[str] | None = None,
    now: datetime | None = None,
    limit: int = 30,
) -> list[dict]:
    """去重后按模式评分排序；不修改调用方的原始 dict。"""
    now = now or datetime.now()
    limit = max(1, min(50, int(limit)))
    query = split_terms(query_terms)
    sectors = split_terms(sector_terms)
    ranked: list[dict] = []
    for original in _dedupe(items):
        item = dict(original)
        tier = classify_tier(item)
        authority = _authority(item) * 100
        importance = _importance(item, tier, authority / 100)
        recency = _recency(item, now)
        relevance = _relevance(item, query) * 100
        sector_match = _sector_match(item, sectors) * 100
        coverage = min(1.0, max(0, int(item.get("coverage_count") or 1) - 1) / 3) * 100
        quality = _quality(item) * 100
        diversity = 100.0  # 仅 brief 使用；同题已合并，多样性只作为轻量奖励。
        values = {
            "importance": importance, "recency": recency, "relevance": relevance,
            "sector_match": sector_match, "authority": authority, "coverage": coverage,
            "quality": quality, "diversity": diversity,
        }
        weights = _WEIGHTS.get(mode, _WEIGHTS["brief"])
        final = sum(values[name] * weight for name, weight in weights.items())
        reasons = [TIER_LABELS[tier]]
        if authority >= 80:
            reasons.append("权威来源")
        if coverage > 0:
            reasons.append("多频道转载")
        if relevance >= 85 and mode != "brief":
            reasons.append("查询相关")
        if sector_match >= 85 and mode in {"industry", "theme"}:
            reasons.append("行业匹配")
        item.update({
            "importance_tier": tier,
            "importance_score": round(importance, 1),
            "relevance_score": round(relevance, 1),
            "sector_match_score": round(sector_match, 1),
            "authority_score": round(authority, 1),
            "coverage_score": round(coverage, 1),
            "quality_score": round(quality, 1),
            "recency_score": round(recency, 1),
            "final_score": round(final, 1),
            "score_breakdown": {key: round(value, 1) for key, value in values.items()},
            "rank_reasons": reasons,
        })
        ranked.append(item)
    ranked.sort(key=lambda item: (
        -float(item["final_score"]),
        -_published_sort_value(item),
        -float(item["authority_score"]),
        str(item.get("title") or ""),
    ))
    # 同一公司最多 3 条；行业查询不设置子行业配额。
    company_counts: Counter[str] = Counter()
    result: list[dict] = []
    for item in ranked:
        symbol = str(item.get("symbol") or "").upper()
        if symbol and company_counts[symbol] >= 3:
            continue
        if symbol:
            company_counts[symbol] += 1
        item["rank"] = len(result) + 1
        result.append(item)
        if len(result) >= limit:
            break
    return result


__all__ = [
    "TIER_LABELS", "classify_tier", "dedupe_news", "effective_age_hours", "normalize_text",
    "published_at", "rank_news", "split_terms",
]
