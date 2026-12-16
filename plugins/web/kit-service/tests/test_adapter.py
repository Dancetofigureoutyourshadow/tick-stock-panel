from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from app.adapter import (
    DataError,
    daily_rows_to_frame,
    fingerprint,
    minute_sessions_to_frame,
    trim_context,
    validate_coverage,
    warmup_bars,
)


def _daily_rows(n: int = 260, start: date = date(2025, 1, 2)) -> list[dict]:
    rows = []
    day = start
    price = 10.0
    while len(rows) < n:
        if day.weekday() < 5:
            price *= 1.001
            rows.append(
                {
                    "date": day.isoformat(),
                    "open": price - 0.05,
                    "high": price + 0.1,
                    "low": price - 0.1,
                    "close": price,
                    "volume": 1000 + len(rows),
                }
            )
        day += timedelta(days=1)
    return rows


def _trading_days(rows: list[dict]) -> list[date]:
    return [date.fromisoformat(r["date"]) for r in rows]


def test_daily_rows_become_1500_bars_and_drop_live() -> None:
    rows = _daily_rows()
    live = dict(rows[-1], is_live=True)
    frame, dropped = daily_rows_to_frame([*rows[:-1], live])
    assert dropped == 1
    assert frame["datetime"].dt.time.iloc[-1] == datetime.strptime("15:00", "%H:%M").time()
    assert frame.iloc[-1]["close"] == pytest.approx(rows[-2]["close"])


def test_daily_ohlc_violation_is_rejected() -> None:
    rows = _daily_rows(5)
    rows[2]["high"] = rows[2]["low"] - 1
    with pytest.raises(DataError, match="OHLC"):
        daily_rows_to_frame(rows)


def test_duplicate_timestamp_is_rejected() -> None:
    rows = _daily_rows(5)
    rows.append(dict(rows[-1]))
    with pytest.raises(DataError, match="重复"):
        daily_rows_to_frame(rows)


def test_fingerprint_changes_with_values() -> None:
    frame, _ = daily_rows_to_frame(_daily_rows(30))
    first = fingerprint(frame)
    frame2 = frame.copy()
    frame2.loc[0, "close"] += 0.01
    assert fingerprint(frame2) != first
    assert fingerprint(frame) == first


def test_daily_coverage_requires_consecutive_trading_days() -> None:
    rows = _daily_rows(260)
    frame, _ = daily_rows_to_frame(rows)
    days = _trading_days(rows)
    validate_coverage(frame, "1d", days)

    holed = frame.drop(index=len(frame) - 10).reset_index(drop=True)
    with pytest.raises(DataError, match="不连续"):
        validate_coverage(holed, "1d", days)


def test_short_window_is_rejected() -> None:
    rows = _daily_rows(240)
    frame, _ = daily_rows_to_frame(rows)
    days = _trading_days(rows)
    with pytest.raises(DataError, match="需要 250 根"):
        validate_coverage(frame, "1d", days)


def _session_times() -> list[str]:
    minutes = list(range(9 * 60 + 31, 11 * 60 + 31)) + list(range(13 * 60 + 1, 15 * 60 + 1))
    return [f"{m // 60:02d}:{m % 60:02d}:00" for m in minutes]


def test_minute_sessions_reject_partial_days() -> None:
    day = date(2026, 11, 10)
    sessions = []
    for i in range(5):
        d = (day + timedelta(days=i)).isoformat()
        rows = [
            {
                "datetime": f"{d} {t}",
                "open": 10,
                "high": 10.1,
                "low": 9.9,
                "close": 10,
                "volume": 100,
            }
            for t in _session_times()
        ]
        sessions.append({"date": d, "rows": rows, "partial": i == 1})
    with pytest.raises(DataError, match="不完整"):
        minute_sessions_to_frame({"sessions": sessions}, scale="1m")


