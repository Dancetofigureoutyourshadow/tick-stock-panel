"""ELTDX 1-minute K-line data source provider."""
from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import polars as pl
from app.data_providers.base import ProviderRequestError

from .eltdx_client import EltdxMinuteClient, normalize_symbol

logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")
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
PAGE_SIZE = 800
MAX_PAGES = 64
MAX_WORKERS = 5
OUTPUT_ROWS = 50_000
OUTPUT_SYMBOLS = 50
MINUTE_HISTORY_DAYS = 90
MIN_ELTDX_VERSION = "3.3.7"
INSTALL_HINT = "请按插件说明使用 requirements.txt 安装 ELTDX 原生 wheel 到后端虚拟环境"


def _now() -> datetime:
    return datetime.now(BEIJING).replace(tzinfo=None)


def _wallclock(value: datetime | None) -> datetime | None:
    """Convert a possibly aware window bound to Beijing naive wall clock."""
    if value is None:
        return None
    return value.astimezone(BEIJING).replace(tzinfo=None) if value.tzinfo else value


def _request_count(start: datetime | None, end: datetime) -> int:
    """Pick the smallest page that can cover the requested date window."""
    if start is None:
        return PAGE_SIZE
    span_days = max(1, (end.date() - start.date()).days + 1)
    needed = span_days * 240 + 60
    return max(1, min(PAGE_SIZE, needed))


def _bar_datetime(bar) -> datetime | None:
    value = getattr(bar, "time", None)
    if not isinstance(value, datetime):
        return None
    return value.astimezone(BEIJING).replace(tzinfo=None) if value.tzinfo else value


def _module_available() -> bool:
    try:
        return importlib.util.find_spec("eltdx") is not None
    except Exception:  # noqa: BLE001 — a broken installation can raise here
        return False


def _module_version() -> str:
    try:
        return importlib.metadata.version("eltdx")
    except Exception:  # noqa: BLE001
        return ""


def _load_native_library() -> None:
    from eltdx._native_abi import load_native

    load_native()


def availability() -> tuple[bool, str]:
    """Local readiness only; no network request at application startup."""
    if not _module_available():
        return False, f"未安装 eltdx；{INSTALL_HINT}"
    version = _module_version()
    if version:
        try:
            from packaging.version import Version

            if Version(version) < Version(MIN_ELTDX_VERSION):
                return False, f"eltdx 版本过低（当前 {version}，需要 >= {MIN_ELTDX_VERSION}）"
        except Exception as exc:  # noqa: BLE001 — metadata format is not worth failing startup for
            logger.debug("eltdx version parse failed: %s", exc)
    try:
        _load_native_library()
    except (ImportError, OSError, RuntimeError) as exc:
        return False, f"eltdx 原生扩展无法加载（{type(exc).__name__}）；{INSTALL_HINT}"
    return True, "已就绪；通过 eltdx 直连 1 分钟 K（股票/ETF）"


