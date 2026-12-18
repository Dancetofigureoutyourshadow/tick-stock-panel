"""Load-balanced 1-minute provider backed by ELTDX and Tencent."""
from __future__ import annotations

import hashlib
import importlib.util
import logging
import queue
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import datetime
from threading import BoundedSemaphore

import polars as pl
from app.data_providers.base import ProviderRequestError

from .eltdx_provider import Provider as EltdxProvider
from .tencent_provider import Provider as TencentProvider
from .eltdx_client import EltdxMinuteClient
from .tencent_client import TencentClient

logger = logging.getLogger(__name__)
SOURCE_REQUEST_CONCURRENCY = 5
SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}


def availability() -> tuple[bool, str]:
    """The Tencent leg is always available; ELTDX is an optional second leg."""
    if importlib.util.find_spec("httpx") is None:
        return False, "缺少 httpx，无法启用腾讯分钟源"
    if importlib.util.find_spec("eltdx") is None:
        return True, "已就绪；腾讯分钟源可用，ELTDX 未安装将自动只走腾讯"
    return True, "已就绪；股票和 ETF 在 ELTDX/腾讯之间分流，指数走腾讯"


class Provider:
    """Route symbols to two sources with five in-flight request slots per source."""

    name = "dual_minute"
    minute_history_days = 90

    def __init__(self, *, eltdx_client=None, tencent_client=None):
        self.config = type("Config", (), {"datasets": {"minute": {}}})()
        tencent_semaphore = BoundedSemaphore(SOURCE_REQUEST_CONCURRENCY)
        eltdx_semaphore = BoundedSemaphore(SOURCE_REQUEST_CONCURRENCY)
        if tencent_client is None:
            tencent_client = TencentClient(request_semaphore=tencent_semaphore)
        if eltdx_client is None:
            try:
                eltdx_client = EltdxMinuteClient(request_semaphore=eltdx_semaphore)
            except Exception:
                # ELTDX remains optional; Tencent can serve the full supported universe.
                eltdx_client = None
        self._tencent = TencentProvider(client=tencent_client)
        self._eltdx = None
        try:
            self._eltdx = EltdxProvider(client=eltdx_client)
        except Exception as exc:  # optional native leg; Tencent remains usable
            if eltdx_client is not None:
                raise
            logger.warning("ELTDX 分钟源不可用，将只使用腾讯分钟源: %s", exc)
        if self._eltdx is None:
            self.minute_history_days = self._tencent.minute_history_days

    @staticmethod
    def _validate(symbols, freq: str, asset_type: str, start_time, end_time):
        if freq != "1m":
            raise ProviderRequestError("双源分钟插件仅支持 1m，其他周期请使用本地聚合")
        if asset_type not in {"stock", "etf", "index"}:
            raise ProviderRequestError("双源分钟插件仅支持股票、ETF 和指数")
        targets = list(dict.fromkeys(symbols))
        for symbol in targets:
            if not isinstance(symbol, str) or len(symbol) != 9 or symbol[6] != ".":
                raise ProviderRequestError(f"分钟标的代码格式不支持: {symbol}")
            if symbol[:6].isdigit() is False or symbol[7:] not in {"SH", "SZ", "BJ"}:
                raise ProviderRequestError(f"分钟标的代码格式不支持: {symbol}")
        return targets

    def _route(self, targets: list[str], asset_type: str):
        """Return deterministic, disjoint source assignments."""
        if self._eltdx is None:
            return [], targets
        eltdx, tencent = [], []
        for symbol in targets:
            # ELTDX does not expose index minutes; Tencent has no complete BJ feed.
            if asset_type == "index":
                tencent.append(symbol)
            elif symbol.endswith(".BJ"):
                eltdx.append(symbol)
            elif int(hashlib.sha256(symbol.encode()).hexdigest()[-1], 16) % 2 == 0:
                eltdx.append(symbol)
            else:
                tencent.append(symbol)
        return eltdx, tencent

    def _source_callback(self, tag, progress, total, lock, on_chunk_done, stop):
        def callback(current, source_total):
            if stop.is_set():
                raise CancelledError()
            with lock:
                progress[tag] = min(current, source_total)
                completed = sum(progress.values())
            if on_chunk_done is not None:
                on_chunk_done(completed, total)

        return callback

    def iter_minute(
        self,
        symbols,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done=None,
    ):
        targets = self._validate(symbols, freq, asset_type, start_time, end_time)
        total = len(targets)
        if on_chunk_done is not None:
            on_chunk_done(0, total)
        if not targets:
            return
        eltdx_symbols, tencent_symbols = self._route(targets, asset_type)
        jobs = []
        if eltdx_symbols:
            jobs.append(("eltdx", self._eltdx, eltdx_symbols))
        if tencent_symbols:
            jobs.append(("tencent", self._tencent, tencent_symbols))
        progress = {tag: 0 for tag, _, _ in jobs}
        lock = threading.Lock()
        stop = threading.Event()
        messages: queue.Queue = queue.Queue()

        def run(tag, source, assigned):
            try:
                callback = self._source_callback(
                    tag, progress, total, lock, on_chunk_done, stop,
                )
                for frame in source.iter_minute(
                    assigned,
                    start_time=start_time,
                    end_time=end_time,
                    asset_type=asset_type,
                    freq=freq,
                    on_chunk_done=callback,
                ):
                    messages.put(("frame", tag, frame))
            except BaseException as exc:  # propagate source and callback failures
                messages.put(("error", tag, exc))
            finally:
                messages.put(("done", tag, None))

        executor = ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="dual-minute")
        futures = [executor.submit(run, tag, source, assigned) for tag, source, assigned in jobs]
        done_sources = 0
        first_error = None
        try:
            while done_sources < len(jobs):
                kind, tag, payload = messages.get()
                if kind == "frame":
                    yield payload
                elif kind == "error":
                    if not isinstance(payload, CancelledError) and first_error is None:
                        first_error = payload
                        stop.set()
                else:
                    done_sources += 1
            if first_error is not None:
                if isinstance(first_error, ProviderRequestError):
                    raise first_error
                raise ProviderRequestError(f"{first_error}") from first_error
        finally:
            stop.set()
            for future in futures:
                future.cancel()
            executor.shutdown(wait=True, cancel_futures=True)

    def get_minute(
        self,
        symbols,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        asset_type: str = "stock",
        on_chunk_done=None,
        freq: str = "1m",
    ) -> pl.DataFrame:
        parts = list(
            self.iter_minute(
                symbols,
                start_time=start_time,
                end_time=end_time,
                asset_type=asset_type,
                freq=freq,
                on_chunk_done=on_chunk_done,
            )
        )
        return pl.concat(parts).sort("symbol", "datetime") if parts else pl.DataFrame(schema=SCHEMA)

    def test_dataset(self, dataset: str, symbols=None) -> dict:
        result = {
            "provider": self.name,
            "dataset": dataset,
            "rows": 0,
            "columns": list(SCHEMA),
            "preview": [],
        }
        if dataset != "minute":
            return {**result, "error": "双源分钟插件仅实现 minute 能力"}
        sample = (symbols or ["000001.SZ"])[:4]
        try:
            frame = self.get_minute(sample)
        except ProviderRequestError as exc:
            return {**result, "error": str(exc)}
        if frame.is_empty():
            return {**result, "error": "请求成功但未返回分钟 K，试拉未通过"}
        preview = frame.head(5).with_columns(
            pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S")
        )
        return {
            **result,
            "rows": frame.height,
            "preview": preview.to_dicts(),
            "amount_rows": frame.height - frame["amount"].null_count(),
        }

    def close(self) -> None:
        if self._eltdx is not None:
            self._eltdx.close()
        self._tencent.close()


__all__ = ["Provider", "SCHEMA", "availability"]
