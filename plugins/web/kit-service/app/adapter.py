"""Panel JSON -> KiT input frame, with the data-contract checks from the plan.

KiT consumes exactly ``datetime, open, high, low, close, volume`` (adjusted
prices, Beijing wall clock). This module is the only place that converts panel
payloads, so unit/basis/timezone mistakes stay in one auditable boundary.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np
import pandas as pd

MARKET = "ashare"

# Fixed model windows (must match the checkpoint config; engine asserts at load).
SCALE_WINDOWS: dict[str, tuple[int, int]] = {
    "1m": (1200, 120),
    "5m": (960, 96),
    "15m": (800, 64),
    "30m": (640, 40),
    "1h": (400, 20),
    "2h": (360, 20),
    "1d": (250, 20),
}

BARS_PER_DAY: dict[str, int] = {
    "1m": 240,
    "5m": 48,
    "15m": 16,
    "30m": 8,
    "1h": 4,
    "2h": 2,
    "1d": 1,
}

SCALE_MINUTES: dict[str, int] = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "2h": 120,
    "1d": 1440,
}

# The 1m source (Sina) keeps ~9 sessions, so only the 1m window is always
# reachable; 5m needs 20 sessions and works when the panel's 1m cache has them.
# 15m+ need 50-180 sessions of 1m and stay disabled until such a source exists.
ENABLED_SCALES: tuple[str, ...] = ("1d", "1m", "5m")

DAILY_CLOSE_TIME = time(15, 0)
SESSION_START = time(9, 30)
MORNING_END = time(11, 30)
AFTERNOON_START = time(13, 0)
SESSION_MINUTES = 240
MINUTE_COLUMNS = ("datetime", "open", "high", "low", "close", "volume")


class DataError(RuntimeError):
    """Input data cannot be used for a prediction; message is user-facing."""


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, DAILY_CLOSE_TIME)
    ts = pd.Timestamp(value)
    if ts is pd.NaT:
        raise DataError(f"无法解析时间: {value!r}")
    return ts.to_pydatetime().replace(tzinfo=None)


def _coerce_float(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise DataError(f"数值字段无法解析: {value!r}") from exc
    if not math.isfinite(out):
        raise DataError("行情包含 NaN/Inf，拒绝生成预测。")
    return out


def _validate_frame(df: pd.DataFrame, *, scale: str, source: str) -> pd.DataFrame:
    missing = [c for c in MINUTE_COLUMNS if c not in df.columns]
    if missing:
        raise DataError(f"{source} 数据缺少字段: {', '.join(missing)}")

    df = df.loc[:, list(MINUTE_COLUMNS)].copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if df[list(MINUTE_COLUMNS)].isna().any().any():
        raise DataError(f"{source} 数据包含空值或非数值，拒绝生成预测。")

    prices = df[["open", "high", "low", "close"]]
    if (prices <= 0).any().any():
        raise DataError(f"{source} 数据包含非正价格，拒绝生成预测。")
    if (df["volume"] < 0).any():
        raise DataError(f"{source} 数据包含负成交量，拒绝生成预测。")

    high_ok = df["high"] >= prices[["open", "close", "low"]].max(axis=1) - 1e-6
    low_ok = df["low"] <= prices[["open", "close", "high"]].min(axis=1) + 1e-6
    if not high_ok.all() or not low_ok.all():
        bad = int((~high_ok | ~low_ok).sum())
        raise DataError(f"{source} 数据有 {bad} 根 K 线 OHLC 不自洽（high/low 与 open/close 冲突）。")

    df = df.sort_values("datetime", kind="stable").reset_index(drop=True)
    dup = df["datetime"].duplicated()
    if dup.any():
        sample = df.loc[dup, "datetime"].head(3).astype(str).tolist()
        raise DataError(f"{source} 数据存在重复时间戳: {', '.join(sample)}")

    if scale == "1d":
        expected = df["datetime"].dt.time == DAILY_CLOSE_TIME
        if not expected.all():
            raise DataError("日 K 时间未归一到 15:00，适配层拒绝继续。")
    else:
        bad = df["datetime"].dt.time.isin({time(12, 0), time(0, 0)})
        if bad.all():
            raise DataError(f"{source} 分钟时间列疑似日期而非时间，拒绝生成预测。")
    return df


def daily_rows_to_frame(rows: Iterable[dict[str, Any]], *, asof: str | None = None) -> tuple[pd.DataFrame, int]:
    """Panel /api/kline/daily rows -> KiT frame. Returns (frame, dropped_live_rows)."""
    records: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        if row.get("is_live"):
            dropped += 1
            continue
        d = _as_date(row.get("date"))
        if asof and d > _as_date(asof):
            continue
        records.append(
            {
                "datetime": datetime.combine(d, DAILY_CLOSE_TIME),
                "open": _coerce_float(row.get("open")),
                "high": _coerce_float(row.get("high")),
                "low": _coerce_float(row.get("low")),
                "close": _coerce_float(row.get("close")),
                "volume": _coerce_float(row.get("volume")),
            }
        )
    if not records:
        raise DataError("面板没有返回可用的日 K（可能停牌、超出本地范围或数据源无能力）。")
    return _validate_frame(pd.DataFrame.from_records(records), scale="1d", source="日K"), dropped


def minute_sessions_to_frame(payload: dict[str, Any], *, scale: str) -> pd.DataFrame:
    if scale not in BARS_PER_DAY or scale == "1d":
        raise DataError(f"不支持的分钟尺度: {scale}")
    sessions = payload.get("sessions") or []
    if not sessions:
        raise DataError(
            "面板没有该标的的分钟数据（minute-range 为空）。"
            "请确认数据源具备分钟能力，或先启用全量分钟落盘。"
        )

    records: list[dict[str, Any]] = []
    partial_days: list[str] = []
    for session in sessions:
        day = str(session.get("date") or "")
        if session.get("partial"):
            partial_days.append(day)
        for row in session.get("rows") or []:
            records.append(
                {
                    "datetime": _as_datetime(row.get("datetime")),
                    "open": _coerce_float(row.get("open")),
                    "high": _coerce_float(row.get("high")),
                    "low": _coerce_float(row.get("low")),
                    "close": _coerce_float(row.get("close")),
                    "volume": _coerce_float(row.get("volume")),
                }
            )
    if not records:
        raise DataError("面板分钟接口没有返回任何 K 线。")
    if partial_days:
        sample = ", ".join(partial_days[:3])
        raise DataError(
            f"分钟数据存在不完整交易日（{sample}），KiT 需要连续完整时段，拒绝生成预测。"
            "请先补齐分钟数据或换一个锚点日。"
        )
    frame = pd.DataFrame.from_records(records)
    frame = _normalize_minute_bars(frame, scale)
    return _validate_frame(frame, scale=scale, source=f"{scale} 分钟K")


def _drop_partial_edges(df: pd.DataFrame, expected: int, warnings: list[str]) -> pd.DataFrame:
    """Drop the truncated first/last day a fixed-length minute fetch returns."""
    for side in ("head", "tail"):
        dates = df["datetime"].dt.date
        counts = df.groupby(dates).size()
        if len(counts) <= 1 or int(counts.iloc[0 if side == "head" else -1]) >= expected:
            continue
        day = counts.index[0 if side == "head" else -1]
        df = df.loc[df["datetime"].dt.date != day].reset_index(drop=True)
        if side == "tail":
            warnings.append("已忽略最新未收盘（不完整）交易日的分钟 K 线。")
    return df


def _fill_closing_auction_minutes(df: pd.DataFrame) -> pd.DataFrame:
    """Sina omits 14:58/14:59 (closing auction); fill them flat with zero volume."""
    rows: list[dict[str, Any]] = []
    for day, part in df.groupby(df["datetime"].dt.date, sort=True):
        part = part.sort_values("datetime")
        times = set(part["datetime"].dt.time)
        if (
            len(part) == SESSION_MINUTES - 2
            and time(14, 58) not in times
            and time(14, 59) not in times
            and time(15, 0) in times
        ):
            prev_close = float(part["close"].iloc[-2])
            for minute in (58, 59):
                rows.append(
                    {
                        "datetime": datetime.combine(day, time(14, minute)),
                        "open": prev_close,
                        "high": prev_close,
                        "low": prev_close,
                        "close": prev_close,
                        "volume": 0.0,
                    }
                )
        rows.extend(part.to_dict("records"))
    return pd.DataFrame.from_records(rows)


def one_minute_to_frame(
    df: pd.DataFrame, *, scale: str, source: str
) -> tuple[pd.DataFrame, list[str]]:
    """External 1m bars -> KiT frame; aggregate to ``scale`` locally."""
    if scale not in BARS_PER_DAY or scale == "1d":
        raise DataError(f"不支持的分钟尺度: {scale}")
    if df.empty:
        raise DataError(f"{source} 没有返回任何 1 分钟 K 线。")

    warnings: list[str] = []
    df = df.loc[:, list(MINUTE_COLUMNS)].copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    stamps = pd.to_datetime(df["datetime"])
    if getattr(stamps.dtype, "tz", None) is not None:
        stamps = stamps.dt.tz_localize(None)
    df["datetime"] = stamps
    df = df.sort_values("datetime", kind="stable").drop_duplicates("datetime").reset_index(drop=True)

    df = _fill_closing_auction_minutes(df)
    df = _drop_partial_edges(df, SESSION_MINUTES, warnings)
    if df.empty:
        raise DataError(f"{source} 没有可用的完整 1 分钟交易日。")

    frame = _normalize_minute_bars(df, scale)
    frame = _validate_frame(frame, scale=scale, source=f"{source} {scale} 分钟K")
    return frame, warnings


def apply_qfq_factors(
    df: pd.DataFrame, daily_rows: Iterable[dict[str, Any]]
) -> tuple[pd.DataFrame, list[str]]:
    """Align raw minute prices to the panel's forward-adjusted daily series."""
    factors: dict[date, float] = {}
    for row in daily_rows:
        try:
            day = _as_date(row.get("date"))
            adjusted = float(row.get("close"))
            raw = float(row.get("raw_close"))
        except (TypeError, ValueError, DataError):
            continue
        if adjusted > 0 and raw > 0:
            factors[day] = adjusted / raw
    if not factors:
        return df, ["面板未返回复权因子，分钟 K 使用原始价格（可能与日 K 口径不一致）。"]

    series = pd.Series(factors, dtype="float64").sort_index()
    bar_days = pd.to_datetime(df["datetime"]).dt.date
    multiplier = series.reindex(bar_days, method="ffill").fillna(1.0).to_numpy()

    out = df.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = out[col].to_numpy(dtype="float64") * multiplier
    return out, []