def test_minute_window_validates_bar_counts() -> None:
    start = date(2026, 11, 2)
    trade_days = []
    d = start
    while len(trade_days) < 5:
        if d.weekday() < 5:
            trade_days.append(d)
        d += timedelta(days=1)
    sessions = []
    for d in trade_days:
        rows = [
            {
                "datetime": f"{d.isoformat()} {t}",
                "open": 10,
                "high": 10.1,
                "low": 9.9,
                "close": 10,
                "volume": 100,
            }
            for t in _session_times()
        ]
        sessions.append({"date": d.isoformat(), "rows": rows, "partial": False})
    frame = minute_sessions_to_frame({"sessions": sessions}, scale="1m")
    validate_coverage(frame, "1m", trade_days)

    bad = frame.drop(index=5).reset_index(drop=True)
    extra = {
        "datetime": pd.Timestamp(f"{trade_days[-1].isoformat()} 15:01:00"),
        "open": 10,
        "high": 10.1,
        "low": 9.9,
        "close": 10,
        "volume": 100,
    }
    bad = pd.concat([bad, pd.DataFrame([extra])], ignore_index=True).sort_values("datetime")
    bad = bad.reset_index(drop=True)
    with pytest.raises(DataError, match="每日根数"):
        validate_coverage(bad, "1m", trade_days)


def test_warmup_and_trim() -> None:
    assert warmup_bars("1d") == 68
    assert warmup_bars("1m") == 14408
    assert warmup_bars("2h") == 128
    frame, _ = daily_rows_to_frame(_daily_rows(260))
    trimmed = trim_context(frame, "1d")
    assert len(trimmed) == 260
    assert pd.api.types.is_datetime64_any_dtype(trimmed["datetime"])


def _minute_session(day: date, *, stamps: list[str] | None = None) -> dict:
    stamps = stamps or _session_times()
    rows = [
        {
            "datetime": f"{day.isoformat()} {stamp}",
            "open": 10 + i / 1000,
            "high": 10 + i / 1000 + 0.02,
            "low": 10 + i / 1000 - 0.02,
            "close": 10 + i / 1000,
            "volume": 100 + i,
        }
        for i, stamp in enumerate(stamps)
    ]
    return {"date": day.isoformat(), "rows": rows, "partial": False}


def test_minute_5m_bars_are_aggregated_from_1m() -> None:
    day = date(2026, 11, 10)
    frame = minute_sessions_to_frame({"sessions": [_minute_session(day)]}, scale="5m")
    assert len(frame) == 48
    stamps = frame["datetime"].dt.strftime("%H:%M").tolist()
    assert stamps[0] == "09:35" and stamps[-1] == "15:00"
    assert "12:00" not in stamps and "13:05" in stamps
    first = frame.iloc[0]
    src = _minute_session(day)["rows"][:5]
    assert first["open"] == pytest.approx(src[0]["open"])
    assert first["high"] == pytest.approx(max(r["high"] for r in src))
    assert first["low"] == pytest.approx(min(r["low"] for r in src))
    assert first["close"] == pytest.approx(src[-1]["close"])
    assert first["volume"] == pytest.approx(sum(r["volume"] for r in src))


def test_minute_30m_uses_session_grid() -> None:
    day = date(2026, 11, 10)
    frame = minute_sessions_to_frame({"sessions": [_minute_session(day)]}, scale="30m")
    assert frame["datetime"].dt.strftime("%H:%M").tolist() == [
        "10:00",
        "10:30",
        "11:00",
        "11:30",
        "13:30",
        "14:00",
        "14:30",
        "15:00",
    ]


def test_opening_auction_bar_is_dropped() -> None:
    day = date(2026, 11, 10)
    stamps = ["09:30:00", *_session_times()]
    frame = minute_sessions_to_frame({"sessions": [_minute_session(day, stamps=stamps)]}, scale="1m")
    assert len(frame) == 240
    assert frame["datetime"].iloc[0] == pd.Timestamp(f"{day.isoformat()} 09:31:00")


def test_start_stamped_minutes_are_shifted() -> None:
    day = date(2026, 11, 10)
    stamps = [
        f"{m // 60:02d}:{m % 60:02d}:00"
        for m in [9 * 60 + 30 + i for i in range(120)] + [13 * 60 + i for i in range(120)]
    ]
    frame = minute_sessions_to_frame({"sessions": [_minute_session(day, stamps=stamps)]}, scale="1m")
    assert len(frame) == 240
    assert frame["datetime"].iloc[0] == pd.Timestamp(f"{day.isoformat()} 09:31:00")
    assert frame["datetime"].iloc[-1] == pd.Timestamp(f"{day.isoformat()} 15:00:00")


def test_incomplete_minute_day_is_rejected() -> None:
    day = date(2026, 11, 10)
    session = _minute_session(day)
    session["rows"] = session["rows"][:-1]
    with pytest.raises(DataError, match="每日根数"):
        minute_sessions_to_frame({"sessions": [session]}, scale="1m")
