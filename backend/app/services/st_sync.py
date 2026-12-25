"""Incremental publication of point-in-time security-name/ST events.

Automatic requests bootstrap history before polling a successful watermark.
Previously published histories and announced future changes are preserved.
Empty results do not prove that a security has never been ST.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.data_providers import custom
from app.market_time import cn_now, cn_today
from app.services import preferences
from app.services.fs_utils import atomic_write_parquet, atomic_write_text

SCHEMA = {"symbol": pl.String, "change_date": pl.String, "announce_date": pl.String,
          "name": pl.String, "is_st": pl.Boolean, "source": pl.String}
_guard = threading.Lock()
_running: set[str] = set()
_SYMBOL = re.compile(r"(?:6\d{5}\.SH|[03]\d{5}\.SZ|[489]\d{5}\.BJ)\Z")
_HISTORY_START = date(1990, 1, 1)


def _state_path(root: Path) -> Path:
    return root / "financials/st_name_changes/.sync.json"


def _read_state(root: Path) -> dict:
    path = _state_path(root)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _write_state(root: Path, state: dict) -> None:
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))


def validate_range(start: date | None, end: date | None) -> tuple[date | None, date]:
    end = end or cn_today()
    if end > cn_today() or (start is not None and start > end):
        raise ValueError("ST 同步日期范围无效：起日须不晚于止日，止日不得晚于北京时间今天")
    return start, end


def resolve_symbols(root: Path, symbols: list[str] | None) -> list[str]:
    if symbols is not None:
        if not symbols or any(not _SYMBOL.fullmatch(s) for s in symbols):
            raise ValueError("ST 同步需使用带交易所后缀的 A 股股票代码")
        return sorted(set(symbols))
    found: set[str] = set()
    for path in sorted((root / "instruments").glob("*.parquet")):
        inst = pl.read_parquet(path, glob=False)
        type_col = "type" if "type" in inst.columns else "asset_type" if "asset_type" in inst.columns else None
        if type_col is None:
            raise ValueError("标的维表缺少 type，无法确认 ST 同步股票池")
        found.update(inst.filter(pl.col(type_col) == "stock")["symbol"].drop_nulls())
    history = root / "financials/st_name_changes/part.parquet"
    if history.exists():
        # Retain securities with existing histories even after delisting.
        found.update(pl.read_parquet(history, columns=["symbol"], glob=False)["symbol"].drop_nulls())
    return sorted(s for s in found if _SYMBOL.fullmatch(s))


def _normalized(frame: pl.DataFrame, symbols: set[str] | None = None, end: date | None = None) -> pl.DataFrame:
    if not set(SCHEMA).issubset(frame.columns):
        raise ValueError("ST 事件缺少标准列")
    out = frame.select(pl.col(c).cast(t, strict=True) for c, t in SCHEMA.items()).unique()
    if out.is_empty():
        return out
    for column in ("change_date", "announce_date"):
        parsed = out[column].str.to_date("%Y-%m-%d", strict=False)
        if ((out[column].is_not_null()) & parsed.is_null()).any():
            raise ValueError(f"ST 事件 {column} 日期无效")
    if out.select(pl.any_horizontal(pl.col(c).is_null() for c in ("symbol", "change_date", "name", "is_st", "source")).any()).item():
        raise ValueError("ST 事件关键字段为空")
    if out.filter((pl.col("name").str.strip_chars() == "") | (pl.col("source").str.strip_chars() == "")).height:
        raise ValueError("ST 事件简称或来源为空")
    if symbols is not None and set(out["symbol"]) - symbols:
        raise ValueError("ST 事件证券超出请求范围")
    if end is not None and out.filter(pl.col("announce_date") > end.isoformat()).height:
        raise ValueError("ST 事件公告日晚于查询截止日")
    if out.group_by("symbol", "change_date").len().filter(pl.col("len") > 1).height:
        raise ValueError("ST 同一证券、生效日有冲突事件")
    return out.sort("symbol", "change_date")


def sync_st_history(
    data_dir: Path,
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    symbols: list[str] | None = None,
    on_chunk_done=None,
    current_only: bool = False,
) -> dict:
    """Fetch fresh events and atomically merge; never infer non-ST from emptiness.

    Every selected security is queried from the plugin, including current-only
    requests. No snapshot or display name decides which securities need history.
    Incremental-capable plugins receive the window directly; legacy full-history
    responses are filtered before merging. Empty responses never create events.

    The historical automatic window overlaps the last *successful complete-universe*
    request by seven calendar days for delayed vendor publication. This is a
    source polling window, not a trading-day indicator window. Explicit dates
    restrict the incremental merge to the requested repair interval.
    """
    root = Path(data_dir).resolve()
    key = str(root)
    with _guard:
        if key in _running:
            raise RuntimeError("ST 数据正在同步，请等待当前任务结束")
        _running.add(key)
    try:
        start_date, end_date = validate_range(start_date, end_date)
        source = preferences.get_st_data_provider()
        if not custom.provider_has_dataset(source, "st_history"):
            raise ValueError(f"ST 历史能力不可用：数据源 {source} 未就绪，请在数据源设置中配置")
        provider = custom.get_provider(source)
        state = _read_state(root)
        target = root / "financials/st_name_changes/part.parquet"
        coverage = getattr(provider, "st_history_coverage", None)
        coverage_changed = bool(coverage and state.get("coverage_version") != coverage)
        previous = state.get("through_date") if state.get("provider") == source else None
        if current_only:
            if end_date != cn_today() or start_date not in (None, end_date):
                raise ValueError("ST 当前状态同步仅支持当天，历史日期请使用范围补同步")
            start_date = end_date
        elif start_date is None:
            if not target.exists() or coverage_changed:
                previous = None
            start_date = min(end_date, date.fromisoformat(previous)) - timedelta(days=7) if previous else _HISTORY_START
        bootstrap = not current_only and start_date <= _HISTORY_START
        requested = resolve_symbols(root, symbols)
        exchanges = set(getattr(provider, "st_exchanges", ("SH", "SZ", "BJ")))
        supported = [s for s in requested if s.rsplit(".", 1)[1] in exchanges]
        unsupported = sorted(set(requested) - set(supported))
        if not supported:
            raise ValueError("ST 同步股票池为空，或所选数据源不支持这些交易所")
        old = _normalized(pl.read_parquet(target, glob=False)) if target.exists() else pl.DataFrame(schema=SCHEMA)
        queried, unchanged = supported, 0
        fetch = getattr(provider, "get_st_history", None) if bootstrap else None
        fetch = fetch or getattr(provider, "get_st_history_incremental", None) or provider.get_st_history
        incoming = _normalized(fetch(
            queried, start_date.isoformat(), end_date.isoformat(), on_chunk_done=on_chunk_done,
        ), set(queried), end_date) if queried else pl.DataFrame(schema=SCHEMA)
        incoming = incoming.filter(
            (pl.col("announce_date") >= start_date.isoformat())
            | (pl.col("change_date") >= start_date.isoformat())
        )
        delta = incoming.join(old, on=list(SCHEMA), how="anti", nulls_equal=True)
        replace_existing = (
            coverage_changed
            and bootstrap
            and symbols is None
            and not current_only
            and set(supported) == set(requested)
            and not incoming.is_empty()
        )
        baseline = pl.DataFrame(schema=SCHEMA) if replace_existing else old
        pending = sorted(set(state.get("pending_symbols", [])) | set(delta["symbol"]))
        if replace_existing:
            # Opening ordinary-name events affect every security's dated limit
            # rule, including symbols omitted by an older incomplete source.
            pending = sorted(set(pending) | set(supported))
        merged = pl.concat([
            baseline.join(incoming.select("symbol", "change_date"), on=["symbol", "change_date"], how="anti"),
            incoming,
        ]).sort("symbol", "change_date")
        revision = uuid.uuid4().hex
        result = {
            "provider": source, "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
            "mode": "current" if current_only else "history",
            "incremental": not bootstrap,
            "symbols_checked": len(queried), "symbols_unchanged": unchanged,
            "unsupported_symbols": unsupported,
            "events_received": incoming.height, "events_changed": delta.height,
            "events_total": merged.height, "changed_symbols": pending, "revision": revision,
        }
        # Journal the recomputation obligation before publishing the table. If
        # parquet or the final watermark write fails, a retry still recomputes.
        journal = {**state, "revision": revision, "pending_symbols": pending}
        _write_state(root, journal)
        if not merged.equals(old):
            atomic_write_parquet(merged, target)
        universe_id = hashlib.sha256("\n".join(supported).encode()).hexdigest()
        contiguous = bool(previous and start_date <= date.fromisoformat(previous) + timedelta(days=1))
        complete = symbols is None and not current_only and (contiguous or (bootstrap and not incoming.is_empty()))
        through = max(previous or "", end_date.isoformat()) if complete else previous
        _write_state(root, {
            **journal, "provider": source, "through_date": through,
            "last_success_at": cn_now().isoformat(), "last_request": result,
            "universe_id": universe_id, "complete_universe": complete,
            "coverage_version": coverage,
        })
        return result
    finally:
        with _guard:
            _running.remove(key)


def acknowledge_recomputed(data_dir: Path, result: dict) -> None:
    """Clear the obligation only after the matching enriched publication succeeds."""
    root = Path(data_dir).resolve()
    with _guard:
        if str(root) in _running:
            return
        state = _read_state(root)
        if state.get("revision") == result["revision"]:
            _write_state(root, {**state, "pending_symbols": []})
