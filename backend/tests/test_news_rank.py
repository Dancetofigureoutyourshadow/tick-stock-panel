from __future__ import annotations

from datetime import datetime, timedelta

from app.services import news_rank


def _item(title: str, *, source="财联社", minutes=30, symbol=None, rec_id=None, channel=201):
    return {
        "id": rec_id or title,
        "title": title,
        "summary": "公开新闻摘要，包含行业与市场背景",
        "source": source,
        "published_at": (datetime(2026, 11, 27, 15) - timedelta(minutes=minutes)).isoformat(),
        "url": "https://example.com/news",
        "kind": "headlines",
        "channel": channel,
        "symbol": symbol,
        "coverage_count": 1,
        "also_in": [str(channel)],
    }


def test_policy_beats_latest_company_news_in_global_brief():
    items = [
        _item("某公司发布普通回购公告", minutes=1, symbol="000001.SZ"),
        _item("证监会发布资本市场监管办法", source="证监会", minutes=30),
    ]
    ranked = news_rank.rank_news(items, now=datetime(2026, 11, 27, 15), limit=2)
    assert ranked[0]["importance_tier"] == "policy"
    assert ranked[0]["rank"] == 1
    assert ranked[0]["final_score"] > ranked[1]["final_score"]


def test_industry_query_prioritizes_relevance_not_only_time():
    items = [
        _item("某公司日常股价播报", minutes=1),
        _item("半导体设备产业政策支持先进封装", minutes=180),
        _item("无关消费行业新闻", minutes=20),
    ]
    ranked = news_rank.rank_news(
        items, mode="industry", query_terms=["半导体", "设备"],
        sector_terms=["半导体", "设备"], now=datetime(2026, 11, 27, 15), limit=3,
    )
    assert "半导体" in ranked[0]["title"]
    assert ranked[0]["relevance_score"] >= 85
    assert ranked[0]["sector_match_score"] >= 85


def test_duplicate_and_same_story_merge_coverage():
    items = [
        _item("央行发布公开市场操作通知", rec_id="a", channel=201),
        _item("央行发布公开市场操作通知", rec_id="a", channel=206),
        _item("央行发布公开市场操作通知", rec_id="b", channel=213),
    ]
    ranked = news_rank.rank_news(items, now=datetime(2026, 11, 27, 15), limit=5)
    assert len(ranked) == 1
    assert ranked[0]["coverage_count"] >= 2
    assert ranked[0]["coverage_score"] > 0


def test_stock_query_drops_irrelevant_items_from_top_rank():
    items = [
        _item("贵州茅台发布年度分红公告", symbol="600519.SH"),
        _item("完全无关公司普通公告", symbol="000001.SZ"),
    ]
    ranked = news_rank.rank_news(
        items, mode="stock", query_terms=["贵州茅台", "600519"],
        sector_terms=["白酒"], now=datetime(2026, 11, 27, 15), limit=2,
    )
    assert ranked[0]["symbol"] == "600519.SH"
    assert ranked[0]["relevance_score"] > ranked[1]["relevance_score"]


def test_effective_age_ignores_non_trading_hours():
    published = datetime(2026, 11, 27, 11, 0)
    now = datetime(2026, 11, 27, 14, 0)
    # 11:00-11:30 30 分钟 + 13:00-14:00 60 分钟，午休不计入。
    assert news_rank.effective_age_hours(published, now) == 1.5
    weekend = news_rank.effective_age_hours(datetime(2026, 11, 27, 15), datetime(2026, 11, 29, 12))
    assert weekend == 0


def test_same_company_limit_and_score_breakdown():
    items = [_item(title, symbol="600519.SH", rec_id=str(i)) for i, title in enumerate(["贵州茅台发布分红方案", "贵州茅台宣布回购股份", "贵州茅台披露季度业绩", "贵州茅台召开股东大会", "贵州茅台发布董事会决议"])]
    ranked = news_rank.rank_news(items, mode="stock", query_terms=["贵州茅台"], limit=5)
    assert len(ranked) == 3
    weights = news_rank._WEIGHTS["stock"]
    expected = sum(ranked[0]["score_breakdown"][key] * weight for key, weight in weights.items())
    assert abs(ranked[0]["final_score"] - expected) <= 0.2


def test_missing_date_is_not_discarded_but_recency_is_lower():
    ranked = news_rank.rank_news([_item("测试新闻") | {"published_at": None}], limit=1)
    assert ranked[0]["published_at"] is None
    assert ranked[0]["recency_score"] < 100
