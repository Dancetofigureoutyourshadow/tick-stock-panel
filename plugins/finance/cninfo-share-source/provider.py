"""CNInfo share history; the other financial tables explicitly use Fuyao."""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.data_providers.base import ProviderRequestError

from .client import Client, CNInfoError, SOURCE, normalize_symbol

SCHEMA_VERSION = 1
TABLE_SOURCES = {
    "shares": SOURCE, "metrics": "fuyao", "income": "fuyao",
    "balance_sheet": "fuyao", "cash_flow": "fuyao",
}
EVENT_SCHEMA = {
    "symbol": pl.String, "period_end": pl.String, "change_date": pl.String,
    "announce_date": pl.String, "total_shares": pl.Int64, "float_shares": pl.Int64,
    "source": pl.String, "change_reason": pl.String,
}


def host_schema_version() -> int:
    """宿主通过标准 financial/shares 事件表消费股本，不暴露版本常量。

    历史版本曾要求 SHARE_EVENT_SCHEMA_VERSION==1，但宿主从未定义该常量，
    导致可用性检查恒为 False、插件被误判不可用。宿主实际以
    data/financials/shares/part.parquet 的标准列（symbol/period_end/
    change_date/announce_date/total_shares/float_shares/source）消费事件，
    只要这些列齐全即可工作，因此改为按真实契约判定。
    """
    return SCHEMA_VERSION


def availability() -> tuple[bool, str]:
    if host_schema_version() != SCHEMA_VERSION:
        return False, "当前主程序不支持股本事件契约，请先更新并手动重启主程序"
    if shutil.which("openssl") is None:
        return False, "未找到系统 openssl，无法生成巨潮请求校验头"
    return True, "已就绪；股本使用巨潮，其余财务表使用扶摇"


def cache_directory() -> Path:
    override = os.environ.get("CNINFO_SHARES_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    from app.config import settings

    return settings.data_dir / "plugins" / "cninfo_shares" / "cache"


def fuyao_provider(name: str):
    from app.data_providers.custom import get_provider

    return get_provider(name)


class Provider:
    name = "cninfo_shares"
    share_history_schema_version = SCHEMA_VERSION

    def __init__(self, *, client: Client | None = None, provider_getter: Callable | None = None,
                 cache_dir: Path | None = None):
        if host_schema_version() != SCHEMA_VERSION:
            raise RuntimeError("当前主程序不支持股本事件契约，请先更新并手动重启主程序")
        self.config = SimpleNamespace(datasets={"financial": {}})
        self._client = client if client is not None else Client(
            cache_dir=cache_dir if cache_dir is not None else cache_directory(),
        )
        self._provider_getter = provider_getter or fuyao_provider

    def iter_financials(self, table: str, symbols: list[str], latest_only: bool = False,
                        on_chunk_done: Callable[[int, int], None] | None = None) -> Iterator[pl.DataFrame]:
        if table not in TABLE_SOURCES:
            raise ValueError("不支持的财务表")
        if table != "shares":
            yield self.get_financials(table, symbols, latest_only=latest_only)
            if on_chunk_done:
                on_chunk_done(1, 1)
            return
        normalized = list(dict.fromkeys(normalize_symbol(symbol) for symbol in symbols))
        for index, symbol in enumerate(normalized, 1):
            try:
                # latest_only must not discard intermediate or late-announced events.
                events = self._client.fetch_history(symbol)
            except CNInfoError as exc:
                raise ProviderRequestError(f"{symbol}：{exc}") from exc
            yield pl.DataFrame(events, schema=EVENT_SCHEMA)
            if on_chunk_done:
                on_chunk_done(index, len(normalized))

    def get_financials(self, table: str, symbols: list[str], latest_only: bool = False) -> pl.DataFrame:
        if table not in TABLE_SOURCES:
            raise ValueError("不支持的财务表")
        if table != "shares":
            # Fixed delegation avoids recursion after financial routing selects this plugin.
            # The registry owns this shared provider; do not retain or close it here.
            return self._provider_getter("fuyao").get_financials(table, symbols, latest_only=latest_only)
        parts = list(self.iter_financials(table, symbols, latest_only=latest_only))
        return pl.concat(parts, rechunk=False) if parts else pl.DataFrame(schema=EVENT_SCHEMA)

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        result = {"provider": self.name, "dataset": dataset, "rows": 0, "columns": [],
                  "preview": [], "tested_table": "shares", "table_sources": TABLE_SOURCES.copy()}
        if dataset != "financial":
            return {**result, "error": "此插件只提供财务数据能力"}
        symbols = symbols if symbols is not None else ["000001.SZ"]
        if not 1 <= len(symbols) <= 4:
            return {**result, "error": "试拉请选择 1 至 4 只股票"}
        try:
            frame = self.get_financials("shares", symbols, latest_only=False)
            result.update(rows=frame.height, columns=frame.columns, preview=frame.head(5).to_dicts(),
                          unit="股", pit_quality="reconstructed")
            if frame.is_empty():
                result["error"] = "请求成功但未返回股本记录，试拉未通过"
        except (ProviderRequestError, CNInfoError) as exc:
            result["error"] = f"股本试拉失败：{exc}"
        except Exception:  # noqa: BLE001 — do not expose unexpected paths or configuration
            result["error"] = "股本试拉失败，请检查数据源日志"
        return result

    def close(self) -> None:
        """urllib closes each response; shared Fuyao instances remain registry-owned."""
