"""复盘热点个股池的跨来源汇总与近五日窗口。"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl

from app.services.market_recap import (
    _build_hot_stock_pool,
    _build_user_prompt,
    _recent_hot_names,
)


def test_hot_pool_merges_sources_and_deduplicates_by_symbol():
    overview = {
        "turnover_leaders": [{
            "name": "贵州茅台",
            "symbol": "600519.SH",
        }],
        "active_leaders": [{
            "name": "贵州茅台",
            "symbol": "600519.SH",
        }],
        "concept_rank": {
            "leading": [{
                "leader": {"name": "五粮液", "symbol": "000858.SZ"},
                "top_stocks": [{
                    "name": "泸州老窖",
                    "symbol": "000568.SZ",
                }],
            }],
            "lagging": [],
        },
    }

    text = _build_hot_stock_pool(
        overview,
        pressure_ctx="压异动候选: 宁德时代(300750.SZ)",
        recent_hot=[("贵州茅台", "600519.SH")],
        limit=10,
    )

    assert text.count("贵州茅台(600519.SH)") == 1
    assert "成交额榜" in text and "近5日" in text
    assert "五粮液(000858.SZ) [板块龙头]" in text
    assert "泸州老窖(000568.SZ) [板块子标的]" in text
    assert "宁德时代(300750.SZ) [压异动]" in text


def test_hot_pool_is_injected_into_prompt_only_when_nonempty():
    overview = {"as_of": "2026-11-30"}
    pool = "- 贵州茅台(600519.SH) [成交额榜]"

    with_pool = _build_user_prompt(overview, [], "", hot_pool=pool)
    without_pool = _build_user_prompt(overview, [], "")

    assert "## 热点个股池（必须覆盖）" in with_pool
    assert "不得整只漏掉" in with_pool
    assert pool in with_pool
    assert "## 热点个股池（必须覆盖）" not in without_pool


def test_recent_hot_names_uses_last_five_unique_trading_dates():
    frame = pl.DataFrame({
        "symbol": [f"00000{i}.SZ" for i in range(6)],
        "date": [date(2026, 11, 20 + i) for i in range(6)],
        "amount": [1e8] * 6,
        "turnover_rate": [10.0] * 6,
        "consecutive_limit_ups": [2] * 6,
    })
    instruments = pl.DataFrame({
        "symbol": [f"00000{i}.SZ" for i in range(6)],
        "name": [f"股票{i}" for i in range(6)],
    })
    repo = SimpleNamespace(
        get_enriched_range=lambda *args, **kwargs: frame,
        get_instruments_asset=lambda market: instruments,
    )

    result = _recent_hot_names(repo, "2026-11-25", days=5)
    symbols = {symbol for _, symbol in result}

    assert "000000.SZ" not in symbols
    assert symbols == {f"00000{i}.SZ" for i in range(1, 6)}
    assert ("股票5", "000005.SZ") in result
