"""A-share and ETF price-limit rules shared by indicators, backtests, and APIs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from functools import lru_cache

import numpy as np
import polars as pl

from app.etf_rules import ETF_PATTERN, etf_rules, is_etf_symbol

MAIN_BOARD_ST_LIMIT_CHANGE_DATE = date(2026, 7, 6)
# 创业板注册制改革首日: 此前创业板与主板同为 ±10% (风险警示股 ±5%), 当日起 ±20%。
GEM_20PCT_LIMIT_START_DATE = date(2020, 8, 24)

MAIN_BOARD_LIMIT = 0.10
LEGACY_MAIN_BOARD_ST_LIMIT = 0.05
GROWTH_BOARD_LIMIT = 0.20
BEIJING_BOARD_LIMIT = 0.30

# 日 K 异动着色使用的 enriched 字段，历史批量行情和盘中行情共用。
DAILY_CANDLE_EVENT_COLUMNS = (
    "raw_low", "raw_close", "limit_down_price", "signal_limit_down",
    "signal_limit_down_recovery", "signal_limit_up", "signal_broken_limit_up",
)


def daily_candle_events(frame: pl.DataFrame, quote_date: str | None = None) -> pl.Expr:
    """包在同一报价内，避免与自选的展示价或策略计算时点的信号混用。"""
    fields = []
    schema = frame.schema
    for name in DAILY_CANDLE_EVENT_COLUMNS:
        if name in schema:
            value = pl.col(name)
            if schema[name].is_float():
                value = pl.when(value.is_finite()).then(value).alias(name)
            fields.append(value)
    if not fields:
        return pl.lit(None).alias("candle_events")
    if quote_date is None:
        return pl.struct(fields).alias("candle_events")
    events = pl.struct(*fields, pl.lit(quote_date).alias("date"))
    if "date" in schema:
        # 停牌标的可能仍是前一日的报价，不能改标成整个快照的最新交易日。
        events = pl.when(pl.col("date").cast(pl.String).str.slice(0, 10) == quote_date).then(events)
    return events.alias("candle_events")


def is_risk_warning_name(name: str | None) -> bool:
    return "ST" in str(name or "").upper()


_GEM_PREFIXES = ("300", "301", "302")


def board_limit_pct(symbol: str) -> float:
    if symbol.endswith(".BJ"):
        return BEIJING_BOARD_LIMIT
    if symbol.startswith((*_GEM_PREFIXES, "688", "689")):
        return GROWTH_BOARD_LIMIT
    return MAIN_BOARD_LIMIT


def _is_gem(symbol: str) -> bool:
    return not symbol.endswith(".BJ") and symbol.startswith(_GEM_PREFIXES)


def price_limit_pct(
    symbol: str,
    trade_date: date,
    *,
    is_risk_warning: bool | None = None,
) -> float | None:
    if is_etf_symbol(symbol):
        return etf_rules().resolve(symbol, trade_date).limit_pct
    base = board_limit_pct(symbol)
    if _is_gem(symbol) and trade_date < GEM_20PCT_LIMIT_START_DATE:
        base = MAIN_BOARD_LIMIT
    if base == MAIN_BOARD_LIMIT and trade_date < MAIN_BOARD_ST_LIMIT_CHANGE_DATE:
        if is_risk_warning is None:
            return None
        if is_risk_warning:
            return LEGACY_MAIN_BOARD_ST_LIMIT
    return base


# ================================================================
# 注册制新股上市初期「无涨跌幅限制」窗口
#
# 规则 (按板块与上市日):
#   - 沪深主板: 2023-02-17 全面注册制起, 上市前 5 个交易日
#   - 创业板:   2020-08-24 注册制首批起, 上市前 5 个交易日
#   - 科创板:   2019-07-22 开板即注册制, 上市前 5 个交易日
#   - 北交所:   2021-11-15 开市即注册制, 仅上市首日 (次日起 ±30%)
# 改革前上市的老股不适用 (窗口数 0), 维持板块涨跌幅规则。
#
# 判定数据源: instruments 维表的 listing_date (instrument_sync 已落库)。
# ================================================================
MAIN_BOARD_REGISTRATION_DATE = date(2023, 2, 17)
GEM_REGISTRATION_DATE = date(2020, 8, 24)
STAR_REGISTRATION_DATE = date(2019, 7, 22)
BJ_OPENING_DATE = date(2021, 11, 15)

NO_LIMIT_WINDOW_TRADING_DAYS = 5      # 沪深主板/创业板/科创板
NO_LIMIT_WINDOW_TRADING_DAYS_BJ = 1   # 北交所仅上市首日


def no_limit_window_days(symbol: str, listing_date: date | None) -> int:
    """上市初期无涨跌幅限制的交易日窗口数; 0 = 不适用 (老股/无上市日)。"""
    if listing_date is None or is_etf_symbol(symbol):
        return 0
    if symbol.endswith(".BJ"):
        return NO_LIMIT_WINDOW_TRADING_DAYS_BJ if listing_date >= BJ_OPENING_DATE else 0
    if symbol.startswith(("300", "301", "302")):
        return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= GEM_REGISTRATION_DATE else 0
    if symbol.startswith(("688", "689")):
        return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= STAR_REGISTRATION_DATE else 0
    return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= MAIN_BOARD_REGISTRATION_DATE else 0


@lru_cache(maxsize=4096)
def _listing_sessions(listing: date, days: int) -> tuple[date, ...]:
    """上市日为首个交易日；日历未覆盖时不臆测后续交易日。"""
    from app.services.etf_calendar import HISTORICAL_CLOSURES
    from app.services.trading_day import announced_weekday_closures

    closures = HISTORICAL_CLOSURES | announced_weekday_closures()
    covered = {day.year for day in closures}
    sessions = [listing]
    day = listing
    while len(sessions) < days and day < date.max:
        day += timedelta(days=1)
        if day.year not in covered:
            break
        if day.weekday() < 5 and day not in closures:
            sessions.append(day)
    return tuple(sessions)


def no_limit_window_end(symbol: str, listing: date | None) -> date | None:
    days = no_limit_window_days(symbol, listing)
    return _listing_sessions(listing, days)[-1] if listing is not None and days else None


def parse_listing_date(value: object) -> date | None:
    """instruments 维表 listing_date 列值 → date (兼容 str / date / datetime / None)。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def is_no_limit_day(
    symbol: str,
    listing_date: date | None,
    trade_date: date,
    *,
    day_rank: int | None = None,
) -> bool:
    """trade_date 是否落在上市初期无涨跌幅窗口内 (API 层与实时路径共用)。

    day_rank 必须从上市日算起，不能把局部历史首行当作上市日。
    """
    days = no_limit_window_days(symbol, listing_date)
    if days == 0 or listing_date is None or trade_date < listing_date:
        return False
    if days == 1:
        return trade_date == listing_date
    if day_rank is not None:
        return 1 <= day_rank <= days
    return trade_date in _listing_sessions(listing_date, days)


