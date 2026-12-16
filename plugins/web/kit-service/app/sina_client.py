"""Sina minute-K client (free JSONP endpoint, no extra dependency).

The service only ingests 1m bars; 5m/15m/30m/1h/2h are aggregated locally.
Sina serves the same 1m series as its public web chart (akshare wraps this
endpoint too), but without a token and without pulling akshare's dependency
tree. Bars are raw prices; the service aligns them to the panel's
forward-adjusted daily series afterwards.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx
import pandas as pd

from .adapter import DataError

logger = logging.getLogger(__name__)

SINA_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_kit=/"
    "CN_MarketDataService.getKLineData"
)
SINA_MAX_BARS = 1970
_JSONP = re.compile(r"=\((.*)\);\s*$", re.DOTALL)


def sina_code(symbol: str) -> str:
    core, sep, suffix = symbol.strip().upper().partition(".")
    if not sep or suffix not in {"SH", "SZ", "BJ"} or not core.isdigit():
        raise DataError(f"无法映射到新浪代码: {symbol!r}（需要 600000.SH 这种格式）。")
    return suffix.lower() + core


def parse_sina_bars(text: str) -> pd.DataFrame:
    match = _JSONP.search(text)
    if not match:
        raise DataError("新浪分钟接口返回格式异常（不是 JSONP）。")
    body = match.group(1).strip()
    if body in {"", "null", "[]"}:
        return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])
    try:
        rows: Any = json.loads(body)
    except ValueError as exc:
        raise DataError("新浪分钟接口返回的 JSON 无法解析。") from exc
    if not isinstance(rows, list):
        raise DataError("新浪分钟接口返回结构异常。")

    records: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            records.append(
                {
                    "datetime": pd.Timestamp(row["day"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("跳过新浪异常 K 线: %r", row)
    return pd.DataFrame.from_records(
        records, columns=["datetime", "open", "high", "low", "close", "volume"]
    )


class SinaClient:
    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                "Referer": "https://finance.sina.com.cn/",
                "Accept": "*/*",
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def minute_bars(
        self, symbol: str, *, limit: int = SINA_MAX_BARS
    ) -> pd.DataFrame:
        """Fetch 1m bars; other scales are aggregated locally from these."""
        limit = max(1, min(int(limit), SINA_MAX_BARS))
        code = sina_code(symbol)
        url = SINA_URL
        params = {"symbol": code, "scale": 1, "ma": "no", "datalen": limit}
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._client.get(url, params=params)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}", request=resp.request, response=resp
                    )
                resp.raise_for_status()
                return parse_sina_bars(resp.text)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.4 * (attempt + 1))
        raise DataError(f"新浪分钟接口请求失败：{last_error}")


__all__ = ["SINA_MAX_BARS", "SinaClient", "parse_sina_bars", "sina_code"]
