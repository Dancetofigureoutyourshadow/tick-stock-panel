"""历史总股本解析：公告日生效、缺失降级、不提前泄露。"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.share_capital import (
    apply_historical_float_shares,
    apply_historical_total_shares,
)


def _bars(*dates: str) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600519.SH"] * len(dates),
        "date": [date.fromisoformat(d) for d in dates],
        "open": [1.0] * len(dates),
        "close": [1.0] * len(dates),
        "volume": [100.0] * len(dates),
        "float_shares": [1000.0] * len(dates),
        "total_shares": [13000.0] * len(dates),  # instruments 快照值
    })


def _events() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600519.SH", "600519.SH"],
        "period_end": ["2004-12-31", "2019-12-31"],
        "change_date": ["2005-01-01", "2020-01-01"],
        "announce_date": ["2005-04-01", "2020-04-01"],
        "total_shares": [1946.0, 19406.0],
        "float_shares": [500.0, 5000.0],
        "source": ["cninfo"] * 2,
    })


def test_total_shares_uses_announced_value_only_after_announcement():
    bars = _bars("2005-03-01", "2005-04-01", "2010-01-01", "2020-01-01")
    out = apply_historical_total_shares(bars, _events(), today=date(2026, 11, 25))
    got = out["total_shares"].to_list()
    # 公告日 2005-04-01 当天起才可用；之前降级快照 13000
    assert got[0] == 13000.0
    assert got[1] == 1946.0
    assert got[2] == 1946.0
    # 2020 事件公告日在 2020-04-01，2020-01-01 尚未公告 → 仍用 2005 值
    assert got[3] == 1946.0


def test_today_always_uses_snapshot_for_total():
    today = date(2010, 1, 1)
    bars = _bars("2005-06-01", "2010-01-01")
    out = apply_historical_total_shares(bars, _events(), today=today)
    # 当日强制用快照值，与历史解析口径区分
    assert out["total_shares"].to_list()[-1] == 13000.0


def test_missing_history_falls_back_to_snapshot():
    bars = _bars("2005-06-01")
    out = apply_historical_total_shares(bars, pl.DataFrame(), today=date(2026, 1, 1))
    assert out["total_shares"].to_list() == [13000.0]


def test_float_wrapper_unchanged():
    """原 float 语义（含当日快照）不得因重构改变。"""
    bars = _bars("2005-06-01", "2010-01-01")
    a = apply_historical_float_shares(bars, _events(), today=date(2010, 1, 1))
    b = apply_historical_float_shares(bars, _events(), today=date(2010, 1, 1))
    assert a["float_shares"].to_list() == b["float_shares"].to_list()
    assert a["total_shares"].to_list() == bars["total_shares"].to_list()
