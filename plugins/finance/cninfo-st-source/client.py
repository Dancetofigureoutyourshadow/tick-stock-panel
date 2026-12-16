"""Bounded CNInfo security-name-change client (p_stock2109); no upstream package imported.

p_stock2109 = 证券简称变更历史，返回每只股票的简称变更事件：
  SECNAME    变更后的证券简称（含 *ST / ST / SST / S*ST 等风险警示前缀）
  STARTDATE  生效日（该简称开始使用的交易日）
  DECLAREDATE 公告日（该变更对外公告的日期，缺失保留为空）
  SECCODE    6 位代码
本客户端只如实抓取带日期的历史简称事件；ST 状态由 provider 将事件记录规范化为 is_st，
主程序只消费该历史字段，不把简称快照用于历史判定。
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import time
import uuid
from datetime import date, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ENDPOINT = "https://webapi.cninfo.com.cn/api/stock/p_stock2109"
SOURCE = "cninfo:p_stock2109"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RECORDS = 10000
HISTORY_START = "1990-01-01"


class CNInfoError(RuntimeError):
    """A failed request or invalid response, distinct from valid empty data."""


class CNInfoNetworkError(CNInfoError):
    """A transient transport failure that may succeed on retry."""


class CNInfoRateLimitError(CNInfoNetworkError):
    """A throttling response or transport hang suitable for cooldown recovery."""


def beijing_today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def normalize_symbol(value: str) -> str:
    symbol = str(value).strip().upper()
    if not re.fullmatch(r"(?:6\d{5}\.SH|[03]\d{5}\.SZ|[489]\d{5}\.BJ)", symbol):
        raise CNInfoError("请使用带交易所后缀的 A 股股票代码")
    return symbol


def iso_date(value, *, optional: bool = False) -> str | None:
    if value is None or value == "":
        if optional:
            return None
        raise CNInfoError("巨潮响应缺少简称变更日期")
    if not isinstance(value, str):
        raise CNInfoError("巨潮日期字段格式错误")
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError as exc:
        raise CNInfoError("巨潮日期字段格式错误") from exc


def normalize_payload(body: bytes, symbol: str, start: str, end: str) -> list[dict]:
    """Preserve all name-change events; reject declared truncation/conflicts."""
    try:
        payload = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CNInfoError("巨潮返回内容不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise CNInfoError("巨潮响应结构错误")
    if str(payload.get("resultcode")) != "200":
        raise CNInfoError("巨潮拒绝简称变更请求，请检查供应商服务状态")
    records = payload.get("records")
    if records is None:
        records = []
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise CNInfoError("巨潮记录格式或数量超出限制")
    if payload.get("hasMore") is True or payload.get("has_more") is True:
        raise CNInfoError("巨潮响应有未返回的分页，不能确认历史完整")
    for key in ("count", "total"):
        if key in payload:
            try:
                count = int(payload[key])
            except (ValueError, TypeError) as exc:
                raise CNInfoError("巨潮记录计数格式错误") from exc
            if count != len(records):
                raise CNInfoError("巨潮记录计数与返回数量不符，不能确认历史完整")
    seen = {}
    for row in records:
        if not isinstance(row, dict) or str(row.get("SECCODE", "")).strip() != symbol[:6]:
            raise CNInfoError("巨潮返回股票代码与请求不符")
        name = str(row.get("SECNAME") or "").strip()
        if not name:
            raise CNInfoError("巨潮响应缺少证券简称")
        started = iso_date(row.get("STARTDATE"))
        announced = iso_date(row.get("DECLAREDATE"), optional=True)
        # p_stock2109's date filter is not a STARTDATE interval: an event
        # announced today can take effect later. Preserve both dates as given.
        if announced is not None and announced > end:
            raise CNInfoError("巨潮返回尚未公告的简称变更")
        event = {
            "symbol": symbol,
            "change_date": started,
            "announce_date": announced,
            "name": name,
            "source": SOURCE,
        }
        key = (symbol, started, name)
        if key in seen and seen[key] != event:
            raise CNInfoError("巨潮同一生效日存在冲突简称记录")
        seen[key] = event
    return sorted(seen.values(), key=lambda e: (e["change_date"], e["announce_date"] or ""))


def retain_history(events: list[dict], start: str = HISTORY_START) -> list[dict]:
    """Keep opening state plus later events; never fill from the future."""
    return [e for e in events if e["change_date"] >= start]


def make_enckey(timestamp: int | None = None) -> str:
    """Public CNInfo getResCode1 protocol, implemented without downloaded JS."""
    executable = shutil.which("openssl")
    if executable is None:
        raise CNInfoError("未找到系统 openssl")
    key_hex = b"1234567887654321".hex()
    try:
        completed = subprocess.run(
            [executable, "enc", "-aes-128-cbc", "-K", key_hex, "-iv", key_hex],
            input=str(int(time.time()) if timestamp is None else timestamp).encode("ascii"),
            capture_output=True, check=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CNInfoError("系统 openssl 无法生成巨潮请求校验头") from exc
    if len(completed.stdout) != 16:
        raise CNInfoError("巨潮请求校验头生成异常")
    return base64.b64encode(completed.stdout).decode("ascii")


class Client:
    """Independent bounded requests; only transient failures incur retry backoff."""

    def __init__(self, *, cache_dir: Path | None = None, opener=urlopen,
                 sleeper=time.sleep, key_factory=make_enckey,
                 timeout: float = 5, retries: int = 4):
        if not 1 <= timeout <= 30 or not 0 <= retries <= 6:
            raise ValueError("巨潮请求限制无效")
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._opener, self._sleep = opener, sleeper
        self._key_factory = key_factory
        self.timeout, self.retries = timeout, retries

    def _save_raw(self, symbol: str, body: bytes, suffix: str) -> None:
        if self.cache_dir is None:
            return
        directory = self.cache_dir / "raw" / symbol
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
        path = directory / f"{stamp}-{uuid.uuid4().hex}.{suffix}"
        with path.open("xb") as handle:
            handle.write(body[:MAX_RESPONSE_BYTES])

    def fetch_history(self, symbol: str, *, start: str = HISTORY_START, end: str | None = None) -> list[dict]:
        symbol = normalize_symbol(symbol)
        start, end = iso_date(start), iso_date(end or beijing_today())
        if start > end:
            raise CNInfoError("巨潮查询起日不得晚于止日")
        params = urlencode({"scode": symbol[:6], "sdate": start, "edate": end})
        for attempt in range(self.retries + 1):
            enckey_error = None
            try:
                enckey = self._key_factory()
            except CNInfoError as exc:
                enckey_error = exc
                enckey = ""
            request = Request(ENDPOINT + "?" + params, data=b"", method="POST", headers={
                "Accept": "application/json, */*", "Accept-Encoding": "identity",
                "Accept-Enckey": enckey,
                "Origin": "https://webapi.cninfo.com.cn", "Referer": "https://webapi.cninfo.com.cn/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/93.0.4577.63 Safari/537.36"
                ),
                "X-Requested-With": "XMLHttpRequest",
            })
            retryable, failed = False, None
            if enckey_error is not None:
                retryable, failed = True, enckey_error
            else:
                try:
                    with self._opener(request, timeout=self.timeout) as response:
                        content = response.read(MAX_RESPONSE_BYTES + 1)
                except HTTPError as exc:
                    self._save_raw(symbol, exc.read(MAX_RESPONSE_BYTES), "body")
                    exc.close()
                    retryable = exc.code == 429 or exc.code == 403 or 500 <= exc.code < 600
                    error_type = CNInfoRateLimitError if retryable else CNInfoNetworkError
                    failed = error_type(f"巨潮简称变更请求失败（HTTP {exc.code}，{symbol}，第 {attempt + 1}/{self.retries + 1} 次）")
                    failed.__cause__ = exc
                except TimeoutError as exc:
                    retryable = True
                    failed = CNInfoRateLimitError(f"巨潮简称变更响应读取超时（{symbol}，第 {attempt + 1}/{self.retries + 1} 次）")
                    failed.__cause__ = exc
                except (URLError, OSError, HTTPException) as exc:
                    retryable = True
                    failed = CNInfoNetworkError(f"巨潮简称变更网络请求失败（{symbol}，第 {attempt + 1}/{self.retries + 1} 次）")
                    failed.__cause__ = exc
            if failed is not None:
                if retryable and attempt < self.retries:
                    self._sleep(min(0.5 * 2**attempt, 4))
                    continue
                raise failed
            if len(content) > MAX_RESPONSE_BYTES:
                self._save_raw(symbol, content, "truncated")
                raise CNInfoError("巨潮单次响应超过 2 MiB 限制")
            self._save_raw(symbol, content, "json")
            return normalize_payload(content, symbol, start, end)
        raise CNInfoError("巨潮重试次数耗尽")