def polars_price_limit_pct(
    symbol: pl.Expr,
    trade_date: pl.Expr,
    is_risk_warning: pl.Expr,
) -> pl.Expr:
    """Return a vectorized Polars expression for the effective daily limit."""
    is_growth = (
        symbol.str.starts_with("300")
        | symbol.str.starts_with("301")
        | symbol.str.starts_with("302")
    )
    is_star = symbol.str.starts_with("688") | symbol.str.starts_with("689")
    is_beijing = symbol.str.ends_with(".BJ")
    gem_pre_registration = (
        is_growth & ~is_beijing & (trade_date < pl.lit(GEM_20PCT_LIMIT_START_DATE))
    )
    is_non_main = (is_growth | is_star | is_beijing) & ~gem_pre_registration
    base = (
        pl.when(gem_pre_registration).then(MAIN_BOARD_LIMIT)
        .when(is_growth | is_star).then(GROWTH_BOARD_LIMIT)
        .when(is_beijing).then(BEIJING_BOARD_LIMIT)
        .otherwise(MAIN_BOARD_LIMIT)
    )
    legacy_main = ~is_non_main & (trade_date < pl.lit(MAIN_BOARD_ST_LIMIT_CHANGE_DATE))
    etf_rate = pl.lit(MAIN_BOARD_LIMIT)
    for band in etf_rules().bands:
        if band.since:
            first = symbol.replace_strict(dict(band.since), default=None, return_dtype=pl.Date)
            active = trade_date.is_between(first, band.end)
        else:
            active = symbol.is_in(sorted(band.symbols)) & trade_date.is_between(band.start, band.end)
        etf_rate = pl.when(active).then(band.value).otherwise(etf_rate)
    return (
        pl.when(symbol.str.contains(ETF_PATTERN)).then(etf_rate)
        .when(legacy_main & is_risk_warning.is_null()).then(None)
        .when(legacy_main & is_risk_warning).then(LEGACY_MAIN_BOARD_ST_LIMIT)
        .otherwise(base).cast(pl.Float64)
    )


