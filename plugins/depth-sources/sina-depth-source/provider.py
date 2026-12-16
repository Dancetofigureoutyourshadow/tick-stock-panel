from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.data_providers.base import ProviderRequestError

from .client import SinaDepthClient

logger = logging.getLogger(__name__)
BEIJING = ZoneInfo("Asia/Shanghai")
BATCH = 60
_SYMBOL = re.compile(r"\d{6}\.(SH|SZ|BJ)")
_BID_VOLUME_IDX = (10, 12, 14, 16, 18)
_BID_PRICE_IDX = (11, 13, 15, 17, 19)
_ASK_VOLUME_IDX = (20, 22, 24, 26, 28)
_ASK_PRICE_IDX = (21, 23, 25, 27, 29)
_COLUMNS = ["symbol", "bid_prices", "bid_volumes", "ask_prices", "ask_volumes", "timestamp"]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _price(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid price")
    return value


def _volume(raw: str) -> int | float:
    # 新浪量单位为股; 面板契约为手。保留精确值, 科创板零股不向下取整。
    value = float(raw) / 100
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid volume")
    return int(value) if value.is_integer() else value


def _timestamp_ms(date_raw: str, time_raw: str) -> int:
    try:
        stamp = datetime.strptime(f"{date_raw} {time_raw}", "%Y-%m-%d %H:%M:%S")
        return int(stamp.replace(tzinfo=BEIJING).timestamp() * 1000)
    except ValueError:
        return _now_ms()


def _depth_entry(fields: list[str]) -> dict | None:
    if len(fields) < 32:
        return None
    try:
        bid_prices = [_price(fields[i]) for i in _BID_PRICE_IDX]
        bid_volumes = [_volume(fields[i]) for i in _BID_VOLUME_IDX]
        ask_prices = [_price(fields[i]) for i in _ASK_PRICE_IDX]
        ask_volumes = [_volume(fields[i]) for i in _ASK_VOLUME_IDX]
    except (TypeError, ValueError):
        return None
    return {
        "bid_prices": bid_prices,
        "bid_volumes": bid_volumes,
        "ask_prices": ask_prices,
        "ask_volumes": ask_volumes,
        "timestamp": _timestamp_ms(fields[30], fields[31]),
    }


class Provider:
    name = "sina_depth"

    def __init__(self, client=None):
        self.config = SimpleNamespace(datasets={"depth5": {}})
        self._client = client if client is not None else SinaDepthClient()

    def get_depth_batch(self, symbols) -> dict[str, dict]:
        targets = list(dict.fromkeys(
            symbol for symbol in symbols
            if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol)
        ))
        result: dict[str, dict] = {}
        for start in range(0, len(targets), BATCH):
            chunk = targets[start:start + BATCH]
            codes = [symbol[-2:].lower() + symbol[:6] for symbol in chunk]
            lines = self._client.depth_lines(codes)
            for symbol, code in zip(chunk, codes, strict=True):
                fields = lines.get(code)
                if fields is None:
                    continue
                entry = _depth_entry(fields)
                if entry is not None:
                    result[symbol] = entry
        return result

    def test_dataset(self, dataset: str, symbols=None) -> dict:
        result = {
            "provider": self.name,
            "dataset": dataset,
            "rows": 0,
            "columns": _COLUMNS,
            "preview": [],
        }
        if dataset != "depth5":
            return {**result, "error": "新浪五档数据源仅实现 depth5 能力"}
        sample = list(symbols or ["600000.SH", "000001.SZ"])[:10]
        try:
            depth = self.get_depth_batch(sample)
        except ProviderRequestError as exc:
            return {**result, "error": str(exc)}
        if not depth:
            return {**result, "error": "试拉返回 0 条有效五档，不能视为验证通过"}
        preview = [{"symbol": symbol, **entry} for symbol, entry in list(depth.items())[:3]]
        return {**result, "rows": len(depth), "preview": preview}

    def close(self) -> None:
        self._client.close()


def availability() -> tuple[bool, str]:
    try:
        import httpx  # noqa: F401
    except ImportError:
        return False, "宿主缺少 httpx 依赖，无法启用新浪五档"
    return True, "本地检查通过：httpx 可用，免费接口无需 Key"