"""复盘多日资金趋势 — 聚合口径与展示格式测试。"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest

import app.services.capital_trend as capital_trend


class _FakeRepo:
    def __init__(self, df: pl.DataFrame):
        self.df = df

    def get_enriched_range(self, start, end, columns=None):
        return self.df

    def latest_daily_date(self):
        return date(2026, 11, 28)


def _sample_df() -> pl.DataFrame:
    rows = []
    for d in ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"]:
        for symbol, change_pct, amount, boards in [
            ("000001.SZ", 0.05, 3e9, 2),
            ("000002.SZ", 0.02, 2e9, 0),
            ("000003.SZ", -0.01, 1e9, 0),
        ]:
            rows.append({
                "date": date.fromisoformat(d),
                "symbol": symbol,
                "amount": amount,
                "change_pct": change_pct,
                "consecutive_limit_ups": boards,
                "signal_broken_limit_up": False,
                "signal_limit_down": False,
            })
    return pl.DataFrame(rows)


def _patch_map(monkeypatch):
    monkeypatch.setattr(
        capital_trend, "_load_concept_map_df",
        lambda repo, kind="concept": (
            pl.DataFrame({
                "_sym_up": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "concept": ["算力", "算力", "家电"],
            }),
            2,
        ),
    )


def test_build_capital_trend_aggregates_market_and_concepts(monkeypatch):
    _patch_map(monkeypatch)
    repo = _FakeRepo(_sample_df())

    trend = capital_trend.build_capital_trend(repo, days=5)

    assert trend["days"] == 5
    assert trend["dates"][0] == "2026-11-24"
    first = trend["market"][0]
    assert first["amount"] == 6e9
    assert first["limit_up"] == 1
    assert first["max_boards"] == 2
    assert first["up_pct"] == pytest.approx(200 / 3)
    top = trend["concept_top"]["2026-11-24"]
    assert [i["name"] for i in top] == ["算力", "家电"]
    assert top[0]["amount"] == 5e9
    assert trend["concept_persist"][0]["name"] == "算力"
    assert trend["concept_persist"][0]["days"] == 5


def test_build_capital_trend_returns_empty_without_data():
    repo = _FakeRepo(pl.DataFrame())

    assert capital_trend.build_capital_trend(repo) == {}


def test_fmt_trend_renders_multiday_lines():
    trend = {
        "days": 2,
        "dates": ["2026-11-27", "2026-11-28"],
        "market": [
            {"date": "2026-11-27", "amount": 1.5e12, "up_pct": 61.2,
             "limit_up": 68, "broken": 12, "limit_down": 5, "max_boards": 6},
            {"date": "2026-11-28", "amount": 1.4e12, "up_pct": 45.0,
             "limit_up": 52, "broken": 20, "limit_down": 9, "max_boards": 5},
        ],
        "concept_top": {
            "2026-11-27": [{"name": "人工智能", "amount": 8.12e10, "avg_pct": 0.0321,
                            "up_count": 45, "down_count": 3}],
            "2026-11-28": [{"name": "家电", "amount": 1.2e10, "avg_pct": -0.021,
                            "up_count": 3, "down_count": 20}],
        },
        "concept_persist": [
            {"name": "人工智能", "days": 2, "amount_sum": 1.6e11},
        ],
    }

    text = capital_trend._fmt_trend(trend)

    assert "统计区间: 2026-11-27 ~ 2026-11-28, 共 2 个交易日" in text
    assert "11-27 15000" in text
    assert "11-27 68/12/5/6" in text
    assert "人工智能(+3.21%,812亿)" in text
    assert "人工智能 2/2天(日均800亿)" in text


def test_fmt_trend_empty_returns_blank():
    assert capital_trend._fmt_trend({}) == ""
