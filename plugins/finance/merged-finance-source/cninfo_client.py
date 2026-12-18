"""Bundled bounded CNInfo share-change client; no upstream package is imported."""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ENDPOINT = "https://webapi.cninfo.com.cn/api/stock/p_stock2215"
SOURCE = "cninfo:p_stock2215"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RECORDS = 10000
HISTORY_START = "1990-01-01"
# 保留全历史股本事件：回测需要 2005 起的 PIT 股本（公告日前有效），
# 旧版 RETAIN_START=2020-01-01 会把 1990-2019 的事件截断，导致历史股本
# 只能用当前快照回填，形成市值前视。上游本就返回 HISTORY_START 起的全量事件，
# 这里不再人为丢弃。
RETAIN_START = HISTORY_START


class CNInfoError(RuntimeError):
    """A failed request or invalid response, distinct from valid empty data."""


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
        raise CNInfoError("巨潮响应缺少股本变动日期")
    if not isinstance(value, str):
        raise CNInfoError("巨潮日期字段格式错误")
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError as exc:
        raise CNInfoError("巨潮日期字段格式错误") from exc


def shares_from_wan(value, *, optional: bool = False) -> int | None:
    if value is None or value == "":
        if optional:
            return None
        raise CNInfoError("巨潮响应缺少总股本")
    if isinstance(value, bool):
        raise CNInfoError("巨潮股本字段不是数值")
    try:
        count = Decimal(str(value).replace(",", "")) * 10000
    except InvalidOperation as exc:
        raise CNInfoError("巨潮股本字段不是数值") from exc
    if (
        not count.is_finite()
        or count < 0
        or count != count.to_integral_value()
        or count > 2**63 - 1
        or (not optional and count == 0)
    ):
        raise CNInfoError("巨潮股本不是有效的整数股数")
    return int(count)


