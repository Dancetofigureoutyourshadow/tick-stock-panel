"""ELTDX 1-minute K-line client wrapper.

The vendor package is imported lazily so this plugin can be imported and its
availability checked without the optional native dependency installed.
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import CancelledError

_SYMBOL_RE = re.compile(r"^(?P<code>\d{6})\.(?P<exchange>SH|SZ|BJ)$")
_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}


class _TokenBucket:
    """Shared request limiter for all ELTDX worker threads."""

    def __init__(self, rate: float = 5.0, capacity: float = 1.0) -> None:
        self._rate = rate
        self._capacity = capacity
        self._tokens = capacity
        self._updated_at = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, cancelled: threading.Event | None = None) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated_at
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                self._updated_at = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                delay = (1.0 - self._tokens) / self._rate
            if cancelled is None:
                time.sleep(delay)
            elif cancelled.wait(delay):
                raise CancelledError()


def _pause(seconds: float, cancelled: threading.Event | None = None) -> None:
    if cancelled is None:
        time.sleep(seconds)
    elif cancelled.wait(seconds):
        raise CancelledError()


def _is_rate_limit_error(exc: BaseException) -> bool:
    """Recognize vendor rate-limit errors without depending on private classes."""
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if status == 429:
        return True
    text = str(exc).lower()
    return "429" in text or "rate limit" in text or "too many request" in text


def normalize_symbol(symbol: str) -> str:
    """Convert internal ``000001.SZ`` to the vendor's ``sz000001`` form."""
    if not isinstance(symbol, str):
        raise TypeError("symbol must be a string")
    match = _SYMBOL_RE.fullmatch(symbol.strip().upper())
    if match is None:
        raise ValueError(f"unsupported symbol: {symbol!r}")
    return _PREFIX[match.group("exchange")] + match.group("code")


class EltdxMinuteClient:
    """Small adapter around eltdx.TdxClient for one-minute bars."""

    RATE_LIMIT_RETRY_DELAY = 10.0

    def __init__(
        self, *, timeout: float = 10.0, pool_size: int = 8, request_rate: float = 5.0,
        request_semaphore: threading.BoundedSemaphore | None = None,
    ) -> None:
        from eltdx import TdxClient

        self._client = TdxClient(
            timeout=timeout,
            pool_size=pool_size,
            connections_per_server=pool_size,
        )
        self._bucket = _TokenBucket(rate=request_rate, capacity=1.0)
        self._request_semaphore = request_semaphore
        self._stats_lock = threading.Lock()
        self._stats = {"requests": 0, "rate_limits": 0, "retries": 0, "failures": 0}

    def stats_snapshot(self) -> dict[str, int]:
        with self._stats_lock:
            return dict(self._stats)

    def _count(self, key: str) -> None:
        with self._stats_lock:
            self._stats[key] += 1

    def minute_page(
        self, symbol: str, *, start: int = 0, count: int = 800,
        cancelled: threading.Event | None = None,
    ):
        """Return one raw KlineSeries page (oldest-first inside the page)."""
        code = normalize_symbol(symbol)
        while True:
            self._bucket.acquire(cancelled)
            if cancelled is not None and cancelled.is_set():
                raise CancelledError()
            self._count("requests")
            try:
                if self._request_semaphore is not None:
                    self._request_semaphore.acquire()
                try:
                    return self._client.bars.get(
                        code,
                        period="1m",
                        start=start,
                        count=count,
                    )
                finally:
                    if self._request_semaphore is not None:
                        self._request_semaphore.release()
            except Exception as exc:  # vendor exception types vary by release
                if not _is_rate_limit_error(exc):
                    self._count("failures")
                    raise
                self._count("rate_limits")
                self._count("retries")
                _pause(self.RATE_LIMIT_RETRY_DELAY, cancelled)

    def close(self) -> None:
        client, self._client = getattr(self, "_client", None), None
        if client is not None:
            client.close()


__all__ = ["EltdxMinuteClient", "normalize_symbol"]
