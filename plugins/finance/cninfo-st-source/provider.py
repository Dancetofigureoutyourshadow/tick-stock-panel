"""Native ST-event provider with adaptive throttling recovery."""
from __future__ import annotations

import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from types import SimpleNamespace

import polars as pl
from tivelo_market_cn.legacy.price_limits import is_risk_warning_name

from .client import Client, CNInfoRateLimitError, beijing_today, iso_date, normalize_symbol

SCHEMA = {"symbol": pl.String, "change_date": pl.String, "announce_date": pl.String,
          "name": pl.String, "is_st": pl.Boolean, "source": pl.String}
MAX_WORKERS = 5
COOLDOWN_SECONDS = 30
MAX_COOLDOWN_SECONDS = 300
HEARTBEAT_SECONDS = 0.5


class RateLimitGuard:
    """Pause the fan-out after throttling, then validate with one security."""

    def __init__(self, *, workers: int = MAX_WORKERS, cooldown: float = COOLDOWN_SECONDS,
                 max_cooldown: float = MAX_COOLDOWN_SECONDS,
                 monotonic=time.monotonic, sleeper=time.sleep):
        self.workers = workers
        self._cooldown = cooldown
        self._max_cooldown = max_cooldown
        self._delay = 0.0
        self._monotonic = monotonic
        self._sleeper = sleeper

    def throttle(self) -> float:
        self.workers = 1
        self._delay = self._cooldown if self._delay < self._cooldown else min(
            self._delay * 2, self._max_cooldown,
        )
        return self._delay

    def wait(self, heartbeat) -> None:
        deadline = self._monotonic() + self._delay
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            heartbeat()
            self._sleeper(min(HEARTBEAT_SECONDS, remaining))

    def recover(self) -> None:
        self._delay = 0.0
        self.workers = MAX_WORKERS


def availability() -> tuple[bool, str]:
    return (True, "巨潮 ST 历史接口已就绪") if shutil.which("openssl") else (False, "未找到系统 openssl")


class Provider:
    name = "cninfo_st"
    st_exchanges = ("SH", "SZ")

    def __init__(self, *, guard: RateLimitGuard | None = None):
        self.config = SimpleNamespace(datasets={"st_history": {}})
        self.client = Client()
        self.guard = guard or RateLimitGuard()

    def close(self) -> None:
        pass

    def get_st_history(self, symbols, start, end, *, on_chunk_done=None) -> pl.DataFrame:
        """Return opening histories through end, including future effective dates.

        Full per-security history deliberately includes earlier announcements:
        querying only today's effective-date interval omits yesterday's notice.
        Network throttling pauses the fan-out and recovers via a single probe.
        """
        return self._get_history(symbols, start, end, incremental=False, on_chunk_done=on_chunk_done)

    def get_st_history_incremental(self, symbols, start, end, *, on_chunk_done=None) -> pl.DataFrame:
        """Poll the source date window, preserving announcements and effective dates."""
        return self._get_history(symbols, start, end, incremental=True, on_chunk_done=on_chunk_done)

    def _get_history(self, symbols, start, end, *, incremental, on_chunk_done):
        start, end = iso_date(start), iso_date(end)
        if start > end:
            raise ValueError("ST 查询起日不得晚于止日")
        normalized = sorted({normalize_symbol(s) for s in symbols})
        if any(s.rsplit(".", 1)[1] not in self.st_exchanges for s in normalized):
            raise ValueError("巨潮 ST 插件当前仅认证沪深覆盖，北交所不作完整性承诺")
        if not normalized:
            return pl.DataFrame(schema=SCHEMA)
        # Historical edate can omit already-announced changes. Fetch through
        # today and filter announcement dates; keep the incremental sdate.
        window = {"end": beijing_today()}
        if incremental:
            window["start"] = start
        stopped = threading.Event()
        queue = list(normalized)
        pending: dict = {}
        rows, completed = [], 0
        total = len(normalized)

        def fetch(symbol):
            if stopped.is_set():
                return []
            try:
                return self.client.fetch_history(symbol, **window)
            except BaseException:
                raise

        def heartbeat():
            if on_chunk_done:
                on_chunk_done(completed, total)

        def submit_until(limit: int) -> None:
            while not stopped.is_set() and queue and len(pending) < limit:
                symbol = queue.pop(0)
                pending[pool.submit(fetch, symbol)] = symbol

        def consume(future) -> bool:
            nonlocal completed
            symbol = pending.pop(future)
            try:
                events = future.result()
            except CNInfoRateLimitError:
                queue.insert(0, symbol)
                return False
            rows.extend({**event, "is_st": is_risk_warning_name(event["name"])} for event in events
                        if event["announce_date"] is None or event["announce_date"] <= end)
            completed += 1
            heartbeat()
            return True

        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="cninfo-st")
        cooling_down, probing = False, False
        try:
            submit_until(self.guard.workers)
            while pending or queue:
                if not cooling_down and not probing:
                    submit_until(self.guard.workers)
                elif cooling_down and not pending:
                    self.guard.wait(heartbeat)
                    cooling_down = False
                    probing = True
                    submit_until(1)
                if not pending:
                    if probing:
                        self.guard.recover()
                        probing = False
                    continue
                done, _ = wait(pending, timeout=HEARTBEAT_SECONDS, return_when=FIRST_COMPLETED)
                if not done:
                    heartbeat()
                throttled = False
                for future in done:
                    if not consume(future):
                        throttled = True
                if throttled:
                    if not cooling_down:
                        self.guard.throttle()
                    cooling_down = True
                    probing = False
                elif probing and not pending:
                    self.guard.recover()
                    probing = False
        finally:
            stopped.set()
            pool.shutdown(wait=True, cancel_futures=True)
        return pl.DataFrame(rows, schema=SCHEMA).sort("symbol", "change_date", "announce_date")