def normalize_payload(body: bytes, symbol: str, start: str, end: str) -> list[dict]:
    """Preserve announcement versions and reject declared truncation/conflicts."""
    try:
        payload = json.loads(body.decode("utf-8-sig"), parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CNInfoError("巨潮返回内容不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise CNInfoError("巨潮响应结构错误")
    if str(payload.get("resultcode")) != "200":
        raise CNInfoError("巨潮拒绝股本请求，请检查供应商服务状态")
    records = payload.get("records")
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise CNInfoError("巨潮记录格式或数量超出限制")
    if payload.get("hasMore") is True or payload.get("has_more") is True:
        raise CNInfoError("巨潮响应有未返回的分页，不能确认历史完整")
    declared = payload.get("count")
    if (
        declared is None
        or isinstance(declared, bool)
        or not re.fullmatch(r"\d+", str(declared))
        or int(declared) != len(records)
    ):
        raise CNInfoError("巨潮返回条数与声明不一致，可能存在截断")
    seen = {}
    for row in records:
        if not isinstance(row, dict) or str(row.get("SECCODE", "")).strip() != symbol[:6]:
            raise CNInfoError("巨潮返回股票代码与请求不符")
        changed = iso_date(row.get("VARYDATE"))
        if not start <= changed <= end:
            raise CNInfoError("巨潮返回的变动日期超出请求范围")
        announced = iso_date(row.get("DECLAREDATE"), optional=True)
        total = shares_from_wan(row.get("F003N"))
        floating = shares_from_wan(row.get("F022N"), optional=True)
        if floating is not None and floating > total:
            raise CNInfoError("巨潮流通 A 股大于公司总股本")
        event = {
            "symbol": symbol,
            "period_end": None,
            "change_date": changed,
            "announce_date": announced,
            "total_shares": total,
            "float_shares": floating,
            "source": SOURCE,
            "change_reason": row.get("F002V"),
        }
        key = (symbol, changed, announced, SOURCE)
        if key in seen and seen[key] != event:
            raise CNInfoError("巨潮同一变动及公告日期存在冲突股本记录")
        seen[key] = event
    return sorted(seen.values(), key=lambda e: (e["change_date"], e["announce_date"] or ""))


def retain_history(events: list[dict], start: str = RETAIN_START) -> list[dict]:
    """Keep the opening state plus late disclosures; never fill from the future."""
    anchors = [
        e for e in events
        if e["change_date"] < start and e["announce_date"] is not None and e["announce_date"] < start
    ]
    anchor = max(anchors, key=lambda e: (e["change_date"], e["announce_date"])) if anchors else None
    return [
        e for e in events
        if e is anchor or e["change_date"] >= start or e["announce_date"] is None
        or e["announce_date"] >= start
    ]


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
            capture_output=True,
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CNInfoError("系统 openssl 无法生成巨潮请求校验头") from exc
    if len(completed.stdout) != 16:
        raise CNInfoError("巨潮请求校验头生成异常")
    return base64.b64encode(completed.stdout).decode("ascii")


class Client:
    """Serial requests with a one-second start interval and bounded responses."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        opener=urlopen,
        monotonic=time.monotonic,
        sleeper=time.sleep,
        key_factory=make_enckey,
        timeout: float = 15,
        retries: int = 2,
    ):
        if not 1 <= timeout <= 30 or not 0 <= retries <= 2:
            raise ValueError("巨潮请求限制无效")
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._opener, self._monotonic, self._sleep = opener, monotonic, sleeper
        self._key_factory = key_factory
        self.timeout, self.retries = timeout, retries
        self._lock = threading.Lock()
        self._last_start = None

    def _save_raw(self, symbol: str, body: bytes, suffix: str) -> None:
        if self.cache_dir is None:
            return
        directory = self.cache_dir / "raw" / symbol
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
        path = directory / f"{stamp}-{uuid.uuid4().hex}.{suffix}"
        with path.open("xb") as handle:
            handle.write(body[:MAX_RESPONSE_BYTES])

    def fetch_history(self, symbol: str, *, end: str | None = None) -> list[dict]:
        symbol = normalize_symbol(symbol)
        end = iso_date(end or beijing_today())
        params = urlencode({"scode": symbol[:6], "sdate": HISTORY_START, "edate": end})
        with self._lock:
            for attempt in range(self.retries + 1):
                if self._last_start is not None:
                    self._sleep(max(0, 1 - (self._monotonic() - self._last_start)))
                request = Request(
                    ENDPOINT + "?" + params,
                    data=b"",
                    method="POST",
                    headers={
                        "Accept": "application/json, */*",
                        "Accept-Encoding": "identity",
                        "Accept-Enckey": self._key_factory(),
                        "Origin": "https://webapi.cninfo.com.cn",
                        "Referer": "https://webapi.cninfo.com.cn/",
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/93.0.4577.63 Safari/537.36"
                        ),
                        "X-Requested-With": "XMLHttpRequest",
                    },
                )
                self._last_start = self._monotonic()
                retryable, failed = False, None
                try:
                    with self._opener(request, timeout=self.timeout) as response:
                        content = response.read(MAX_RESPONSE_BYTES + 1)
                except HTTPError as exc:
                    self._save_raw(symbol, exc.read(MAX_RESPONSE_BYTES), "body")
                    exc.close()
                    retryable = exc.code == 429 or 500 <= exc.code < 600
                    failed = CNInfoError(f"巨潮股本请求失败（HTTP {exc.code}）")
                except (URLError, TimeoutError, OSError, HTTPException) as exc:
                    retryable = True
                    failed = CNInfoError("巨潮股本网络请求失败")
                    failed.__cause__ = exc
                if failed is not None:
                    if retryable and attempt < self.retries:
                        self._sleep(min(2**attempt, 4))
                        continue
                    raise failed
                if len(content) > MAX_RESPONSE_BYTES:
                    self._save_raw(symbol, content, "truncated")
                    raise CNInfoError("巨潮单次响应超过 2 MiB 限制")
                self._save_raw(symbol, content, "json")
                return retain_history(normalize_payload(content, symbol, HISTORY_START, end))
        raise CNInfoError("巨潮重试次数耗尽")