def required_days(scale: str) -> int:
    return math.ceil(SCALE_WINDOWS[scale][0] / BARS_PER_DAY[scale])


def _bar_elapsed(ts: datetime) -> int:
    """Minutes since 09:30 in trading time (lunch break excluded), bar-close stamped."""
    t = ts.time()
    if SESSION_START < t <= MORNING_END:
        return (t.hour - 9) * 60 + t.minute - 30
    if AFTERNOON_START < t <= DAILY_CLOSE_TIME:
        return 120 + (t.hour - 13) * 60 + t.minute
    raise DataError(f"分钟时间 {t:%H:%M} 不在 A 股连续竞价时段内，拒绝生成预测。")


def _elapsed_stamp(day: date, elapsed: int) -> datetime:
    if elapsed <= 120:
        return datetime.combine(day, SESSION_START) + timedelta(minutes=elapsed)
    return datetime.combine(day, AFTERNOON_START) + timedelta(minutes=elapsed - 120)


def _normalize_minute_bars(df: pd.DataFrame, scale: str) -> pd.DataFrame:
    """Normalize panel 1m bars to KiT convention, then aggregate to ``scale``.

    The panel stores 1m bars close-stamped (09:31..15:00), but some days also carry
    a 09:30 opening-auction stub; drop it. If a day has 09:30 and no 15:00 it is
    start-stamped instead, so shift by one minute. Target bars stay close-stamped.
    """
    times = df["datetime"].dt.time
    if (times == DAILY_CLOSE_TIME).any():
        if (times == SESSION_START).any():
            df = df.loc[times != SESSION_START]
    elif (times == SESSION_START).any():
        shifted = pd.to_datetime(df["datetime"]) + pd.DateOffset(minutes=1)
        df = df.assign(datetime=shifted)
    df = df.sort_values("datetime", kind="stable").reset_index(drop=True)

    counts = df.groupby(df["datetime"].dt.date).size()
    bad = {str(d): int(n) for d, n in counts.items() if int(n) != SESSION_MINUTES}
    if bad:
        detail = ", ".join(f"{d}:{n}/{SESSION_MINUTES}" for d, n in list(bad.items())[:3])
        raise DataError(f"{scale} 分钟K 每日根数不完整（{detail}），拒绝生成预测。")
    if scale == "1m":
        return df

    step = SCALE_MINUTES[scale]
    elapsed = pd.Series([_bar_elapsed(ts) for ts in df["datetime"]], index=df.index)
    buckets = ((elapsed + step - 1) // step) * step
    rows: list[dict[str, Any]] = []
    for (day, end), part in df.groupby([df["datetime"].dt.date, buckets], sort=True):
        if len(part) != step:
            raise DataError(
                f"{day} 的 {scale} 聚合桶不完整（{len(part)}/{step} 根），拒绝生成预测。"
            )
        rows.append(
            {
                "datetime": _elapsed_stamp(day, int(end)),
                "open": float(part["open"].iloc[0]),
                "high": float(part["high"].max()),
                "low": float(part["low"].min()),
                "close": float(part["close"].iloc[-1]),
                "volume": float(part["volume"].sum()),
            }
        )
    return pd.DataFrame.from_records(rows)


def warmup_bars(scale: str, half_life_days: float = 5.0) -> int:
    """Bars fetched before the context window so the volume EMA is warmed up."""
    return math.ceil(12.0 * half_life_days * BARS_PER_DAY[scale]) + 8


def trim_context(df: pd.DataFrame, scale: str, *, half_life_days: float = 5.0) -> pd.DataFrame:
    """Keep the context window plus EMA warmup; the model still uses the last Lc bars."""
    Lc, _ = SCALE_WINDOWS[scale]
    keep = Lc + warmup_bars(scale, half_life_days)
    return df.tail(keep).reset_index(drop=True)


def context_bars(df: pd.DataFrame, scale: str) -> pd.DataFrame:
    Lc, _ = SCALE_WINDOWS[scale]
    return df.tail(Lc).reset_index(drop=True)


def anchor_bar(df: pd.DataFrame) -> datetime:
    if df.empty:
        raise DataError("窗口为空。")
    return pd.Timestamp(df["datetime"].iloc[-1]).to_pydatetime().replace(tzinfo=None)


def validate_coverage(
    df: pd.DataFrame, scale: str, trading_days: Sequence[date]
) -> None:
    """Reject windows that are not the last Lc bars of consecutive trading days."""
    Lc, _ = SCALE_WINDOWS[scale]
    ctx = context_bars(df, scale)
    if len(ctx) < Lc:
        raise DataError(
            f"历史仅 {len(ctx)} 根，KiT 的 {scale} 窗口需要 {Lc} 根（上游补零会污染预测，已拒绝）。"
        )

    days = sorted({_as_date(v) for v in pd.to_datetime(ctx["datetime"]).dt.date})
    anchor = days[-1]
    if not trading_days:
        raise DataError("交易日历为空，无法校验窗口连续性。")
    try:
        anchor_idx = trading_days.index(anchor)
    except ValueError as exc:
        raise DataError(f"锚点日 {anchor} 不在面板交易日历中。") from exc

    n_days = Lc if scale == "1d" else math.ceil(Lc / BARS_PER_DAY[scale])
    if anchor_idx + 1 < n_days:
        raise DataError("交易日历长度不足以覆盖窗口。")
    expected = list(trading_days[anchor_idx + 1 - n_days : anchor_idx + 1])
    if days != expected:
        missing = [d.isoformat() for d in expected if d not in set(days)]
        raise DataError(
            f"窗口内交易日不连续（缺失: {', '.join(missing[:5]) or '未知'}）。"
            "停牌/缺口会破坏 KiT 的连续序列假设，请换标的或换锚点。"
        )

    if scale != "1d":
        counts = ctx.groupby(ctx["datetime"].dt.date).size()
        expected_bars = BARS_PER_DAY[scale]
        bad = {str(d): int(n) for d, n in counts.items() if int(n) != expected_bars}
        if bad:
            detail = ", ".join(f"{d}:{n}/{expected_bars}" for d, n in list(bad.items())[:3])
            raise DataError(f"分钟 K 每日根数不完整（{detail}），拒绝生成预测。")


def fingerprint(df: pd.DataFrame) -> str:
    """Stable digest over the exact OHLCV values used by the model."""
    h = hashlib.sha256()
    h.update(pd.to_datetime(df["datetime"]).to_numpy("datetime64[ns]").tobytes())
    for col in ("open", "high", "low", "close", "volume"):
        h.update(np.ascontiguousarray(df[col].to_numpy(dtype=np.float64)).tobytes())
    return h.hexdigest()


def default_fetch_start(asof: date, scale: str) -> date:
    """Conservative calendar-day lookback for the panel request."""
    if scale == "1d":
        return asof - timedelta(days=int(SCALE_WINDOWS["1d"][0] * 1.75) + 120)
    return asof - timedelta(days=40)
