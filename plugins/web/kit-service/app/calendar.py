"""A-share trading calendar: panel index daily first, bundled CSV as fallback."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .adapter import DataError
from .panel_client import PanelClient, PanelError

CALENDAR_INDEX_SYMBOL = "000001.SH"


def _normalize_days(values: list[date]) -> list[date]:
    return sorted(set(values))


def _read_csv_days(path: Path) -> list[date]:
    if not path.is_file():
        return []
    df = pd.read_csv(path, encoding="utf-8-sig")
    if df.empty:
        return []
    col = df.iloc[:, 0].astype(str).str.strip()
    parsed = pd.to_datetime(col, format="%Y%m%d", errors="coerce")
    if parsed.isna().all():
        parsed = pd.to_datetime(col, errors="coerce")
    days = [ts.date() for ts in parsed.dropna()]
    return _normalize_days(days)


class TradingCalendar:
    def __init__(self, days: list[date], *, source: str) -> None:
        if not days:
            raise DataError(
                "无法构建交易日历：面板指数日K为空，且 data/trade_dates.csv 不可用。"
            )
        self.days = _normalize_days(days)
        self.source = source
        self._index = {d: i for i, d in enumerate(self.days)}

    @classmethod
    async def load(
        cls,
        client: PanelClient,
        *,
        data_root: Path,
        around: date,
        lookback_days: int = 900,
        forward_days: int = 0,
    ) -> TradingCalendar:
        start = (around - timedelta(days=lookback_days)).isoformat()
        end = (around + timedelta(days=forward_days + 1)).isoformat()
        try:
            rows = await client.index_daily(CALENDAR_INDEX_SYMBOL, start_date=start, end_date=end)
            days = [_parse_day(r.get("date")) for r in rows if r.get("date")]
            if days:
                return cls(days, source=f"panel:{CALENDAR_INDEX_SYMBOL}")
        except PanelError:
            pass
        except DataError:
            pass

        csv_days = _read_csv_days(data_root / "trade_dates.csv")
        if csv_days:
            return cls(csv_days, source="data/trade_dates.csv")
        raise DataError(
            "无法获取交易日历：面板 /api/index/daily 无数据，且 data/trade_dates.csv 缺失。"
            "请在 kit-service 启动前确认指数日K可用（需要 read:market）。"
        )

    def contains(self, day: date) -> bool:
        return day in self._index

    def last_on_or_before(self, day: date) -> date | None:
        candidates = [d for d in self.days if d <= day]
        return candidates[-1] if candidates else None

    def numpy_days(self) -> np.ndarray:
        return np.array(self.days, dtype="datetime64[D]")

    def window_days(self, n: int, *, ending: date) -> list[date]:
        idx = self._index.get(ending)
        if idx is None or idx + 1 < n:
            raise DataError(f"交易日历不包含足够历史（需要 {n} 日，截止 {ending}）。")
        return self.days[idx + 1 - n : idx + 1]

    def future_days(self, n: int, *, after: date) -> list[date]:
        idx = self._index.get(after)
        if idx is None:
            return []
        return self.days[idx + 1 : idx + 1 + n]


def _parse_day(value: object) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])
