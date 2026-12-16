"""复盘资金结构数据块的格式、单位与缺失降级。"""
from __future__ import annotations

from app.services.market_recap import (
    _build_leaders_block,
    _build_limit_seal_block,
    _build_sector_block,
    _build_user_prompt,
    _stock_code,
)


def _sector_item(**overrides) -> dict:
    item = {
        "name": "人工智能",
        "count": 48,
        "avg_pct": 0.0321,
        "up_count": 45,
        "down_count": 3,
        "amount": 8.12e10,
        "leader": {"name": "某某科技", "change_pct": 0.10},
        "top_stocks": [
            {"name": "甲", "change_pct": 0.099, "amount": 3.2e9},
            {"name": "乙", "change_pct": 0.05, "amount": 2.1e9},
        ],
    }
    item.update(overrides)
    return item


def test_sector_block_carries_amount_breadth_and_sub_stocks():
    text = _build_sector_block({"leading": [_sector_item()], "lagging": []}, "概念")

    assert "人工智能(+3.21%" in text
    assert "成交812亿" in text
    assert "涨45/跌3" in text
    assert "龙头:某某科技(+10.00%)" in text
    assert "子标的:甲(+9.90%)、乙(+5.00%)" in text


def test_sector_block_degrades_without_new_fields():
    legacy = {
        "name": "光伏",
        "avg_pct": -0.02,
        "leader": {"name": "某股", "change_pct": None},
    }

    text = _build_sector_block({"leading": [], "lagging": [legacy]}, "行业")

    assert "光伏(-2.00%" in text
    assert "成交—" in text
    assert "龙头:某股" in text
    assert "子标的" not in text


def test_sector_and_leader_blocks_include_stock_codes():
    rank = {
        "leading": [{
            "name": "白酒",
            "avg_pct": 0.032,
            "amount": 8.1e10,
            "up_count": 40,
            "down_count": 2,
            "leader": {
                "name": "贵州茅台",
                "symbol": "600519.SH",
                "change_pct": 0.10,
            },
            "top_stocks": [
                {"name": "五粮液", "symbol": "000858.SZ", "change_pct": 0.05},
            ],
        }],
        "lagging": [],
    }
    leaders = {
        "turnover_leaders": [{
            "symbol": "600519.SH",
            "name": "贵州茅台",
            "change_pct": 0.10,
            "amount": 8.5e9,
            "turnover_rate": 22.5,
            "consecutive_limit_ups": 4,
        }],
        "active_leaders": [],
        "limit_leaders": [],
        "top_gainers": [],
        "top_losers": [],
    }

    sector_text = _build_sector_block(rank, "概念")
    leader_text = _build_leaders_block(leaders)

    assert "贵州茅台(600519.SH)" in sector_text
    assert "五粮液(000858.SZ)" in sector_text
    assert "贵州茅台(600519.SH)(+10.00% 4板" in leader_text


def test_leaders_block_uses_each_field_own_scale():
    overview = {
        "turnover_leaders": [
            {"name": "龙头A", "change_pct": 0.1001, "amount": 8.5e9, "turnover_rate": 22.5,
             "consecutive_limit_ups": 4},
        ],
        "active_leaders": [
            {"name": "龙头B", "change_pct": 0.05, "amount": 2.0e9, "turnover_rate": 35.2},
        ],
        "limit_leaders": [],
        "top_gainers": [],
        "top_losers": [
            {"name": "冰山冷热", "change_pct": -0.098, "amount": 1.5e9, "turnover_rate": 18.0},
        ],
    }

    text = _build_leaders_block(overview)

    assert "龙头A(+10.01% 4板 成交85.0亿 换手22.5%)" in text
    assert "龙头B(+5.00% 成交20.0亿 换手35.2%)" in text
    assert "冰山冷热(-9.80% 成交15.0亿 换手18.0%)" in text
    assert "涨幅前列: (暂无)" in text


def test_stock_code_normalizes_symbol_without_guessing():
    assert _stock_code("600519.SH") == "600519.SH"
    assert _stock_code("000001.sz") == "000001.SZ"
    assert _stock_code("600519") == "600519.SH"
    assert _stock_code("000001") == "000001.SZ"
    assert _stock_code("430047") == "430047.BJ"
    assert _stock_code(None) == ""
    assert _stock_code("abc") == ""


def test_limit_seal_block_formats_amount_and_sector_without_faking_missing_data():
    overview = {
        "limit": {
            "limit_up_stocks": [
                {"symbol": "000001.SZ", "name": "甲", "sealed_amount": 6e7,
                 "concepts": ["算力", "CPO"], "industries": ["软件"]},
                {"symbol": "000002.SZ", "name": "乙", "sealed_amount": None,
                 "concepts": [], "industries": []},
            ],
            "limit_down_stocks": [
                {"symbol": "600000.SH", "name": "丙", "sealed_amount": 9.6e6,
                 "concepts": [], "industries": []},
            ],
        }
    }

    text = _build_limit_seal_block(overview)

    assert "连板梯队(≥2板)涨停 2 只" in text
    assert "甲(000001.SZ) 封板金额0.60亿 [概念:算力、CPO | 行业:软件]" in text
    assert "乙(000002.SZ) 封板金额—" in text
    assert "丙(600000.SH) 封板金额0.10亿" in text


def test_user_prompt_includes_limit_seal_and_stock_leader_sections():
    overview = {
        "as_of": "2026-11-30",
        "indices": [],
        "breadth": {},
        "amount": {"total": 0},
        "limit": {
            "limit_up": 1,
            "limit_down": 0,
            "limit_up_stocks": [{
                "symbol": "000001.SZ",
                "name": "甲",
                "sealed_amount": 3.6e7,
                "concepts": [],
                "industries": [],
            }],
            "limit_down_stocks": [],
        },
        "trend": {},
        "activity": {},
        "emotion": {"score": 50, "label": "震荡"},
        "concept_rank": {"leading": [_sector_item()], "lagging": []},
        "industry_rank": {"leading": [], "lagging": []},
        "turnover_leaders": [{
            "name": "龙头A",
            "change_pct": 0.1,
            "amount": 8.5e9,
            "turnover_rate": 22.5,
        }],
    }

    prompt = _build_user_prompt(overview, [], "", "")

    assert "## 涨停/跌停个股与封单" in prompt
    assert "甲(000001.SZ) 封板金额0.36亿" in prompt
    assert "## 个股资金与活跃度" in prompt
    assert "成交额前列: 龙头A(+10.00%" in prompt
    assert "成交812亿" in prompt
