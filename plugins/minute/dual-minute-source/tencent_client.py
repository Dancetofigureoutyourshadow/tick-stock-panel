from __future__ import annotations

import threading
import time
from concurrent.futures import CancelledError
from datetime import date

import httpx

from app.data_providers.base import ProviderRequestError

KLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
TIMELINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"


class TencentRateLimitError(ProviderRequestError):
    pass


class _TokenBucket:
    def __init__(self, rate: float = 5.0, capacity: float = 1.0):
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


def _pause(seconds: float, cancelled: threading.Event | None) -> None:
    if cancelled is None:
        time.sleep(seconds)
    elif cancelled.wait(seconds):
        raise CancelledError()


class TencentClient:
    RATE_LIMIT_RETRY_DELAY = 10.0

    def __init__(
        self, *, transport=None, request_rate: float = 5.0,
        request_semaphore: threading.BoundedSemaphore | None = None,
    ):
        self._http = httpx.Client(
            timeout=12.0,
            trust_env=False,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "TencentMinuteSource/1.0"},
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

    def _get(
        self, url: str, params: dict, cancelled: threading.Event | None = None,
    ) -> dict:
        transient_retry_used = False
        while True:
            self._bucket.acquire(cancelled)
            if cancelled is not None and cancelled.is_set():
                raise CancelledError()
            self._count("requests")
            try:
                if self._request_semaphore is not None:
                    self._request_semaphore.acquire()
                try:
                    response = self._http.get(url, params=params)
                finally:
                    if self._request_semaphore is not None:
                        self._request_semaphore.release()
                if response.status_code == 429:
                    raise TencentRateLimitError("腾讯分钟接口返回 HTTP 429")
                if response.status_code >= 500 and not transient_retry_used:
                    transient_retry_used = True
                    self._count("retries")
                    _pause(0.5, cancelled)
                    continue
                response.raise_for_status()
            except TencentRateLimitError:
                self._count("rate_limits")
                self._count("retries")
                _pause(self.RATE_LIMIT_RETRY_DELAY, cancelled)
                continue
            except httpx.HTTPStatusError as exc:
                self._count("failures")
                raise ProviderRequestError(
                    f"腾讯分钟接口返回 HTTP {exc.response.status_code}"
                ) from exc
            except httpx.TransportError as exc:
                if not transient_retry_used:
                    transient_retry_used = True
                    self._count("retries")
                    _pause(0.5, cancelled)
                    continue
                self._count("failures")
                raise ProviderRequestError("腾讯分钟接口连接失败或超时") from exc
            try:
                payload = response.json()
            except ValueError as exc:
                self._count("failures")
                raise ProviderRequestError("腾讯分钟接口未返回有效 JSON") from exc
            if not isinstance(payload, dict) or payload.get("code") != 0:
                self._count("failures")
                raise ProviderRequestError("腾讯分钟接口拒绝请求或返回异常状态")
            if not isinstance(payload.get("data"), dict):
                self._count("failures")
                raise ProviderRequestError("腾讯分钟接口响应结构变化")
            return payload["data"]

    def minute_page(
        self, code: str, end_day: date, *, cancelled: threading.Event | None = None,
    ) -> list:
        data = self._get(
            KLINE_URL, {"param": f"{code},m1,{end_day:%Y%m%d}2359,300"}, cancelled,
        )
        if not data:
            return []
        block = data.get(code)
        if not isinstance(block, dict) or not isinstance(block.get("m1"), list):
            raise ProviderRequestError("腾讯分钟 K 响应缺少 m1 数据列表")
        return block["m1"]

    def timeline(
        self, code: str, *, cancelled: threading.Event | None = None,
    ) -> dict[str, list[str]]:
        data = self._get(TIMELINE_URL, {"code": code}, cancelled)
        if not data:
            return {}
        block = data.get(code)
        if not isinstance(block, dict) or not isinstance(block.get("data"), list):
            raise ProviderRequestError("腾讯分时成交额响应结构变化")
        days = {}
        for day in block["data"]:
            if (
                not isinstance(day, dict)
                or not isinstance(day.get("date"), str)
                or not isinstance(day.get("data"), list)
            ):
                raise ProviderRequestError("腾讯分时成交额缺少日期或数据列表")
            if day["date"] in days:
                raise ProviderRequestError("腾讯分时成交额包含重复交易日")
            days[day["date"]] = day["data"]
        return days

    def close(self) -> None:
        self._http.close()