def polars_is_risk_warning_name(name: pl.Expr) -> pl.Expr:
    """Return whether an instrument name contains the ST risk-warning marker."""
    return name.fill_null("").str.to_uppercase().str.contains("ST", literal=True)


def polars_tick_scale() -> pl.Expr:
    return pl.when(pl.col("symbol").str.contains(ETF_PATTERN)).then(1000).otherwise(100)


def polars_limit_price(
    previous: pl.Expr,
    limit_pct: pl.Expr,
    *,
    up: bool,
    scale: pl.Expr | int = 100,
    symbols: pl.Expr | None = None,
) -> pl.Expr:
    """先取整到最小报价单位，再按板块口径计算整数百分比限价。

    沪深及 ETF 使用四舍五入; 北交所按正向向零取整 (涨停向下、跌停向上),
    与交易所实际限价一致。
    """
    sign = 1 if up else -1
    numerator = ((1 + sign * limit_pct) * 100).round(0).cast(pl.Int64)
    ticks = (previous.cast(pl.Float64) * scale + 0.5).floor().cast(pl.Int64)
    bias: pl.Expr | int = 50
    if symbols is not None:
        beijing = symbols.cast(pl.String).str.ends_with(".BJ").fill_null(False)
        bias = pl.when(beijing).then(0 if up else 99).otherwise(50)
    return ((ticks * numerator + bias) // 100) / scale


def numpy_limit_pct_vectors(
    symbols: Sequence[str],
    names: Sequence[str],
) -> tuple[np.ndarray, np.ndarray]:
    """Return pre/post-change vectors once; callers select one per date."""
    current = np.fromiter(
        (board_limit_pct(str(symbol)) for symbol in symbols),
        dtype=np.float64,
        count=len(symbols),
    )
    legacy = current.copy()
    legacy[np.array([not is_etf_symbol(str(symbol)) for symbol in symbols]) & (current == MAIN_BOARD_LIMIT)] = np.nan
    return legacy, current


def numpy_gem_pre_registration_vector(
    symbols: Sequence[str],
    legacy: np.ndarray,
    names: Sequence[str],
) -> np.ndarray:
    """Limits before GEM_20PCT_LIMIT_START_DATE: ChiNext falls back to the main-board rule."""
    result = legacy.copy()
    for asset_id, symbol in enumerate(symbols):
        if _is_gem(str(symbol)):
            result[asset_id] = np.nan
    return result


def numpy_limit_pct_for_date(
    trade_date: date,
    pre_gem: np.ndarray,
    legacy: np.ndarray,
    current: np.ndarray,
) -> np.ndarray:
    """Pick the per-asset limit vector that applies on ``trade_date``."""
    if trade_date < GEM_20PCT_LIMIT_START_DATE:
        return pre_gem
    if trade_date < MAIN_BOARD_ST_LIMIT_CHANGE_DATE:
        return legacy
    return current


def numpy_price_limit_matrix(
    trading_dates: Sequence[date],
    symbols: Sequence[str],
    names: Sequence[str],
    *, is_st: np.ndarray | None = None,
) -> np.ndarray:
    """Build a float32 time-by-asset matrix only for strategies that request it."""
    result = np.empty((len(trading_dates), len(symbols)), dtype=np.float32)
    return write_numpy_price_limit_matrix(result, trading_dates, symbols, names, is_st=is_st)


def write_numpy_price_limit_matrix(
    target: np.ndarray,
    trading_dates: Sequence[date],
    symbols: Sequence[str],
    names: Sequence[str],
    *,
    valid: np.ndarray | None = None,
    is_st: np.ndarray | None = None,
) -> np.ndarray:
    """Write date-aware limits directly into an existing matrix or memmap."""
    expected_shape = (len(trading_dates), len(symbols))
    if target.shape != expected_shape:
        raise ValueError("price-limit output shape mismatch")
    if valid is not None and valid.shape != expected_shape:
        raise ValueError("price-limit validity mask shape mismatch")

    legacy, current = numpy_limit_pct_vectors(symbols, names)
    target[:] = current.astype(np.float32, copy=False)
    legacy_rows = np.fromiter(
        (value < MAIN_BOARD_ST_LIMIT_CHANGE_DATE for value in trading_dates),
        dtype=bool,
        count=len(trading_dates),
    )
    if legacy_rows.any():
        target[legacy_rows] = legacy.astype(np.float32, copy=False)
    pre_gem_rows = np.fromiter(
        (value < GEM_20PCT_LIMIT_START_DATE for value in trading_dates),
        dtype=bool,
        count=len(trading_dates),
    )
    if pre_gem_rows.any():
        pre_gem = numpy_gem_pre_registration_vector(symbols, legacy, names)
        target[pre_gem_rows] = pre_gem.astype(np.float32, copy=False)
    if is_st is not None:
        if is_st.shape != expected_shape:
            raise ValueError("ST status matrix shape mismatch")
        dependent = np.isnan(target)
        target[dependent & (is_st == 0)] = MAIN_BOARD_LIMIT
        target[dependent & (is_st == 1)] = LEGACY_MAIN_BOARD_ST_LIMIT
    for band, indices, starts in numpy_etf_bands(symbols):
        days = np.array([d.toordinal() for d in trading_dates])
        for start in np.unique(starts):
            rows = (days >= start) & (days <= band.end.toordinal())
            target[np.ix_(rows, indices[starts == start])] = band.value
    if valid is not None:
        target[~valid] = np.nan
    return target


def numpy_etf_bands(symbols: Sequence[str]):
    """预先映射资产列，避免每日循环遍历整张 ETF 名单。"""
    positions = {symbol: i for i, symbol in enumerate(symbols) if is_etf_symbol(symbol)}
    if positions:
        for band in etf_rules().bands:
            indices = [positions[s] for s in band.symbols if s in positions]
            if indices:
                starts = [band.since.get(symbols[i], band.start).toordinal() for i in indices]
                yield band, np.asarray(indices), np.asarray(starts)


def numpy_limit_price(
    previous: np.ndarray,
    limit_pct: np.ndarray,
    *,
    up: bool,
    scale: np.ndarray | None = None,
    symbols: Sequence[str] | None = None,
) -> np.ndarray:
    """NumPy counterpart of :func:`polars_limit_price`."""
    sign = 1 if up else -1
    numerator = np.rint((1.0 + sign * np.nan_to_num(limit_pct)) * 100.0).astype(np.int64)
    result = np.full(previous.shape, np.nan, dtype=np.float64)
    finite = np.isfinite(previous) & np.isfinite(limit_pct)
    units = 100.0 if scale is None else scale[finite]
    ticks = np.floor(previous[finite] * units + 0.5).astype(np.int64)
    beijing = None
    if symbols is not None:
        beijing = np.fromiter(
            (str(symbol).endswith(".BJ") for symbol in symbols),
            dtype=bool,
            count=len(symbols),
        )
        if beijing.shape != previous.shape:
            raise ValueError("北交所标的掩码形状与限价数组不一致")
    bias = np.full(finite.sum(), 50, dtype=np.int64)
    if beijing is not None:
        bias[beijing[finite]] = 0 if up else 99
    result[finite] = ((ticks * numerator[finite] + bias) // 100) / units
    return result
