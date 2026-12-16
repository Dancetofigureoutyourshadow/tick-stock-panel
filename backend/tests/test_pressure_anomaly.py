"""压异动扫描 — 偏离值、压住形态、量能与板块低位补涨测试。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

import app.services.pressure_anomaly as pressure_anomaly


def _daily_df(
    chgs: list[float],
    *,
    symbol: str = "000001.SZ",
    deviate_3d: float = 0.18,
    deviate_10d: float = 0.10,
    deviate_30d: float = 0.05,
) -> pl.DataFrame:
    rows = []
    day = date(2026, 11, 20)
    for change in chgs:
        rows.append({
            "symbol": symbol, "date": day, "close": 10.0, "change_pct": change,
            "amount": 5e8, "volume": 1e6, "turnover_rate": 3.5,
            "vol_ratio_5d": 0.8, "high_60d": 11.0, "low_60d": 9.0,
            "deviate_3d": deviate_3d, "deviate_10d": deviate_10d,
            "deviate_30d": deviate_30d,
        })
        day += timedelta(days=1)
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Utf8).alias("_d"))


def test_candidates_keep_near_threshold_with_stall():
    df = _daily_df([0.05, 0.0, 0.0]).with_columns(pl.lit(False).alias("is_st"))
    latest = df["_d"].max()
    rows = pressure_anomaly._candidates(df, {"000001.SZ": "甲"}, latest)
    assert len(rows) == 1
    assert rows[0]["windows"]["3d"]["value"] == 0.18
    assert rows[0]["windows"]["3d"]["closeness"] == pytest.approx(0.9)
    assert rows[0]["status"] == "edge"
    assert rows[0]["vol_ratio"] == 0.8


def test_candidates_reject_when_deviation_far_below_threshold():
    df = _daily_df([0.05, 0.0, 0.0], deviate_3d=0.05)
    assert pressure_anomaly._candidates(df, {"000001.SZ": "甲"}, df["_d"].max()) == []


def test_candidates_reject_triggered():
    df = _daily_df([0.05, 0.0, 0.0], deviate_3d=0.25)
    assert pressure_anomaly._candidates(df, {"000001.SZ": "甲"}, df["_d"].max()) == []


def test_candidates_reject_limit_up_day():
    df = _daily_df([0.05, 0.0, 0.10])
    assert pressure_anomaly._candidates(df, {"000001.SZ": "甲"}, df["_d"].max()) == []


def test_sector_stats_counts_low_position_catchup(monkeypatch):
    df = _daily_df([0.0, 0.0, 0.0])
    extra = pl.DataFrame([{
        "symbol": "000002.SZ", "date": date.fromisoformat(df["_d"].max()),
        "close": 10.9, "change_pct": 0.01, "amount": 2e9, "volume": 1e6,
        "turnover_rate": 3.0, "vol_ratio_5d": 1.0, "high_60d": 11.0,
        "low_60d": 9.0, "deviate_3d": 0.0, "deviate_10d": 0.0, "deviate_30d": 0.0,
    }]).with_columns(pl.col("date").cast(pl.Utf8).alias("_d"))
    df = pl.concat([df, extra]).with_columns(
        pl.when(pl.col("symbol") == "000001.SZ").then(pl.lit(9.2)).otherwise(pl.col("close")).alias("close"),
        pl.when(pl.col("symbol") == "000001.SZ").then(pl.lit(0.10)).otherwise(pl.col("change_pct")).alias("change_pct"),
    )
    monkeypatch.setattr(
        "app.services.preferences.get_mainline_filter_config",
        lambda: {"min_members": 1, "max_members": 600, "blacklist": []},
    )
    monkeypatch.setattr(
        pressure_anomaly, "_load_concept_map_df",
        lambda repo, kind="concept": (
            pl.DataFrame({"_sym_up": ["000001.SZ", "000002.SZ"], "concept": ["算力", "算力"]}), 1),
    )
    stats, concepts = pressure_anomaly._sector_stats(df, df["_d"].max(), repo=object())
    assert stats["算力"]["up_count"] == 2
    assert stats["算力"]["limit_up_count"] == 1
    assert stats["算力"]["low_count"] == 1
    assert stats["算力"]["low_catchup"] == 1
    assert concepts["000001.SZ"] == ["算力"]


def test_recap_context_formats_windows_and_volume(monkeypatch):
    scan = {
        "date": "2026-11-27",
        "rows": [{
            "symbol": "000001.SZ", "name": "甲", "chgs": [0.05, 0.0, 0.0],
            "windows": {
                "3d": {"value": 0.18, "threshold": 0.20, "closeness": 0.90},
                "10d": {"value": 0.10, "threshold": 1.00, "closeness": 0.10},
                "30d": {"value": 0.05, "threshold": 2.00, "closeness": 0.03},
            },
            "max_closeness": 0.90, "status": "edge",
            "amount": 8.12e9, "turnover": 12.5, "vol_ratio": 0.78,
            "concept": "算力",
            "sector": {"avg_pct": 0.028, "up_count": 40, "down_count": 5,
                       "limit_up_count": 6, "low_catchup": 4, "low_count": 12,
                       "amount": 8.12e10},
            "minute": {"fade": 0.032, "tail30": -0.008},
        }],
    }
    monkeypatch.setattr(
        pressure_anomaly, "build_pressure_scan", lambda repo, top, end=None: scan
    )
    text = pressure_anomaly.build_recap_context(repo=object())
    assert "甲(000001.SZ)" in text
    assert "3日偏离+18.0%/20%(90%)" in text
    assert "10日偏离+10.0%/100%(10%)" in text
    assert "30日偏离+5.0%/200%(3%)" in text
    assert "成交81.2亿 换手12.5% 量比0.78" in text
    assert "低位补涨4/12只" in text
    assert "分时冲高回落3.2%" in text


def test_first_board_bridges_short_gap_between_limit_up_runs():
    rows = []
    day = date(2026, 11, 17)
    for boards in [1, 2, 3, 4, 5, 0, 0, 0, 0, 1]:
        rows.append({"symbol": "000001.SZ", "date": day, "close": 10.0, "consecutive_limit_ups": boards})
        day += timedelta(days=1)
    df = pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Utf8).alias("_d"))
    assert pressure_anomaly._first_board_date(df, "000001.SZ") == "2026-11-17"


def test_first_board_starts_new_cycle_after_long_breakdown():
    rows = []
    day = date(2026, 9, 1)
    for index in range(75):
        close = 10.0 if index < 65 else (7.0 if index < 71 else 7.2)
        boards = 1 if index == 74 else 0
        rows.append({"symbol": "000001.SZ", "date": day, "close": close,
                     "consecutive_limit_ups": boards})
        day += timedelta(days=1)
    df = pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Utf8).alias("_d"))
    assert pressure_anomaly._first_board_date(df, "000001.SZ") == str(rows[-1]["date"])
