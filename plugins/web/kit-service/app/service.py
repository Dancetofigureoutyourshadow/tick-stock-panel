"""Application service: panel fetch -> adapter -> cache -> KiT engine -> response."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .adapter import (
    BARS_PER_DAY,
    ENABLED_SCALES,
    SCALE_WINDOWS,
    DataError,
    anchor_bar,
    apply_qfq_factors,
    context_bars,
    daily_rows_to_frame,
    default_fetch_start,
    fingerprint,
    minute_sessions_to_frame,
    one_minute_to_frame,
    required_days,
    trim_context,
    validate_coverage,
    warmup_bars,
)
from .cache import PredictionCache, make_cache_key, make_run_id
from .calendar import TradingCalendar
from .contracts import PredictRequest
from .kit_engine import EngineUnavailable, KitEngine, PredictionBundle
from .panel_client import PanelClient, PanelError
from .settings import Settings
from .sina_client import SINA_MAX_BARS, SinaClient
from .store import ResultStore

logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")
UNIVERSE_TTL_S = 600.0
UNIVERSE_RETRY_S = 60.0


def beijing_today() -> date:
    return datetime.now(BEIJING).date()


def _match_rank(symbol: str, name: str, needle: str) -> int | None:
    """0=代码前缀, 1=symbol 包含, 2=名称包含; None=不匹配。"""
    sym = symbol.upper()
    code = sym.split(".")[0]
    if code.startswith(needle) or sym.startswith(needle):
        return 0
    if needle in sym:
        return 1
    if name and needle in name.upper():
        return 2
    return None


def _dist(values: np.ndarray, *, sign: float = 1.0) -> dict[str, float]:
    arr = np.asarray(values, dtype=np.float64) * sign
    q = np.quantile(arr, [0.05, 0.25, 0.5, 0.75, 0.95])
    return {
        "mean": float(arr.mean()),
        "q05": float(q[0]),
        "q25": float(q[1]),
        "q50": float(q[2]),
        "q75": float(q[3]),
        "q95": float(q[4]),
    }


def bundle_to_summary(bundle: PredictionBundle) -> dict[str, Any]:
    terminal = np.asarray(bundle.summary["terminal_return"]["samples"], dtype=np.float64)
    drawdown = np.asarray(bundle.summary["max_drawdown"]["samples"], dtype=np.float64)
    vol = np.asarray(bundle.summary["realized_vol"]["samples"], dtype=np.float64)

    k_rep = int(np.argsort(terminal)[len(terminal) // 2])
    close = np.asarray(bundle.ohlcv["close"], dtype=np.float64)
    qs = np.quantile(close, [0.05, 0.25, 0.5, 0.75, 0.95], axis=0)
    bands = {
        key: qs[i].tolist()
        for i, key in enumerate(("q05", "q25", "q50", "q75", "q95"))
    }
    rep = {
        "path_index": k_rep,
        "ohlcv": [
            {
                "datetime": ts,
                "open": float(bundle.ohlcv["open"][k_rep][i]),
                "high": float(bundle.ohlcv["high"][k_rep][i]),
                "low": float(bundle.ohlcv["low"][k_rep][i]),
                "close": float(bundle.ohlcv["close"][k_rep][i]),
                "volume": float(bundle.ohlcv["volume"][k_rep][i]),
            }
            for i, ts in enumerate(bundle.future_ts)
        ],
    }
    return {
        "symbol": bundle.symbol,
        "scale": bundle.scale,
        "asof_bar": bundle.anchor.strftime("%Y-%m-%dT%H:%M:%S"),
        "context_start": bundle.ctx_start.strftime("%Y-%m-%dT%H:%M:%S"),
        "context_bars": bundle.ctx_bars,
        "prev_close": bundle.prev_close,
        "n_paths": int(bundle.paths.shape[0]),
        "forward_bars": int(bundle.paths.shape[1]),
        "probability_up": float((terminal > 0).mean()),
        "terminal_return": _dist(terminal),
        "max_drawdown": _dist(drawdown, sign=-1.0),
        "realized_vol": _dist(vol),
        "representative": rep,
        "close_bands": bands,
        "context_tail": bundle.context_tail,
        "future_timestamps": bundle.future_ts,
        "latency_ms": bundle.latency_ms,
        "model": bundle.meta,
    }


class KitService:
    def __init__(
        self,
        settings: Settings,
        *,
        engine: KitEngine | None = None,
        panel: PanelClient | None = None,
        sina: SinaClient | None = None,
    ) -> None:
        self.settings = settings
        self.engine = engine or KitEngine(settings)
        self.panel = panel
        self.sina = sina
        self.store = ResultStore(settings.results_dir)
        self.store.mark_interrupted_jobs()
        self.cache = PredictionCache(self.store)
        self._panel_owned = panel is None
        self._sina_owned = sina is None
        self._calendar_cache: dict[tuple[str, str], tuple[float, TradingCalendar]] = {}
        self._calendar_lock = asyncio.Lock()
        self._universe_rows: list[dict[str, str]] | None = None
        self._universe_at = 0.0
        self._universe_lock = asyncio.Lock()
        self._load_task: asyncio.Task[None] | None = None

    # -- lifecycle --------------------------------------------------------
    async def startup(self) -> None:
        self._load_task = asyncio.create_task(self._load_model_background())

    async def _load_model_background(self) -> None:
        try:
            await asyncio.to_thread(self.engine.ensure_loaded)
        except Exception as exc:  # noqa: BLE001
            logger.error("KiT model load failed: %s", exc)

    async def close(self) -> None:
        if self._panel_owned and self.panel is not None:
            await self.panel.close()
        if self._sina_owned and self.sina is not None:
            await self.sina.close()
        self.store.close()

    def _get_panel(self) -> PanelClient:
        if self.panel is None:
            self.panel = PanelClient(
                self.settings.panel_base_url,
                self.settings.panel_token,
                timeout=self.settings.panel_timeout,
            )
        return self.panel

    def _get_sina(self) -> SinaClient:
        if self.sina is None:
            self.sina = SinaClient(timeout=self.settings.sina_timeout)
        return self.sina

    # -- public operations ------------------------------------------------
    async def search(self, q: str, *, limit: int = 20) -> list[dict[str, str]]:
        q = (q or "").strip()
        if not q:
            return []
        panel_rows = await self._get_panel().search(q, limit=limit)
        needle = q.upper()
        merged: dict[str, tuple[int, dict[str, str]]] = {}
        for row in panel_rows:
            symbol = str(row.get("symbol") or "").strip()
            if not symbol or symbol in merged:
                continue
            name = str(row.get("name") or "")
            rank = _match_rank(symbol, name, needle)
            merged[symbol] = (
                3 if rank is None else rank,
                {
                    "symbol": symbol,
                    "name": name,
                    "code": str(row.get("code") or symbol.split(".")[0]),
                    "asset_type": str(row.get("asset_type") or "stock"),
                },
            )

        for row in await self._universe():
            if row["symbol"] in merged:
                continue
            rank = _match_rank(row["symbol"], row["name"], needle)
            if rank is not None:
                merged[row["symbol"]] = (rank, dict(row))

        ordered = sorted(merged.values(), key=lambda item: (item[0], item[1]["symbol"]))
        return [row for _, row in ordered][:limit]

    async def _universe(self) -> list[dict[str, str]]:
        """面板维表只有部分交易所的股票时，用全市场快照补齐可搜索的 symbol。"""
        now = time.time()
        if self._universe_rows is not None:
            if now - self._universe_at < UNIVERSE_TTL_S:
                return self._universe_rows
        elif now - self._universe_at < UNIVERSE_RETRY_S:
            return []
        async with self._universe_lock:
            now = time.time()
            if self._universe_rows is not None and now - self._universe_at < UNIVERSE_TTL_S:
                return self._universe_rows
            if self._universe_rows is None and now - self._universe_at < UNIVERSE_RETRY_S:
                return []
            try:
                raw = await self._get_panel().market_snapshot()
            except PanelError as exc:
                logger.warning("全市场标的快照不可用，搜索仅限面板维表：%s", exc)
                self._universe_at = now
                return self._universe_rows or []
            rows: list[dict[str, str]] = []
            for item in raw:
                symbol = str(item.get("symbol") or "").strip()
                if not symbol:
                    continue
                rows.append(
                    {
                        "symbol": symbol,
                        "name": str(item.get("name") or ""),
                        "code": symbol.split(".")[0],
                        "asset_type": "stock",
                    }
                )
            self._universe_rows = rows
            self._universe_at = time.time()
            logger.info("全市场标的快照已加载：%d 只", len(rows))
            return rows

    async def _calendar(self, anchor: date, scale: str) -> TradingCalendar:
        key = (anchor.isoformat(), scale)
        async with self._calendar_lock:
            hit = self._calendar_cache.get(key)
            if hit and time.time() - hit[0] < 3600:
                return hit[1]
        lookback = 900 if scale == "1d" else 90
        forward = 60 if scale == "1d" else 10
        cal = await TradingCalendar.load(
            self._get_panel(),
            data_root=self.settings.data_root,
            around=anchor,
            lookback_days=lookback,
            forward_days=forward,
        )
        async with self._calendar_lock:
            self._calendar_cache[key] = (time.time(), cal)
        return cal

    async def _fetch_minute_frame(
        self, symbol: str, scale: str, asof: date
    ) -> tuple[pd.DataFrame, list[str]]:
        warnings: list[str] = []
        if self.settings.minute_source in ("auto", "sina"):
            try:
                raw = await self._get_sina().minute_bars(symbol, limit=SINA_MAX_BARS)
                df, norm_warnings = one_minute_to_frame(raw, scale=scale, source="新浪")
                warnings.extend(norm_warnings)
                if len(df) < SCALE_WINDOWS[scale][0]:
                    raise DataError(
                        f"1m 历史仅 {len(df)} 根，{scale} 窗口需要 "
                        f"{SCALE_WINDOWS[scale][0]} 根（约 {required_days(scale)} 个交易日）。"
                    )
                df, adjust_warnings = await self._adjust_minute(symbol, df, asof)
                warnings.extend(adjust_warnings)
                return self._finish_minute_frame(df, scale, asof, warnings)
            except (DataError, PanelError) as exc:
                if self.settings.minute_source == "sina" or scale not in ("1m", "5m"):
                    raise
                warnings.append(f"新浪分钟源不可用，回退面板：{exc}")

        payload = await self._get_panel().minute_range(symbol, days=20)
        df = minute_sessions_to_frame(payload, scale=scale)
        return self._finish_minute_frame(df, scale, asof, warnings)

    async def _adjust_minute(
        self, symbol: str, df: pd.DataFrame, asof: date
    ) -> tuple[pd.DataFrame, list[str]]:
        start = pd.to_datetime(df["datetime"]).dt.date.min().isoformat()
        try:
            rows = await self._get_panel().daily(
                symbol, start_date=start, end_date=asof.isoformat()
            )
        except PanelError as exc:
            return df, [f"复权因子不可用（{exc}），分钟 K 使用原始价格。"]
        return apply_qfq_factors(df, rows)

    def _finish_minute_frame(
        self, df: pd.DataFrame, scale: str, asof: date, warnings: list[str]
    ) -> tuple[pd.DataFrame, list[str]]:
        cutoff = datetime.combine(asof, datetime.max.time())
        df = df[df["datetime"] <= cutoff].reset_index(drop=True)
        now = datetime.now(BEIJING)
        if asof >= now.date() and now.time() < dtime(15, 5):
            before = len(df)
            df = df[df["datetime"].dt.date < now.date()].reset_index(drop=True)
            if len(df) < before:
                warnings.append("已忽略当日尚未收盘的分钟 K 线，锚点为上一交易日。")
        if df.empty:
            raise DataError(f"截至 {asof} 没有可用的 {scale} 分钟数据。")

        anchor_day = pd.Timestamp(df["datetime"].iloc[-1]).date()
        if (asof - anchor_day).days > 20:
            raise DataError(
                f"{scale} 分钟数据最新只到 {anchor_day}，与请求日期 {asof} 相距过远"
                "（该标的可能不在数据源覆盖范围）。"
            )
        return df, warnings

    async def _fetch_frame(
        self, symbol: str, scale: str, asof: date
    ) -> tuple[pd.DataFrame, list[str]]:
        warnings: list[str] = []
        client = self._get_panel()
        if scale == "1d":
            rows = await client.daily(
                symbol,
                start_date=default_fetch_start(asof, scale).isoformat(),
                end_date=asof.isoformat(),
            )
            df, dropped_live = daily_rows_to_frame(rows, asof=asof.isoformat())
            if dropped_live:
                warnings.append("已忽略当日尚未收盘的实时 K 线。")
        else:
            df, minute_warnings = await self._fetch_minute_frame(symbol, scale, asof)
            warnings.extend(minute_warnings)
        df = trim_context(df, scale)
        available_warmup = len(df) - SCALE_WINDOWS[scale][0]
        needed = warmup_bars(scale)
        if available_warmup < needed:
            warnings.append(
                f"分钟历史仅 {max(available_warmup, 0)} 根（EMA 预热建议 {needed} 根），"
                "首次预测的成交量特征可能略偏离训练口径；服务会随每日运行积累本地缓存。"
            )
        return df, warnings

    async def _maybe_writeback(self, bundle: PredictionBundle) -> str | None:
        if not self.settings.writeback:
            return None
        if bundle.scale != "1d":
            return "写回仅支持 1d 尺度，已跳过。"
        close = bundle.ohlcv["close"]
        prev = bundle.prev_close
        terminal = np.log(close[:, -1] / prev)
        row: dict[str, Any] = {"symbol": bundle.symbol}
        for h in (5, 10, 20):
            if h <= close.shape[1]:
                row[f"ret_{h}d"] = float(np.median(np.log(close[:, h - 1] / prev)))
        row["prob_up_20d"] = float((terminal > 0).mean())
        row["vol_20d"] = float(
            np.mean(bundle.summary["realized_vol"]["samples"])
        )
        row["path_count"] = int(bundle.paths.shape[0])
        try:
            await self._get_panel().ingest(
                self.settings.writeback_table,
                date=bundle.anchor.date().isoformat(),
                rows=[row],
            )
        except PanelError as exc:
            logger.warning("writeback failed: %s", exc)
            return f"写回扩展表失败：{exc}"
        return None

    async def predict(self, req: PredictRequest) -> dict[str, Any]:
        if req.scale not in ENABLED_SCALES:
            raise DataError(f"不支持的尺度: {req.scale}")
        try:
            asof = date.fromisoformat(req.asof) if req.asof else beijing_today()
        except ValueError as exc:
            raise DataError(f"asof 日期无效: {req.asof}") from exc

        n_paths = req.n_paths if "n_paths" in req.model_fields_set else self.settings.default_paths
        steps = req.steps if "steps" in req.model_fields_set else self.settings.default_steps
        seed = req.seed if "seed" in req.model_fields_set else self.settings.default_seed

        df, warnings = await self._fetch_frame(req.symbol, req.scale, asof)
        anchor = anchor_bar(context_bars(df, req.scale))
        calendar = await self._calendar(anchor.date(), req.scale)
        if calendar.days[-1] <= anchor.date():
            warnings.append(
                "交易日历只覆盖到锚点日，未来时间戳将按周末规则外推（节假日可能不准）。"
            )
        validate_coverage(df, req.scale, calendar.days)

        await asyncio.to_thread(self.engine.ensure_loaded)
        cache_key = make_cache_key(
            req.symbol,
            req.scale,
            anchor.isoformat(),
            fingerprint(df),
            self.engine.ckpt_sha,
            self.engine.stats_sha,
            str(n_paths),
            str(steps),
            str(seed),
            "v1",
        )
        run_id = make_run_id(cache_key)

        async def factory() -> dict[str, Any]:
            bundle = await asyncio.to_thread(
                self.engine.predict,
                df,
                symbol=req.symbol,
                scale=req.scale,
                trading_days=calendar.numpy_days(),
                n_paths=n_paths,
                steps=steps,
                seed=seed,
            )
            summary = bundle_to_summary(bundle)
            summary["data_fingerprint"] = fingerprint(df)
            writeback_warning = await self._maybe_writeback(bundle)
            if writeback_warning:
                summary.setdefault("warnings", []).append(writeback_warning)
            arrays = {
                "paths": bundle.paths,
                "future_ts": np.array(bundle.future_ts, dtype="datetime64[ns]"),
                "prev_close": np.array(bundle.prev_close, dtype=np.float64),
                "terminal_return": np.asarray(
                    bundle.summary["terminal_return"]["samples"], dtype=np.float64
                ),
                "max_drawdown": np.asarray(
                    bundle.summary["max_drawdown"]["samples"], dtype=np.float64
                ),
                "realized_vol": np.asarray(
                    bundle.summary["realized_vol"]["samples"], dtype=np.float64
                ),
                **{f"pred_{k}": v.astype(np.float32) for k, v in bundle.ohlcv.items()},
            }
            self.store.put(
                run_id=run_id,
                cache_key=cache_key,
                symbol=req.symbol,
                scale=req.scale,
                asof_bar=anchor.isoformat(),
                summary=summary,
                arrays=arrays,
            )
            stored = self.store.get_by_key(cache_key)
            assert stored is not None
            return stored

        result, cached = await self.cache.get_or_create(cache_key, factory)
        summary = dict(result["summary"])
        summary["id"] = result["id"]
        summary["cached"] = cached
        merged = list(dict.fromkeys([*warnings, *(summary.get("warnings") or [])]))
        summary["warnings"] = merged
        return summary

    def meta(self) -> dict[str, Any]:
        return {
            "scales": [
                {
                    "scale": scale,
                    "context_bars": SCALE_WINDOWS[scale][0],
                    "forward_bars": SCALE_WINDOWS[scale][1],
                    "bars_per_day": BARS_PER_DAY[scale],
                    "required_days": required_days(scale),
                    "enabled": scale in ENABLED_SCALES,
                }
                for scale in SCALE_WINDOWS
            ],
            "enabled_scales": list(ENABLED_SCALES),
            "model": self.engine.describe(),
            "cache": self.store.stats(),
            "panel_base_url": self.settings.panel_base_url,
            "minute_source": self.settings.minute_source,
            "writeback": {
                "enabled": self.settings.writeback,
                "table": self.settings.writeback_table,
            },
        }

    def healthz(self) -> dict[str, Any]:
        return {
            "ok": True,
            "model_loaded": self.engine.model_loaded,
            "device": self.engine.device_name,
            "load_seconds": self.engine.load_seconds,
            "last_error": self.engine.last_error,
        }


__all__ = [
    "DataError",
    "EngineUnavailable",
    "KitService",
    "PanelError",
    "PredictRequest",
]
