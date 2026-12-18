"""ETF corporate actions from ELTDX. The optional SDK is opened per call."""
from __future__ import annotations

import math
import re
import time
from bisect import bisect_left
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

import numpy as np
import polars as pl

from app.data_providers.base import ProviderRequestError
from app.market_time import cn_today

SCHEMA = {
    "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
    "dividend": pl.Float64, "bonus": pl.Float64, "allot": pl.Float64,
    "allot_price": pl.Float64, "prev_close": pl.Float64,
}


def availability():
    try:
        from eltdx import TdxClient  # noqa: F401
    except (ImportError, OSError):
        return False, "ELTDX 行情库不可用"
    return True, "ok"


def _decimal(value):
    # Wire fields are float32. Recover the shortest decimal that round-trips.
    return Decimal(str(np.float32(value)))


def _previous_closes(client, code, oldest, cutoff):
    prices = {}
    for start in range(0, 80_000, 800):
        page = client.bars.get(code, period="day", adjust="none", start=start, count=800)
        for bar in page.bars:
            day = bar.time.date()
            if day <= cutoff and bar.amount > 0 and bar.volume_lots > 0:
                if not math.isfinite(bar.close) or bar.close <= 0:
                    raise ProviderRequestError(f"{code} 原始收盘价无效")
                prices[day] = bar.close
        if len(page.bars) < 800 or (prices and min(prices) < oldest):
            return prices
        time.sleep(0.1)
    raise ProviderRequestError(f"{code} 原始价格分页未完整")


def _factor_rows(client, symbol, block, start, end):
    actions = {}
    for record in block.records:
        if not record.date:
            raise ProviderRequestError(f"{symbol} 权息记录缺少日期")
        if not start <= record.date <= end:
            continue
        if record.category_raw not in (1, 11) or record.date in actions:
            raise ProviderRequestError(f"{symbol} {record.date} ETF 事件类型或同日组合待核实")
        actions[record.date] = record
    if not actions:
        return []
    code = block.exchange + block.code
    prices = _previous_closes(client, code, min(actions), end)
    days = sorted(prices)
    rows = []
    for day, event in sorted(actions.items()):
        pos = bisect_left(days, day)
        a, b, c, d = map(_decimal, (event.c1_value, event.c2_value, event.c3_value, event.c4_value))
        if not all(v.is_finite() for v in (a, b, c, d)):
            raise ProviderRequestError(f"{symbol} {day} 权息金额无效")
        if event.category_raw == 11 and a == b == d == 0 and c > 0:
            if not pos and days and days[0] >= day:
                # Initial share conversion before the first on-exchange trade.
                continue
            factor, cash, bonus = c, Decimal(0), c - 1
        elif event.category_raw == 1 and a > 0 and b == c == d == 0:
            cash, bonus = a / 10, Decimal(0)
            if not pos:
                raise ProviderRequestError(f"{symbol} {day} 分红缺少原始前收盘")
            prev = Decimal(str(prices[days[pos - 1]]))
            ref = (prev - cash).quantize(Decimal(".001"), rounding=ROUND_HALF_UP)
            if ref <= 0:
                raise ProviderRequestError(f"{symbol} {day} 除息参考价无效")
            factor = prev / ref
        else:
            raise ProviderRequestError(f"{symbol} {day} ETF 权息成分待核实")
        if not pos:
            raise ProviderRequestError(f"{symbol} {day} 缺少交易记录")
        rows.append((symbol, day, float(factor), float(cash), float(bonus), 0., 0., prices[days[pos - 1]]))
    return rows


class Provider:
    name = "eltdx_etf"
    builtin = True
    confirmed_empty_assets = frozenset({"etf"})
    config = SimpleNamespace(name=name, display_name="通达信 ETF 权息", datasets={"adj_factor": None}, path=None)

    def close(self):
        pass

    def get_adj_factors(self, symbols, start_time, end_time, asset_type="stock", on_chunk_done=None):
        from eltdx import TdxClient

        if asset_type != "etf":
            raise ProviderRequestError("通达信 ETF 权息只支持 ETF")
        targets = sorted(set(symbols))
        if any(not re.fullmatch(r"\d{6}\.(SH|SZ)", s) for s in targets):
            raise ProviderRequestError("通达信 ETF 权息仅支持沪深代码")
        start = start_time.date() if start_time else date.min
        end = min(end_time.date(), cn_today()) if end_time else cn_today()
        rows = []
        with TdxClient(timeout=8, pool_size=1, connections_per_server=1) as client:
            for start_idx in range(0, len(targets), 75):
                batch = targets[start_idx:start_idx + 75]
                codes = [s[-2:].lower() + s[:6] for s in batch]
                response = client.corporate.capital_changes(codes)
                blocks = {b.code + "." + b.exchange.upper(): b for b in response.blocks}
                if set(batch) != set(blocks) or len(response.blocks) != len(batch):
                    raise ProviderRequestError("通达信 ETF 权息响应未覆盖整个批次")
                for symbol in batch:
                    rows.extend(_factor_rows(client, symbol, blocks[symbol], start, end))
                if on_chunk_done:
                    on_chunk_done(start_idx // 75 + 1, (len(targets) + 74) // 75)
                time.sleep(0.25)
        return pl.DataFrame(rows, orient="row", schema=SCHEMA)