class Provider:
    """TSP external minute provider backed by eltdx."""

    name = "eltdx_minute"
    minute_history_days = MINUTE_HISTORY_DAYS

    def __init__(self, client=None):
        self.config = type("Config", (), {"datasets": {"minute": {}}})()
        self._client = client if client is not None else EltdxMinuteClient()

    @staticmethod
    def minute_time_contract() -> dict:
        """Expose current evidence; bar labels and closure remain unknown."""
        return {
            "schema_version": 1,
            "period": "1m",
            "raw_timestamp_field": "bar.time",
            "raw_clock": "Asia/Shanghai wall clock after explicit offset conversion; naive otherwise",
            "raw_timezone_normalization": "aware values converted to Asia/Shanghai; naive preserved",
            "bar_label": "unknown",
            "bar_closed_proven": False,
            "closure_basis": None,
            "sessions": [],
            "source_lunch_mapping_proven": False,
            "vendor_default_bar_time": "BAR_TIME_START",
            "vendor_documentation_scope": "5m example only; not proof for 1m lunch labels or closure",
        }

    def _fetch_symbol(self, symbol: str, start: datetime | None, end: datetime) -> list[dict]:
        rows: list[dict] = []
        offset = 0
        pages = 0
        page_size = _request_count(start, end)
        while pages < MAX_PAGES:
            try:
                series = self._client.minute_page(symbol, start=offset, count=page_size)
            except ProviderRequestError:
                raise
            except Exception as exc:
                raise ProviderRequestError(
                    f"ELTDX 分钟K {symbol} 取数失败: {type(exc).__name__}"
                ) from exc
            bars = tuple(getattr(series, "bars", ()) or ())
            if not bars:
                break
            stamps = [_bar_datetime(bar) for bar in bars]
            valid_stamps = [stamp for stamp in stamps if stamp is not None]
            if not valid_stamps:
                logger.warning("ELTDX 分钟K %s 返回 %d 根但时间字段全部无法解析", symbol, len(bars))
                break
            for bar, stamp in zip(bars, stamps):
                if stamp is None:
                    continue
                if start is not None and stamp < start:
                    continue
                if stamp > end:
                    continue
                row = self._map_bar(symbol, bar, stamp)
                if row is not None:
                    rows.append(row)
            if start is not None and min(valid_stamps) < start:
                break
            if len(bars) < page_size:
                break
            offset += len(bars)
            pages += 1
        if pages >= MAX_PAGES:
            raise ProviderRequestError(f"ELTDX 分钟K {symbol} 分页达到上限")
        return rows

    @staticmethod
    def _map_bar(symbol: str, bar, stamp: datetime) -> dict | None:
        try:
            open_price = float(bar.open)
            high = float(bar.high)
            low = float(bar.low)
            close = float(bar.close)
            volume = float(bar.volume_lots)
        except (TypeError, ValueError, AttributeError):
            return None
        amount = getattr(bar, "amount", None)
        return {
            "symbol": symbol,
            "datetime": stamp,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "amount": float(amount) if amount is not None else None,
        }

    def iter_minute(
        self,
        symbols,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done=None,
    ):
        if freq != "1m":
            raise ProviderRequestError("ELTDX 分钟源仅支持 1m，其他周期由面板本地聚合")
        if asset_type not in {"stock", "etf", "index"}:
            raise ProviderRequestError(f"ELTDX 分钟源不支持资产类型: {asset_type}")
        if asset_type == "index":
            logger.warning("ELTDX 分钟源暂不接入指数分钟，请保留腾讯分钟源或其他指数分钟源")
            if on_chunk_done is not None:
                on_chunk_done(0, 0)
            return
        start = _wallclock(start_time)
        end = _wallclock(end_time) or _now()
        if start is not None and start > end:
            raise ProviderRequestError("分钟请求起始时间不能晚于截止时间")

        targets: list[str] = []
        for symbol in symbols:
            try:
                normalize_symbol(symbol)
            except (TypeError, ValueError) as exc:
                raise ProviderRequestError(str(exc)) from exc
            if symbol not in targets:
                targets.append(symbol)
        total = len(targets)
        if on_chunk_done is not None:
            on_chunk_done(0, total)
        if not targets:
            return

        pending: list[dict] = []
        completed = 0
        pending_symbols = 0
        with ThreadPoolExecutor(
            max_workers=min(MAX_WORKERS, total), thread_name_prefix="eltdx-minute"
        ) as executor:
            futures = [
                executor.submit(self._fetch_symbol, symbol, start, end)
                for symbol in targets
            ]
            for future in futures:
                try:
                    rows = future.result()
                except ProviderRequestError:
                    raise
                except Exception as exc:
                    raise ProviderRequestError(
                        f"ELTDX 分钟K 取数失败: {type(exc).__name__}"
                    ) from exc
                pending.extend(rows)
                completed += 1
                pending_symbols += 1
                if len(pending) >= OUTPUT_ROWS or pending_symbols >= OUTPUT_SYMBOLS:
                    if pending:
                        yield pl.DataFrame(pending, schema=SCHEMA)
                    pending = []
                    pending_symbols = 0
                if on_chunk_done is not None:
                    on_chunk_done(completed, total)
        if pending:
            yield pl.DataFrame(pending, schema=SCHEMA)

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

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        result = {
            "provider": self.name,
            "dataset": dataset,
            "rows": 0,
            "columns": list(SCHEMA),
            "preview": [],
        }
        if dataset != "minute":
            return {**result, "error": "ELTDX 分钟源仅实现 minute 能力"}
        sample = (symbols or ["000001.SZ"])[:4]
        if not sample:
            return {**result, "error": "试拉请选择 1 至 4 只股票或 ETF"}
        try:
            end = _now()
            frame = self.get_minute(sample, start_time=end - timedelta(days=3), end_time=end)
        except ProviderRequestError as exc:
            return {**result, "error": str(exc)}
        preview = (
            frame.head(5)
            .with_columns(pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S"))
            .to_dicts()
            if not frame.is_empty()
            else []
        )
        if frame.is_empty():
            return {**result, "error": "请求成功但未返回分钟 K，试拉未通过"}
        return {
            **result,
            "rows": frame.height,
            "preview": preview,
            "amount_rows": frame.height - frame["amount"].null_count(),
        }

    def close(self) -> None:
        client, self._client = getattr(self, "_client", None), None
        if client is not None:
            client.close()


__all__ = ["MINUTE_HISTORY_DAYS", "SCHEMA", "Provider", "availability"]
