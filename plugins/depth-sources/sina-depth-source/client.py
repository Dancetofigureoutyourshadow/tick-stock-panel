from __future__ import annotations

import re
import threading
import time

import httpx
from app.data_providers.base import ProviderRequestError

QUOTE_URL = "https://hq.sinajs.cn/list="
_LINE = re.compile(r'hq_str_([a-z]{2}\d{6})="([^"]*)"')


class SinaDepthClient:
    def __init__(self, *, transport=None):
        self._http = httpx.Client(
            timeout=12.0,
            trust_env=False,
            transport=transport,
            headers={
                "User-Agent": "SinaDepthSource/1.0",
                "Referer": "https://finance.sina.com.cn/",
            },
        )
        self._gate = threading.Lock()
        self._next_request = 0.0

    def depth_lines(self, codes: list[str]) -> dict[str, list[str]]:
        url = QUOTE_URL + ",".join(codes)
        for attempt in range(2):
            with self._gate:
                now = time.monotonic()
                delay = max(0.0, self._next_request - now)
                self._next_request = max(now, self._next_request) + 0.2
            if delay:
                time.sleep(delay)
            try:
                response = self._http.get(url)
                if response.status_code >= 500 and attempt == 0:
                    time.sleep(0.5)
                    continue
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ProviderRequestError(
                    f"新浪五档接口返回 HTTP {exc.response.status_code}"
                ) from exc
            except httpx.TransportError as exc:
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                raise ProviderRequestError("新浪五档接口连接失败或超时") from exc
            try:
                text = response.content.decode("gbk")
            except UnicodeDecodeError as exc:
                raise ProviderRequestError("新浪五档接口响应不是有效 GBK 文本") from exc
            if "hq_str_" not in text:
                raise ProviderRequestError("新浪五档接口响应结构变化")
            rows: dict[str, list[str]] = {}
            for code, payload in _LINE.findall(text):
                if payload:
                    rows[code] = payload.split(",")
            return rows
        raise ProviderRequestError("新浪五档接口重试失败")

    def close(self) -> None:
        self._http.close()