from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd
import pytest

from app.adapter import DataError, apply_qfq_factors, one_minute_to_frame
from app.service import KitService
from app.settings import Settings
from app.sina_client import parse_sina_bars, sina_code


def _times(start: time, end: time, step: int) -> list[time]:
    out: list[time] = []
    cur = datetime.combine(date(2026, 1, 1), start)
    stop = datetime.combine(date(2026, 1, 1), end)
    while cur <= stop:
        out.append(cur.time())
        cur = cur.replace(minute=cur.minute + step) if cur.minute + step < 60 else (
            cur.replace(hour=cur.hour + 1, minute=cur.minute + step - 60)
        )
    return out


def _one_minute_session() -> list[time]:
    return [
        t
        for t in _times(time(9, 31), time(11, 30), 1) + _times(time(13, 1), time(15, 0), 1)
        if t not in (time(14, 58), time(14, 59))
    ]


def _bars(day: date, *, price: float = 10.0) -> list[dict]:
    rows = []
    for i, ts in enumerate(_one_minute_session()):
        px = price + i * 0.001
        rows.append(
            {
                "datetime": datetime.combine(day, ts),
                "open": px,
                "high": px + 0.002,
                "low": px - 0.002,
                "close": px,
                "volume": 100.0 + i,
            }
        )
    return rows


def test_sina_code_mapping():
    assert sina_code("600000.SH") == "sh600000"
    assert sina_code("000001.SZ") == "sz000001"
    assert sina_code("920002.BJ") == "bj920002"
    with pytest.raises(DataError):
        sina_code("000001")


def test_parse_sina_jsonp():
    payload = [
        {"day": "2026-11-16 15:00:00", "open": "12.3", "high": "12.4", "low": "12.2", "close": "12.35", "volume": "100"}
    ]
    text = "/*<script>location.href='//sina.com';</script>*/\nvar _x=(" + json.dumps(payload) + ");"
    df = parse_sina_bars(text)
    assert list(df.columns) == ["datetime", "open", "high", "low", "close", "volume"]
    assert df.iloc[0]["close"] == pytest.approx(12.35)
    assert parse_sina_bars("var _x=(null);").empty


def test_one_minute_fills_closing_auction_minutes():
    day = date(2026, 11, 16)
    raw = pd.DataFrame.from_records(_bars(day))
    assert len(raw) == 238
    frame, warnings = one_minute_to_frame(raw, scale="1m", source="test")
    assert warnings == []
    assert len(frame) == 240
    auction = frame[frame["datetime"].dt.time == time(14, 58)].iloc[0]
    prev = frame[frame["datetime"].dt.time == time(14, 57)].iloc[0]
    assert auction["close"] == pytest.approx(prev["close"])
    assert auction["volume"] == 0
    assert frame["datetime"].dt.time.iloc[-1] == time(15, 0)


def test_one_minute_aggregates_to_5m():
    raw = pd.DataFrame.from_records(
        _bars(date(2026, 11, 16)) + _bars(date(2026, 11, 17), price=11.0)
    )
    frame, warnings = one_minute_to_frame(raw, scale="5m", source="test")
    assert warnings == []
    assert len(frame) == 96
    first = frame.iloc[0]
    assert first["datetime"].time() == time(9, 35)
    assert first["open"] == pytest.approx(10.0)
    assert first["close"] == pytest.approx(10.004)
    assert first["volume"] == pytest.approx(sum(100.0 + i for i in range(5)))


def test_one_minute_aggregates_to_2h():
    raw = pd.DataFrame.from_records(
        _bars(date(2026, 11, 16)) + _bars(date(2026, 11, 17), price=11.0)
    )
    frame, _ = one_minute_to_frame(raw, scale="2h", source="test")
    assert len(frame) == 4
    assert list(frame["datetime"].dt.time) == [time(11, 30), time(15, 0)] * 2


def test_one_minute_drops_truncated_edges():
    raw = pd.DataFrame.from_records(
        _bars(date(2026, 11, 10))[:80]
        + _bars(date(2026, 11, 11))
        + _bars(date(2026, 11, 12))[:30]
    )
    frame, warnings = one_minute_to_frame(raw, scale="1m", source="test")
    assert len(frame) == 240
    assert {d.date() for d in frame["datetime"]} == {date(2026, 11, 11)}
    assert any("不完整" in w for w in warnings)


def test_one_minute_middle_incomplete_day_rejected():
    raw = pd.DataFrame.from_records(
        _bars(date(2026, 11, 10))
        + _bars(date(2026, 11, 11))[:200]
        + _bars(date(2026, 11, 12))
    )
    with pytest.raises(DataError, match="每日根数不完整"):
        one_minute_to_frame(raw, scale="1m", source="test")


def test_apply_qfq_factors():
    raw = pd.DataFrame.from_records(
        [
            {"datetime": datetime(2026, 9, 1, 10, 0), "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0},
            {"datetime": datetime(2026, 9, 2, 10, 0), "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0},
        ]
    )
    rows = [
        {"date": "2026-09-01", "close": 9.0, "raw_close": 10.0},
        {"date": "2026-09-02", "close": 10.0, "raw_close": 10.0},
    ]
    out, warnings = apply_qfq_factors(raw, rows)
    assert warnings == []
    assert out["close"].tolist() == pytest.approx([9.0, 10.0])

    raw_again = pd.DataFrame.from_records(
        [{"datetime": datetime(2026, 9, 2, 10, 0), "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0}]
    )
    _, missing = apply_qfq_factors(raw_again, [])
    assert missing and "复权因子" in missing[0]


class _FakeSina:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame
        self.calls: list[tuple[str, int]] = []

    async def minute_bars(self, symbol: str, *, limit: int = 1970) -> pd.DataFrame:
        self.calls.append((symbol, limit))
        return self.frame


class _FakePanel:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def daily(self, symbol: str, *, start_date: str, end_date: str) -> list[dict]:
        return self.rows


def test_service_uses_sufficient_1m_source_and_adjusts(tmp_path: Path):
    days = [date(2026, 11, day) for day in range(9, 14)]
    raw = pd.DataFrame.from_records([bar for day in days for bar in _bars(day)])
    sina = _FakeSina(raw)
    panel = _FakePanel(
        [
            {"date": day.isoformat(), "close": 9.0, "raw_close": 10.0}
            for day in days
        ]
    )
    service = KitService(
        Settings(results_dir=tmp_path / "results", minute_source="sina"),
        engine=object(),
        panel=panel,
        sina=sina,
    )
    frame, warnings = asyncio.run(service._fetch_minute_frame("000001.SZ", "1m", days[-1]))
    assert sina.calls == [("000001.SZ", 1970)]
    assert warnings == []
    assert len(frame) == 1200
    assert frame["close"].iloc[0] == pytest.approx(10.0 * 0.9)
    asyncio.run(service.close())


def test_service_rejects_insufficient_sina_history_for_5m(tmp_path: Path):
    raw = pd.DataFrame.from_records(_bars(date(2026, 11, 12)) + _bars(date(2026, 11, 13)))
    sina = _FakeSina(raw)
    service = KitService(
        Settings(results_dir=tmp_path / "results", minute_source="sina"),
        engine=object(), panel=_FakePanel([]), sina=sina,
    )
    try:
        with pytest.raises(DataError, match="5m 窗口需要 960 根"):
            asyncio.run(service._fetch_minute_frame("000001.SZ", "5m", date(2026, 11, 13)))
        assert sina.calls == [("000001.SZ", 1970)]
    finally:
        asyncio.run(service.close())
