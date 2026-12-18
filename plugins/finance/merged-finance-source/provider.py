"""Compose bundled baostock/CNInfo logic with the retained built-in fuyao provider."""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from types import SimpleNamespace

import polars as pl

from app.data_providers.base import ProviderRequestError

from .baostock_provider import Provider as BaoStockProvider
from .baostock_provider import availability as baostock_availability
from .cninfo_provider import Provider as CNInfoProvider
from .cninfo_provider import availability as cninfo_availability

logger = logging.getLogger(__name__)

FUYAO = "fuyao"
# BAOSTOCK and CNINFO are diagnostic source identifiers inherited from the old
# providers. They are bundled local instances, never host-registry keys.
BAOSTOCK = "baostock_source"
CNINFO = "cninfo_shares"
REPORT_TABLES = ("metrics", "income", "balance_sheet", "cash_flow")
FINANCIAL_TABLES = (*REPORT_TABLES, "shares")

# Route order is part of the data contract. cninfo_shares is the only source
# with the announcement-dated share-event schema; baostock's quarterly totalShare
# cannot safely substitute for that history.
TABLE_ROUTES = {
    "metrics": (FUYAO, BAOSTOCK),
    "income": (FUYAO, BAOSTOCK),
    "balance_sheet": (FUYAO, BAOSTOCK),
    "cash_flow": (FUYAO, BAOSTOCK),
    "shares": (CNINFO,),
}

_METADATA_COLUMNS = {
    "source", "source_provider", "provider_status", "source_statuses_json",
    "source_by_field_json", "source_conflicts_json", "degradation_reason",
}
_BAOSTOCK_ALIASES = {
    "metrics": {"roeAvg": "roe", "npMargin": "net_margin", "gpMargin": "gross_margin"},
    "income": {"netProfit": "net_income", "epsTTM": "eps_ttm", "roeAvg": "roe"},
    "balance_sheet": {"liabilityToAsset": "debt_to_asset_ratio", "currentRatio": "current_ratio"},
    "cash_flow": {"CFOToOR": "operating_cash_to_revenue", "CFOToNP": "operating_cash_to_net_income"},
}


def availability() -> tuple[bool, str]:
    ready, message = baostock_availability()
    if not ready:
        return False, message
    ready, message = cninfo_availability()
    if not ready:
        return False, message
    return True, "已就绪；股本使用包内巨潮，财务表由宿主保留的扶摇与包内 baostock 组合"


def _registry_provider(name: str):
    # fuyao is the only retained built-in source resolved through the host.
    if name != FUYAO:
        raise KeyError(name)
    from app.data_providers.custom import get_provider

    return get_provider(name)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _is_timeout(error: Exception) -> bool:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__.lower()
        try:
            message = str(current).lower()
        except Exception:  # noqa: BLE001 - status reporting must not mask source failure
            message = ""
        if "timeout" in name or "timedout" in name or "超时" in message:
            return True
        current = current.__cause__ or current.__context__
    return False


def _normalize_baostock(table: str, frame: pl.DataFrame) -> pl.DataFrame:
    aliases = _BAOSTOCK_ALIASES.get(table, {})
    additions = [
        pl.col(source).alias(target)
        for source, target in aliases.items()
        if source in frame.columns and target not in frame.columns
    ]
    return frame.with_columns(additions) if additions else frame


def _missing_source_reason(source_name: str) -> str:
    if source_name == FUYAO:
        return "宿主保留的内置来源 fuyao 未注册、未启用或当前不可用"
    return f"包内来源 {source_name} 当前不可用"


def _route_description() -> dict[str, list[dict[str, str | int]]]:
    roles = {
        FUYAO: "主来源；宿主保留的内置来源，相同报告期及字段冲突时优先",
        BAOSTOCK: "包内补充来源；填补扶摇缺少的报告期或字段",
        CNINFO: "包内唯一股本事件来源",
    }
    return {
        table: [
            {"provider": name, "priority": index, "role": roles[name]}
            for index, name in enumerate(sources, 1)
        ]
        for table, sources in TABLE_ROUTES.items()
    }


