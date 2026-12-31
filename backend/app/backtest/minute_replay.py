"""分钟策略回测回放器 — 逐交易日回放 filter_minute_history 产生入场信号。

与实盘策略 (ScreenerService 1m context) 走同一条 StrategyEngine.run 执行路径,
消除回测/实盘偏差。语义铁律:

- 分钟侧: 传入当日全量分钟分区, 策略函数自身因果 (第 m 根只用 <=m 的K线);
- 日线侧: T 日的日线条件窗口只含 T-1 及更早的完成态日K — 与实盘盘中行为一致
  (当日成形K不进窗口), 杜绝未来函数;
- 按交易日精确对日: 缺分钟分区的日子显式跳过, 不做"回退最近分区" (那是实盘语义)。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isfinite

import numpy as np
import polars as pl
from tivelo_contracts.errors import ErrorCode, TiveloError
from tivelo_backtest.legacy import minute_strategy as tivelo_minute_strategy
from tivelo_backtest.legacy.minute_replay import (
    CN_TIMEZONE,
    MinuteReplayResult,
    replay_minute_signals,
)
from tivelo_backtest.legacy.minute_strategy import (
    LegacyMinuteResult,
)
from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

from app.backtest.dynamic_daily import current_replay
from app.backtest.minute_limit import next_minute_limit
from app.backtest.price_basis import BacktestPriceBasis
from app.price_limits import price_limit_pct
from app.risk_warning import repo_st_history, st_status_lookup
from app.services.minute_adjust import ADJUSTED_COLS
from app.strategy.engine import StrategyDataContext, StrategyDef, StrategyEngine

# 日线面板列: 基础行情 + 涨停/炸板信号 (策略日线窗口契约) + 基础过滤/展示列。
# raw_close 用于涨停价计算 (分钟价是未复权真实价, 涨停规则定义在原始价上)。
MINUTE_DAILY_PANEL_COLUMNS = frozenset({
    "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low",
    "turnover_rate",
    "signal_limit_up", "signal_limit_down", "signal_broken_limit_up",
})
MINUTE_INSTRUMENT_COLUMNS = frozenset({"name", "total_shares", "float_shares"})


def minute_replay_feature_plan(daily_bars: int, asset_type: str = "stock"):
    """分钟回测的日线面板加载计划。

    execution_backend 用 polars_expr 走"按需计算信号"路径: enriched 分区只落
    基础列, 涨停/炸板信号由 load_panel_for_backtest 的 compute_limit_signals
    按 signal_columns 需求现算 (matrix_native 路径会跳过通用信号计算)。
    """
    # 函数级导入规避与 strategy.py 的循环依赖 (strategy 顶层导入本模块)。
    from app.backtest.strategy import ResolvedFeaturePlan

    etf = asset_type == "etf"
    stock_signals = frozenset({"signal_limit_up", "signal_limit_down", "signal_broken_limit_up"})
    return ResolvedFeaturePlan(
        base_columns=(MINUTE_DAILY_PANEL_COLUMNS - stock_signals - {"turnover_rate"}
                      if etf else MINUTE_DAILY_PANEL_COLUMNS),
        intermediate_columns=frozenset(),
        indicator_columns=frozenset(),
        signal_columns=frozenset() if etf else stock_signals,
        matrix_columns=frozenset(),
        instrument_columns=frozenset({"name"}) if etf else MINUTE_INSTRUMENT_COLUMNS,
        warmup_bars=max(daily_bars, 1),
        full_feature_fallback=False,
        execution_backend="polars_expr",
    )


def minute_panel_start(start: date, daily_bars: int) -> date:
    """日线面板加载起点: 覆盖首个回测日的 daily_bars 交易日窗口。

    N 个交易日约需 N*2 自然日 (周末/节假日), 再留 warmup 余量。
    """
    calendar_days = max(daily_bars, 1) * 2 + 30
    return start - timedelta(days=calendar_days)


def _trigger_hhmm(value) -> str:
    """从 last_datetime 提取北京时间 "HH:MM" 触发分钟。

    按 CONTRIBUTING §3.3 契约, 分钟分区 datetime 为北京墙钟 naive (09:15–15:05);
    tz-aware 按北京时区折算; 若遇到旧版 naive-UTC (00:00–07:59, A 股北京交易时段
    不可能出现的窗口) 则兼容折算 +8h, 避免把正常北京墙钟误加 8 小时。
    """
    from app.market_time import CN_TZ

    if hasattr(value, "astimezone"):
        if value.tzinfo is not None:
            return value.astimezone(CN_TZ).strftime("%H:%M")
        if 0 <= value.hour <= 7:
            from datetime import UTC

            return value.replace(tzinfo=UTC).astimezone(CN_TZ).strftime("%H:%M")
        return value.strftime("%H:%M")
    text = str(value or "")
    if len(text) >= 16 and text[13] == ":":
        return text[11:16]
    return text[-5:] if text else ""


@dataclass(frozen=True)
class MinuteExitHit:
    trade_date: date
    symbol: str


def _signal_minute_close(row: dict, history: pl.DataFrame) -> tuple[datetime, float] | None:
    """核实信号分钟确有成交。引擎按该时点查涨停，避免用日终封板反推早盘不可买。"""
    trigger = row.get("last_datetime")
    if not isinstance(trigger, datetime) or not {"symbol", "datetime", "close", "volume"} <= set(history.columns):
        return None
    bar = history.filter(pl.col("symbol") == row["symbol"], pl.col("datetime") == trigger)
    if bar.height != 1:
        return None
    price, volume = bar["close"].item(), bar["volume"].item()
    if not all(x is not None and isfinite(x) and x > 0 for x in (price, volume)):
        return None
    # 使用行情原列，避免把策略输出的展示价或另一种复权口径带进撮合。
    return trigger, price


def replay_etf_signals(panel, *, evaluate_day, format_time, on_signal=None, **kwargs):
    """旧引擎仅支持按代码取分。ETF 回放按触发分钟恢复每行评分和委托参数。"""
    scores = {}

    def evaluate(day, *frames):
        result = evaluate_day(day, *frames)
        if result is None:
            return None
        rows, _ = result
        for row in rows:
            key = day, str(row["symbol"]), format_time(row["last_datetime"])
            if key in scores:
                raise ValueError(f"{key} 同一分钟存在重复的 ETF 信号")
            scores[key] = float(row.get("score") or 0)
            if on_signal is not None:
                on_signal(key, row)
        return rows, {}

    result = replay_minute_signals(panel, evaluate_day=evaluate, format_time=format_time, **kwargs)
    for hit in result.hits:
        hit.score = scores[hit.trade_date, hit.symbol, hit.trigger_time]
    return result


class MinuteSignalReplayer:
    """逐交易日回放分钟策略, 产出与实盘策略同源的入场命中。"""

    def __init__(self, engine, strategy_engine: StrategyEngine) -> None:
        # engine: BacktestEngine — 只用其 repo (分钟分区读取)。
        self.engine = engine
        self.strategy_engine = strategy_engine

    def inputs(
        self,
        strategy: StrategyDef,
        *,
        panel: pl.DataFrame,
        minute_days: list[date],
        params: dict,
        overrides: dict,
        pool: list[str] | None = None,
        symbols: list[str] | None = None,
        evidence=None,
        price_basis: BacktestPriceBasis = "qfq",
        exit_hits: list[MinuteExitHit] | None = None,
        asset_type: str = "stock",
    ) -> dict:
        """注入本机数据、策略和交易规则。回放顺序、价格换算和撮合由引擎统一处理。"""
        repo = self.engine.repo
        universe = symbols or panel.get_column("symbol").unique().to_list()
        audit_days = evidence.minute_sample_days(minute_days) if evidence is not None else set()
        dynamic = price_basis == "dynamic"
        next_limit = asset_type == "stock" and strategy.meta.get("minute_entry") == "next_minute_limit"
        scanner = None
        resolver = _signal_minute_close if asset_type == "stock" else None
        active = None
        if next_limit:
            from app.strategy_library import adapter

            resolver = next_minute_limit
            api = adapter(strategy)
            bindings = api.minute_inputs(strategy.meta, repo.store.data_dir, params) if api else None
            if bindings is not None:
                scanner, active, resolver = bindings
        sampled_signal = False
        raw_amount = asset_type == "etf" and strategy.meta.get("minute_raw_amount") is True
        reader = (
            repo.get_minute_for_backtest if dynamic or price_basis == "hfq"
            else getattr(repo, "get_persisted_minute_by_dates", None) or repo.get_minute_by_dates
        )
        status = st_status_lookup(repo_st_history(repo)) if asset_type == "stock" else None

        def limit_for(symbol, day, name):
            pct = price_limit_pct(symbol, day, is_risk_warning=status(symbol, day) if status else False)
            if pct is None and asset_type == "stock":
                raise ValueError(f"{symbol} {day} 缺少已公告的 ST 历史状态，无法核验涨跌停价")
            return pct

        def load_day(day):
            if scanner is not None:
                history = scanner.read(repo, universe, day)
                if evidence is not None and not history.is_empty():
                    evidence.record_frame(f"minute_replay/{day}", history)
                return history
            if raw_amount and price_basis == "qfq":
                history = repo.get_persisted_minute_by_dates(
                    universe, [day], asset_type, include_raw_amount=True,
                )
            else:
                history = reader(universe, [day], asset_type)
                if raw_amount and not history.is_empty():
                    history = history.with_columns(pl.col("amount").alias("raw_amount"))
            if history.is_empty():
                return history
            if price_basis == "hfq" and LEGACY_PRICE_SCALE in panel.columns:
                day_rows = panel.filter(pl.col("date") == day)
                history = (
                    history.join(
                        day_rows.select("symbol", LEGACY_PRICE_SCALE),
                        on="symbol", how="left", maintain_order="left",
                    )
                    .with_columns(
                        (pl.col(column) * pl.col(LEGACY_PRICE_SCALE).fill_null(1.0)).alias(column)
                        for column in ADJUSTED_COLS if column in history.columns
                    )
                    .drop(LEGACY_PRICE_SCALE)
                )
            if evidence is not None:
                evidence.record_frame(f"minute_replay/{day}", history)
            return history

        def evaluate_day(day, history, current, daily_history):
            nonlocal sampled_signal
            context = StrategyDataContext(
                asset_type=asset_type, timeframe="1m", as_of=day,
                current=current, history=history, daily_history=daily_history,
            )

            def evaluate(inputs):
                token = active.set(scanner) if active is not None else None
                try:
                    return self.strategy_engine.run(strategy.meta["id"], inputs, pool, params, overrides)
                finally:
                    if token is not None:
                        active.reset(token)

            try:
                result = evaluate(context)
            except ValueError:
                if dynamic or next_limit or asset_type == "etf":
                    raise
                return None
            # 额外检查动态回测的首个信号日，保留原有日历抽样。
            first_signal = (dynamic or asset_type == "etf" or scanner is not None) and not sampled_signal and bool(result.rows)
            if evidence is not None and (day in audit_days or first_signal):
                evidence.check_minute(
                    history, result, lambda variant: evaluate(replace(context, history=variant)),
                )
                sampled_signal |= first_signal
            if exit_hits is not None:
                for hit in result.exit_signal_hits:
                    if "signal_minute_exit" in hit.get("signals", ()):
                        exit_hits.append(MinuteExitHit(day, str(hit["symbol"])))
            return result.rows, result.scores

        return {
            "daily_bars": int(strategy.minute_daily_bars or 0),
            "minute_days": minute_days,
            "load_day": load_day,
            "evaluate_day": evaluate_day,
            "limit_for": limit_for,
            "minute_prices_are_raw": dynamic or scanner is not None,
            "price_view": current_replay() if dynamic else None,
            "resolve_entry": resolver,
            "format_time": _trigger_hhmm,
        }

    def replay(
        self, strategy: StrategyDef, *, panel: pl.DataFrame, start: date, end: date,
        progress_cb: Callable[[dict], None] | None = None, cancel_event=None, **kwargs,
    ) -> MinuteReplayResult:
        """只检查分钟命中的调用方也沿用同一个引擎入口。"""
        if panel.is_empty():
            return MinuteReplayResult()
        inputs = self.inputs(
            strategy, panel=panel,
            minute_days=self.engine.repo.list_minute_dates(start, end, kwargs.get("asset_type", "stock")), **kwargs,
        )
        if inputs["price_view"] is not None:
            from tivelo_backtest.legacy.minute_prices import prepare_minute_panel

            panel = prepare_minute_panel(panel, inputs["price_view"])
        replay = replay_etf_signals if kwargs.get("asset_type") == "etf" else replay_minute_signals
        return replay(
            panel, start=start, end=end, progress_cb=progress_cb, cancel_event=cancel_event, **inputs,
        )


def run_minute_backtest(
    panel: pl.DataFrame,
    matcher,
    *,
    start: date,
    end: date,
    exit_hits: list[MinuteExitHit] | None = None,
    **kwargs,
) -> LegacyMinuteResult:
    if exit_hits is None:
        return tivelo_minute_strategy.run_minute_backtest(
            panel, matcher, start=start, end=end, **kwargs,
        )
    baseline = tivelo_minute_strategy.run_minute_backtest(
        panel, matcher, start=start, end=end, **kwargs,
    )
    if not exit_hits:
        return baseline
    exit_hits.clear()

    from tivelo_backtest.legacy.minute_replay import prepare_minute_match
    from tivelo_backtest.legacy.minute_prices import prepare_minute_panel
    from tivelo_backtest.legacy.simulator import LegacySimulator

    price_view = kwargs.get("price_view")
    if price_view is not None:
        panel = prepare_minute_panel(panel, price_view)
    observe_panel = kwargs.get("observe_panel")
    if observe_panel is not None:
        observe_panel(panel)
    minute_days = sorted({
        day for day in kwargs["minute_days"] if start <= day <= end
    })
    replay = replay_minute_signals(
        panel,
        start=start,
        end=end,
        daily_bars=kwargs["daily_bars"],
        minute_days=minute_days,
        load_day=kwargs["load_day"],
        evaluate_day=kwargs["evaluate_day"],
        limit_for=kwargs["limit_for"],
        market_timezone=kwargs.get("market_timezone") or CN_TIMEZONE,
        progress_cb=kwargs.get("progress_cb"),
        cancel_event=kwargs.get("cancel_event"),
        price_view=price_view,
        minute_prices_are_raw=kwargs.get("minute_prices_are_raw", True),
        resolve_entry=kwargs.get("resolve_entry"),
        format_time=kwargs.get("format_time"),
    )
    unique_exits = tuple(dict.fromkeys(exit_hits))
    replay.exit_hits = unique_exits
    if price_view is not None:
        price_view.check()
    cancel_event = kwargs.get("cancel_event")
    if cancel_event is not None and cancel_event.is_set():
        raise TiveloError(ErrorCode.CANCELLED, "Minute replay was cancelled")

    simulation_end = kwargs.get("simulation_end") or end
    mode = kwargs.get("mode") or "position"
    sim_panel = panel.filter(pl.col("date").is_between(start, simulation_end))
    if sim_panel.is_empty():
        raise TiveloError(
            ErrorCode.DATA_COVERAGE_INSUFFICIENT,
            "No daily bars in the minute simulation range",
        )
    exit_delay = int(matcher.exit_fill == "open_t+1")
    matched = prepare_minute_match(
        sim_panel,
        replay.hits,
        next_open_exit=bool(exit_delay),
        raw_fills=price_view is not None,
        checked_intraday=kwargs.get("resolve_entry") is not None,
        exit_on_entry_seal=bool(kwargs.get("exit_on_entry_seal")),
        limit_for=kwargs.get("limit_for"),
    )
    matched = _add_minute_exit_signals(matched, unique_exits, exit_delay)
    del sim_panel

    simulate_options = {
        "progress_cb": kwargs.get("progress_cb"),
        "cancel_event": cancel_event,
        "options": kwargs.get("options"),
    }
    matcher = replace(matcher, entry_fill="close_t", minute_fill=False)
    simulator = LegacySimulator()
    if mode == "full":
        simulation = simulator.simulate_independent_market_matrix(
            matched.market, matched.candidate_count, matcher, **simulate_options,
        )
    else:
        simulation = simulator.simulate_market_matrix(
            matched.market, matcher, **simulate_options,
        )
    if cancel_event is not None and cancel_event.is_set():
        raise TiveloError(ErrorCode.CANCELLED, "Minute replay was cancelled")
    if price_view is not None:
        price_view.check()
        simulation.stats["execution_price_basis"] = "raw_minute_entry_daily_exit"
        simulation.stats["signal_price_basis"] = "effective_date_reconstruction"
    execution = simulation.stats.get("execution") or {}
    execution["buy_limit_up"] = int(execution.get("buy_limit_up", 0)) + replay.buy_limit_up
    simulation.stats["execution"] = execution
    return LegacyMinuteResult(
        simulation,
        replay,
        matched.trigger_times,
        matched.dropped_axis_hits,
        matched.candidate_count,
        int(matched.market.entry.size),
        0.0,
        0.0,
    )


def _add_minute_exit_signals(matched, exit_hits: tuple[MinuteExitHit, ...], delay: int):
    market = matched.market
    present = (
        np.isfinite(market.open)
        | np.isfinite(market.high)
        | np.isfinite(market.low)
        | np.isfinite(market.close)
    )
    time_index = {
        date.fromisoformat(label[:10]): index
        for index, label in enumerate(market.timestamp_labels)
    }
    asset_index = {symbol: index for index, symbol in enumerate(market.symbols)}
    exits = market.exit.copy()
    codes = market.exit_signal_code.copy()
    times = market.exit_signal_time.copy()
    signal_ids = list(market.exit_signal_ids)
    if signal_ids:
        exit_code = len(signal_ids)
    else:
        codes[exits != 0] = -1
        exit_code = 0
    signal_ids.append("signal_minute_exit")

    for hit in exit_hits:
        source = time_index.get(hit.trade_date)
        column = asset_index.get(hit.symbol)
        if source is None or column is None:
            continue
        target = source
        if delay:
            later = np.flatnonzero(present[source + 1:, column])
            if later.size == 0:
                continue
            target = source + 1 + int(later[0])
        exits[target, column] = 1
        codes[target, column] = exit_code
        times[target, column] = target

    for array in (exits, codes, times):
        array.setflags(write=False)
    market = replace(
        market,
        exit=exits,
        exit_signal_code=codes,
        exit_signal_time=times,
        exit_signal_ids=tuple(signal_ids),
    )
    return replace(matched, market=market)
