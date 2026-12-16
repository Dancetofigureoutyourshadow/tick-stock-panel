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


def _pause(seconds: float, cancelled: threading.Event | None) -> None:
    if cancelled is None:
        time.sleep(seconds)
    elif cancelled.wait(seconds):
        raise CancelledError()


class TencentClient:
    def __init__(self, *, transport=None):
        self._http = httpx.Client(
            timeout=12.0,
            trust_env=False,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "TencentMinuteSource/1.0"},
        )
        self._gate = threading.Lock()
        self._next_request = 0.0

    def _get(
        self, url: str, params: dict, cancelled: threading.Event | None = None,
    ) -> dict:
        for attempt in range(2):
            with self._gate:
                if cancelled is not None and cancelled.is_set():
                    raise CancelledError()
                delay = max(0.0, self._next_request - time.monotonic())
                _pause(delay, cancelled)
                self._next_request = time.monotonic() + 0.2
            try:
                response = self._http.get(url, params=params)
                if response.status_code == 429:
                    if cancelled is not None:
                        cancelled.set()
                    raise TencentRateLimitError("腾讯分钟接口返回 HTTP 429")
                if response.status_code >= 500 and attempt == 0:
                    _pause(0.5, cancelled)
                    continue
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ProviderRequestError(
                    f"腾讯分钟接口返回 HTTP {exc.response.status_code}"
                ) from exc
            except httpx.TransportError as exc:
                if attempt == 0:
                    _pause(0.5, cancelled)
                    continue
                raise ProviderRequestError("腾讯分钟接口连接失败或超时") from exc
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderRequestError("腾讯分钟接口未返回有效 JSON") from exc
            if not isinstance(payload, dict) or payload.get("code") != 0:
                raise ProviderRequestError("腾讯分钟接口拒绝请求或返回异常状态")
            if not isinstance(payload.get("data"), dict):
                raise ProviderRequestError("腾讯分钟接口响应结构变化")
            return payload["data"]
        raise ProviderRequestError("腾讯分钟接口重试失败")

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