class Provider:
    name = "merged_finance_source"
    builtin = False

    def __init__(
        self,
        *,
        provider_getter: Callable | None = None,
        baostock_provider=None,
        cninfo_provider=None,
    ):
        self.config = SimpleNamespace(datasets={"financial": {}})
        self._provider_getter = provider_getter or _registry_provider
        self._baostock = baostock_provider if baostock_provider is not None else BaoStockProvider()
        self._cninfo = cninfo_provider if cninfo_provider is not None else CNInfoProvider()
        self._call_lock = threading.RLock()
        self._status_lock = threading.Lock()
        self._last_status: dict[str, dict] = {}

    def get_last_status(self) -> dict[str, dict]:
        """Return per-table route diagnostics from the most recent calls."""
        with self._status_lock:
            return json.loads(json.dumps(self._last_status))

    def _save_status(self, table: str, detail: dict) -> None:
        with self._status_lock:
            self._last_status[table] = detail

    def _source(self, source_name: str):
        if source_name == FUYAO:
            # fuyao is a retained built-in provider. The bundled implementations
            # below are local instances and never looked up in the registry.
            return self._provider_getter(source_name)
        if source_name == BAOSTOCK:
            return self._baostock
        if source_name == CNINFO:
            return self._cninfo
        raise KeyError(source_name)

    def _fetch_source(
        self, source_name: str, table: str, symbols: list[str], latest_only: bool,
    ) -> tuple[pl.DataFrame | None, dict]:
        try:
            source = self._source(source_name)
        except (KeyError, ValueError):
            return None, {
                "status": "missing", "rows": 0,
                "reason": _missing_source_reason(source_name),
            }
        except Exception as exc:  # noqa: BLE001 - isolate one optional source
            return None, {"status": "failed", "rows": 0, "error_type": type(exc).__name__}

        # A disabled or misconfigured provider can still be present as a stable
        # placeholder. Do not call it or mistake it for an empty success.
        if getattr(source, "reason", None):
            return None, {
                "status": "missing", "rows": 0,
                "reason": _missing_source_reason(source_name),
            }
        method = getattr(source, "get_financials", None)
        if not callable(method):
            return None, {"status": "failed", "rows": 0, "reason": "来源缺少财务接口"}
        try:
            frame = method(table, symbols, latest_only=latest_only)
            if not isinstance(frame, pl.DataFrame):
                raise TypeError("Provider.get_financials 必须返回 Polars DataFrame")
            if frame.is_empty():
                # Fuyao and baostock may internally soften some per-symbol
                # failures into an empty frame, so avoid calling this success.
                certainty = "valid_empty" if source_name == CNINFO else "empty_or_soft_failure"
                reason = "请求成功但无事件" if certainty == "valid_empty" else "原接口的合法空结果与内部软失败无法区分"
                return frame, {"status": "empty", "rows": 0, "empty_semantics": certainty,
                               "reason": reason}
            required = {"symbol", "change_date", "announce_date", "total_shares", "float_shares", "source"} if table == "shares" else {"symbol", "period_end"}
            missing = sorted(required - set(frame.columns))
            if missing:
                raise ValueError("来源结果缺少必要列")
            returned = set(frame["symbol"].drop_nulls().cast(pl.String).to_list())
            unexpected = sorted(returned - set(symbols))
            if unexpected:
                raise ValueError("来源返回了请求范围之外的标的")
            frame = frame.with_columns(pl.col("symbol").cast(pl.String))
            if source_name == BAOSTOCK:
                frame = _normalize_baostock(table, frame)
            missing_symbols = sorted(set(symbols) - returned)
            status = "partial" if missing_symbols else "ok"
            detail = {"status": status, "rows": frame.height}
            if missing_symbols:
                detail["missing_symbol_count"] = len(missing_symbols)
                detail["reason"] = "来源未返回全部请求标的"
            return frame, detail
        except Exception as exc:  # noqa: BLE001 - classify, then let other source run
            timed_out = _is_timeout(exc)
            return None, {
                "status": "timeout" if timed_out else "failed", "rows": 0,
                "error_type": type(exc).__name__,
            }

    @staticmethod
    def _share_result(frame: pl.DataFrame, status: dict, statuses: dict, symbols: list[str]) -> pl.DataFrame:
        if status["status"] == "partial":
            raise ProviderRequestError("巨潮股本来源未返回全部标的，拒绝发布不完整事件表")
        if frame.is_empty():
            return frame
        by_field = {column: CNINFO for column in frame.columns if column not in _METADATA_COLUMNS}
        degradation = [] if status["status"] == "ok" else ["cninfo_shares:" + status["status"]]
        return frame.with_columns([
            pl.lit(CNINFO).alias("source_provider"),
            pl.lit("ok").alias("provider_status"),
            pl.lit(_json(statuses)).alias("source_statuses_json"),
            pl.lit(_json(by_field)).alias("source_by_field_json"),
            pl.lit("[]").alias("source_conflicts_json"),
            pl.lit(_json(degradation)).alias("degradation_reason"),
        ])

    @staticmethod
    def _merge_reports(
        frames: dict[str, pl.DataFrame], statuses: dict[str, dict], table: str,
        latest_only: bool,
    ) -> tuple[pl.DataFrame, list[dict]]:
        merged: dict[tuple[str, str], dict] = {}
        field_sources: dict[tuple[str, str], dict[str, list[str]]] = {}
        row_sources: dict[tuple[str, str], list[str]] = {}
        conflicts: dict[tuple[str, str], list[dict]] = {}

        for source_name in TABLE_ROUTES[table]:
            frame = frames.get(source_name)
            if frame is None or frame.is_empty():
                continue
            for item in frame.to_dicts():
                symbol = str(item["symbol"])
                period_end = str(item["period_end"])
                key = (symbol, period_end)
                target = merged.setdefault(key, {"symbol": symbol, "period_end": period_end})
                owners = field_sources.setdefault(key, {})
                sources = row_sources.setdefault(key, [])
                if source_name not in sources:
                    sources.append(source_name)
                announce_date = item.get("announce_date")
                if announce_date is not None:
                    previous = target.get("announce_date")
                    if previous is None or str(announce_date) > str(previous):
                        target["announce_date"] = announce_date
                        owners["announce_date"] = [source_name]
                    elif str(announce_date) == str(previous):
                        owners.setdefault("announce_date", [])
                        if source_name not in owners["announce_date"]:
                            owners["announce_date"].append(source_name)
                for field, value in item.items():
                    if field in _METADATA_COLUMNS or field in {"symbol", "period_end", "announce_date"} or value is None:
                        continue
                    if field not in target or target[field] is None:
                        target[field] = value
                        owners[field] = [source_name]
                    elif target[field] == value:
                        owners.setdefault(field, [])
                        if source_name not in owners[field]:
                            owners[field].append(source_name)
                    else:
                        conflicts.setdefault(key, []).append({
                            "field": field, "kept_source": owners[field][0],
                            "ignored_source": source_name,
                            "kept_value": target[field], "ignored_value": value,
                        })

        records = []
        conflicts_out = []
        status_json = _json(statuses)
        degradation = [
            f"{name}:{detail['status']}"
            for name, detail in statuses.items()
            if detail["status"] != "ok"
        ]
        for key in sorted(merged):
            record = merged[key]
            providers = row_sources[key]
            record["source"] = "+".join(providers)
            record["source_provider"] = "+".join(providers)
            record["source_by_field_json"] = _json(field_sources.get(key, {}))
            row_conflicts = conflicts.get(key, [])
            record["source_conflicts_json"] = _json(row_conflicts)
            record["source_statuses_json"] = status_json
            record["degradation_reason"] = _json(degradation)
            record["provider_status"] = "degraded" if degradation or row_conflicts else "ok"
            records.append(record)
            conflicts_out.extend({"symbol": key[0], "period_end": key[1], **item} for item in row_conflicts)

        if latest_only and records:
            newest: dict[str, str] = {}
            for record in records:
                symbol = record["symbol"]
                newest[symbol] = max(newest.get(symbol, ""), record["period_end"])
            records = [record for record in records if record["period_end"] == newest[record["symbol"]]]
        return (pl.DataFrame(records, infer_schema_length=None) if records else pl.DataFrame(), conflicts_out)

    @staticmethod
    def _result_status(statuses: dict[str, dict], frame: pl.DataFrame, conflicts: list[dict]) -> str:
        if not frame.is_empty():
            return "ok" if all(item["status"] == "ok" for item in statuses.values()) and not conflicts else "degraded"
        values = {item["status"] for item in statuses.values()}
        for state in ("timeout", "failed", "missing"):
            if state in values:
                return state
        return "empty"

    def _load_shares(self, symbols: list[str], latest_only: bool) -> pl.DataFrame:
        frame, status = self._fetch_source(CNINFO, "shares", symbols, latest_only)
        statuses = {CNINFO: status}
        frame = frame if frame is not None else pl.DataFrame()
        detail = {
            "table": "shares", "route": list(TABLE_ROUTES["shares"]),
            "status": status["status"], "rows": frame.height,
            "source_statuses": statuses,
            "missing_sources": [CNINFO] if status["status"] == "missing" else [],
            "degradation": [] if status["status"] in ("ok", "empty") else [CNINFO],
        }
        self._save_status("shares", detail)
        if status["status"] in ("missing", "failed", "timeout"):
            raise ProviderRequestError(f"合并财务插件包内巨潮股本来源不可用（{status['status']}）")
        if frame.is_empty():
            logger.warning("merged financial shares returned empty; source states=%s", _json(statuses))
        return self._share_result(frame, status, statuses, symbols)

    def get_financials(
        self, table: str, symbols: list[str], latest_only: bool = True,
    ) -> pl.DataFrame:
        if table not in FINANCIAL_TABLES:
            raise ValueError(f"不支持的财务表: {table}")
        requested = list(dict.fromkeys(str(symbol) for symbol in symbols))
        if not requested:
            self._save_status(table, {
                "table": table, "route": list(TABLE_ROUTES[table]), "status": "empty",
                "rows": 0, "source_statuses": {}, "missing_sources": [],
                "degradation": [], "reason": "请求标的列表为空",
            })
            return pl.DataFrame()

        with self._call_lock:
            if table == "shares":
                return self._load_shares(requested, latest_only)

            frames: dict[str, pl.DataFrame] = {}
            statuses: dict[str, dict] = {}
            for source_name in TABLE_ROUTES[table]:
                frame, status = self._fetch_source(source_name, table, requested, latest_only)
                statuses[source_name] = status
                if frame is not None and not frame.is_empty():
                    frames[source_name] = frame
            result, conflicts = self._merge_reports(frames, statuses, table, latest_only)
            state = self._result_status(statuses, result, conflicts)
            missing = [name for name, item in statuses.items() if item["status"] == "missing"]
            degraded = [
                f"{name}:{item['status']}"
                for name, item in statuses.items()
                if item["status"] != "ok"
            ]
            returned = set(result["symbol"].drop_nulls().to_list()) if not result.is_empty() else set()
            missing_symbols = sorted(set(requested) - returned)
            detail = {
                "table": table, "route": list(TABLE_ROUTES[table]), "status": state,
                "rows": result.height, "source_statuses": statuses,
                "missing_sources": missing, "degradation": degraded,
                "conflict_count": len(conflicts),
                "missing_symbol_count": len(missing_symbols),
            }
            if missing_symbols:
                detail["missing_symbols_sample"] = missing_symbols[:20]
            if result.is_empty():
                detail["reason"] = "没有来源返回可用报告数据"
            self._save_status(table, detail)

            if result.is_empty() and state in {"timeout", "failed", "missing"}:
                raise ProviderRequestError(f"合并财务插件 {table} 来源无可用数据（{state}）")
            if result.is_empty():
                logger.warning("merged financial %s returned empty; source states=%s", table, _json(statuses))
                return result
            if state == "degraded":
                logger.warning("merged financial %s degraded; source states=%s conflicts=%d",
                               table, _json(statuses), len(conflicts))
            result = result.with_columns([
                pl.lit(state).alias("provider_status"),
                pl.lit(_json(statuses)).alias("source_statuses_json"),
                pl.lit(_json(degraded)).alias("degradation_reason"),
            ])
            return result

    def _auxiliary(self, method_name: str, table: str, *args, **kwargs) -> pl.DataFrame:
        with self._call_lock:
            try:
                source = self._baostock
                method = getattr(source, method_name, None)
                if not callable(method):
                    raise AttributeError(method_name)
                frame = method(*args, **kwargs)
                if not isinstance(frame, pl.DataFrame):
                    raise TypeError(f"{method_name} must return Polars DataFrame")
            except Exception as exc:  # noqa: BLE001 - keep auxiliary source failure explicit
                state = "timeout" if _is_timeout(exc) else "missing" if isinstance(exc, LookupError) else "failed"
                self._save_status(table, {
                    "table": table, "route": [BAOSTOCK], "status": state, "rows": 0,
                    "source_statuses": {BAOSTOCK: {"status": state, "error_type": type(exc).__name__}},
                    "missing_sources": [BAOSTOCK] if state == "missing" else [],
                    "degradation": [BAOSTOCK],
                })
                raise ProviderRequestError(f"合并财务插件 {method_name} 来源不可用（{state}）") from None
            state = "ok" if not frame.is_empty() else "empty"
            if not frame.is_empty():
                status_detail = {"status": state, "rows": frame.height}
                statuses = {BAOSTOCK: status_detail}
                by_field = {
                    column: BAOSTOCK
                    for column in frame.columns
                    if column not in _METADATA_COLUMNS
                }
                degradation = [] if state == "ok" else [f"{BAOSTOCK}:{state}"]
                frame = frame.with_columns([
                    pl.lit(BAOSTOCK).alias("source_provider"),
                    pl.lit(state).alias("provider_status"),
                    pl.lit(_json(statuses)).alias("source_statuses_json"),
                    pl.lit(_json(by_field)).alias("source_by_field_json"),
                    pl.lit("[]").alias("source_conflicts_json"),
                    pl.lit(_json(degradation)).alias("degradation_reason"),
                ])
                if "source" not in frame.columns:
                    frame = frame.with_columns(pl.lit(BAOSTOCK).alias("source"))
            self._save_status(table, {
                "table": table, "route": [BAOSTOCK], "status": state, "rows": frame.height,
                "source_statuses": {BAOSTOCK: {"status": state, "rows": frame.height}},
                "missing_sources": [], "degradation": [] if state == "ok" else [BAOSTOCK],
            })
            if frame.is_empty():
                logger.warning("merged financial %s returned empty; source=%s status=empty", table, BAOSTOCK)
            return frame

    def fetch_valuations(self, symbols: list[str], start: str, end: str, *, on_chunk_done=None) -> pl.DataFrame:
        """Expose the bundled baostock historical valuation function."""
        return self._auxiliary("fetch_valuations", "valuations", symbols, start, end,
                               on_chunk_done=on_chunk_done)

    def fetch_financial_quarters(
        self, symbols: list[str], start_year: int, end_year: int, *, on_chunk_done=None,
    ) -> pl.DataFrame:
        """Expose the bundled baostock PIT quarter probe."""
        return self._auxiliary("fetch_financial_quarters", "financial_quarters", symbols,
                               start_year, end_year, on_chunk_done=on_chunk_done)

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        result = {
            "provider": self.name, "dataset": dataset, "rows": 0, "columns": [],
            "preview": [], "table_routes": _route_description(),
        }
        if dataset != "financial":
            return {**result, "error": "此插件只提供财务数据能力"}
        selected = list(dict.fromkeys(symbols or ["600519.SH"]))
        if not 1 <= len(selected) <= 4:
            return {**result, "error": "试拉请选择 1 至 4 只股票"}
        try:
            frame = self.get_financials("metrics", selected, latest_only=True)
            status = self.get_last_status()["metrics"]
            result.update(
                rows=frame.height, columns=frame.columns, preview=frame.head(5).to_dicts(),
                status=status,
            )
            if frame.is_empty():
                result["error"] = status.get("reason", "没有来源返回可用指标")
            elif status["status"] == "degraded":
                result["warning"] = "指标已返回，但存在缺失、降级或来源冲突；请检查 status"
        except ProviderRequestError as exc:
            status = self.get_last_status().get("metrics", {})
            result.update(status=status, error=str(exc))
        return result

    def close(self) -> None:
        # fuyao remains registry-owned; bundled providers hold no shared resources.
        pass
