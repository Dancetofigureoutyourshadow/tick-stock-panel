"""Append-only, read-only-queryable records for ordinary minute fetch cycles."""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from app.market_time import cn_now

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
MINUTE_SYNC_ATTEMPT_KIND = "minute_sync_attempt"
MINUTE_SYNC_COMPLETED_KIND = "minute_sync_completed"

UNKNOWN_TIME_CONTRACT = {
    "schema_version": 1,
    "period": "1m",
    "raw_timestamp_field": "bar.time",
    "raw_clock": "unknown",
    "raw_timezone_normalization": "unproven",
    "bar_label": "unknown",
    "bar_closed_proven": False,
    "closure_basis": None,
    "sessions": [],
    "source_lunch_mapping_proven": False,
}


def minute_time_contract(provider) -> dict:
    """Return explicit source semantics; absence or malformed proof means unknown."""
    getter = getattr(provider, "minute_time_contract", None) if provider is not None else None
    value = getter() if callable(getter) else None
    if not isinstance(value, dict):
        return copy.deepcopy(UNKNOWN_TIME_CONTRACT)
    contract = copy.deepcopy(UNKNOWN_TIME_CONTRACT)
    contract.update({
        key: copy.deepcopy(value[key])
        for key in contract
        if key in value
    })
    return contract


def contract_is_trusted(contract: dict) -> bool:
    """Only an explicit, interval-aware source proof can certify closed bars."""
    sessions = contract.get("sessions")
    return (
        contract.get("schema_version") == 1
        and contract.get("period") == "1m"
        and contract.get("bar_label") in {"start", "end"}
        and contract.get("bar_closed_proven") is True
        and contract.get("source_lunch_mapping_proven") is True
        and isinstance(contract.get("closure_basis"), str)
        and bool(contract["closure_basis"].strip())
        and isinstance(sessions, list)
        and bool(sessions)
        and all(
            isinstance(item, list) and len(item) == 2
            and all(
                isinstance(bound, str)
                and len(bound) == 5
                and bound[2] == ":"
                for bound in item
            )
            for item in sessions
        )
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="microseconds") if isinstance(value, datetime) else None


def _minute_iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if isinstance(value, datetime) else None


def _clock_value(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime):
        raise TypeError("minute cycle clock must return datetime")
    return (
        value.replace(tzinfo=None)
        if value.tzinfo is None
        else value.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    )


def _lock(handle):
    if fcntl is not None:
        with suppress(AttributeError, OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock(handle):
    if fcntl is not None:
        with suppress(AttributeError, OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class MinuteCycleCapture:
    """Collects one fetch attempt; the destination and clock are injected."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        source: str,
        symbols: Iterable[str],
        asset_type: str,
        start_time: datetime | None,
        end_time: datetime | None,
        provider=None,
        operation: str = "live_fetch",
        clock: Callable[[], datetime] | None = None,
        retry_of: str | None = None,
        cache_fallback: bool = False,
        merged: bool = False,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.source = source
        self.symbols = list(dict.fromkeys(symbols))
        self.asset_type = asset_type
        self.start_time = start_time
        self.end_time = end_time
        self.provider = provider
        self.operation = operation
        self.clock = clock or cn_now
        self.retry_of = retry_of
        self.cache_fallback = cache_fallback
        self.merged = merged
        self.started_at = _clock_value(self.clock)
        self.started_monotonic = time.monotonic()
        self.frames: list[pl.DataFrame] = []
        self.finished = False

    def observe(self, frame: pl.DataFrame | None) -> None:
        if isinstance(frame, pl.DataFrame) and not frame.is_empty():
            self.frames.append(frame.clone())

    def finish(self, *, error: BaseException | None = None) -> dict:
        if self.finished:
            raise RuntimeError("minute cycle capture already finished")
        self.finished = True
        completed_at = _clock_value(self.clock)
        contiguous = (
            self.end_time is None
            or self.end_time.tzinfo is None
            or completed_at.tzinfo is None
        )
        if contiguous and self.start_time is not None and self.end_time is not None:
            end = (
                self.end_time.replace(tzinfo=None)
                if self.end_time.tzinfo
                else self.end_time
            )
            completed_naive = (
                completed_at.replace(tzinfo=None)
                if completed_at.tzinfo
                else completed_at
            )
            if completed_naive + timedelta(seconds=2) < end:
                completed_at = completed_naive
        record = build_cycle_record(
            source=self.source,
            symbols=self.symbols,
            asset_type=self.asset_type,
            start_time=self.start_time,
            end_time=self.end_time,
            frames=self.frames,
            provider=self.provider,
            operation=self.operation,
            started_at=self.started_at,
            completed_at=completed_at,
            duration_ms=round(
                (time.monotonic() - self.started_monotonic) * 1000, 3
            ),
            error=error,
            retry_of=self.retry_of,
            cache_fallback=self.cache_fallback,
            merged=self.merged,
        )
        return append_cycle_record(self.data_dir, record)


def _number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _symbol_summary(
    rows: list[dict],
    contract: dict,
    completed_at: datetime,
) -> tuple[dict, list[str], list[dict] | None]:
    issues: list[str] = []
    times: list[datetime] = []
    clean_rows: list[dict] = []
    invalid_rows = 0
    for row in rows:
        stamp = row.get("datetime")
        if isinstance(stamp, str):
            try:
                stamp = datetime.fromisoformat(stamp)
            except ValueError:
                stamp = None
        if not isinstance(stamp, datetime) or stamp.tzinfo is not None:
            invalid_rows += 1
            continue
        stamp = stamp.replace(tzinfo=None)
        prices = [row.get(key) for key in ("open", "high", "low", "close")]
        volume = row.get("volume")
        amount = row.get("amount")
        valid = (
            all(_number(value) and value > 0 for value in prices)
            and high_consistent(row)
            and _number(volume)
            and volume >= 0
            and _number(amount)
            and amount >= 0
        )
        if not valid:
            invalid_rows += 1
            continue
        times.append(stamp)
        clean_rows.append(row)
    if not clean_rows:
        issues.append("no_valid_rows")
    if invalid_rows:
        issues.append("invalid_price_volume_or_amount")
    counts: dict[datetime, int] = {}
    for stamp in times:
        counts[stamp] = counts.get(stamp, 0) + 1
    duplicates = sorted(stamp for stamp, count in counts.items() if count > 1)
    if duplicates:
        issues.append("duplicate_minute")
    ordered = sorted(counts)
    if times != sorted(times):
        issues.append("out_of_order_minutes")
    if ordered and ordered[-1] > completed_at:
        issues.append("future_minute_after_receipt")

    trusted = contract_is_trusted(contract)
    label = contract.get("bar_label")
    closed: list[datetime] = []
    open_candidates: list[datetime] = []
    expected_closed: list[datetime] = []
    extra_labels: list[datetime] = []
    if trusted:
        allowed_raw_grid: set[datetime] = set()
        expected_raw_grid: set[datetime] = set()
        completed_floor = completed_at.replace(second=0, microsecond=0)
        for day_offset in sorted({stamp.date() for stamp in ordered} | {completed_at.date()}):
            for start_label, end_label in contract["sessions"]:
                start_hour, start_minute = map(int, start_label.split(":"))
                end_hour, end_minute = map(int, end_label.split(":"))
                start_grid = datetime.combine(
                    day_offset, datetime.min.time()
                ).replace(hour=start_hour, minute=start_minute)
                end_grid = datetime.combine(
                    day_offset, datetime.min.time()
                ).replace(hour=end_hour, minute=end_minute)
                cursor = start_grid
                while cursor <= end_grid:
                    allowed_raw_grid.add(cursor)
                    closes_at = (
                        cursor
                        if label == "end"
                        else cursor + timedelta(minutes=1)
                    )
                    if closes_at <= completed_floor:
                        expected_raw_grid.add(cursor)
                    cursor += timedelta(minutes=1)
        for stamp in ordered:
            closes_at = (
                stamp if label == "end" else stamp + timedelta(minutes=1)
            )
            if stamp not in allowed_raw_grid or stamp.date() != completed_at.date():
                extra_labels.append(stamp)
            elif closes_at <= completed_floor:
                closed.append(stamp)
            else:
                open_candidates.append(stamp)
        expected_closed = sorted(expected_raw_grid)
    missing_completed = sorted(set(expected_closed) - set(closed))
    if missing_completed:
        issues.append("missing_or_misaligned_completed_minute")
    if extra_labels:
        issues.append("extra_or_misaligned_minute_label")
    if not trusted:
        issues.append("time_semantics_unverified")
    if open_candidates:
        issues.append("unfinished_minute")

    summary = {
        "returned_rows": len(rows),
        "valid_rows": len(clean_rows),
        "invalid_rows": invalid_rows,
        "duplicate_minutes": [stamp.isoformat() for stamp in duplicates],
        "raw_times": [_minute_iso(stamp) for stamp in times],
        "first_raw_time": _minute_iso(times[0] if times else None),
        "last_raw_time": _minute_iso(times[-1] if times else None),
        "last_confirmed_closed_time": _minute_iso(closed[-1] if closed else None),
        "confirmed_closed_minute_count": len(closed),
        "expected_completed_minute_count": len(expected_closed),
        "missing_completed_minutes": [
            _minute_iso(stamp) for stamp in missing_completed
        ],
        "extra_or_misaligned_minutes": [
            _minute_iso(stamp) for stamp in extra_labels
        ],
        "bar_label": label if trusted else "unknown",
        "bar_closed_confirmed": bool(closed and not open_candidates and trusted),
        "issues": issues,
    }
    body_rows = [
        {
            "datetime": (
                row["datetime"].isoformat()
                if isinstance(row["datetime"], datetime)
                else str(row["datetime"])
            ),
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "amount": row.get("amount"),
        }
        for row in clean_rows
    ]
    return summary, issues, body_rows


def high_consistent(row: dict) -> bool:
    open_price, high, low, close = (
        row.get("open"),
        row.get("high"),
        row.get("low"),
        row.get("close"),
    )
    return (
        high >= max(open_price, close, low)
        and low <= min(open_price, close, high)
    )


def _record_is_verified_completion(record: dict) -> bool:
    return (
        record.get("status") == "complete"
        and record.get("completion_verified") is True
        and contract_is_trusted(record.get("time_contract") or {})
    )


def _canonicalize_cycle_record(
    record: dict,
    *,
    preserve_stored_claims: bool,
) -> dict:
    item = copy.deepcopy(record)
    verified = _record_is_verified_completion(item)
    canonical_kind = (
        MINUTE_SYNC_COMPLETED_KIND if verified else MINUTE_SYNC_ATTEMPT_KIND
    )
    if preserve_stored_claims:
        stored_schema = item.get("schema_version")
        if stored_schema is not None and stored_schema != SCHEMA_VERSION:
            item["stored_schema_version"] = stored_schema
        stored_kind = item.get("kind")
        if stored_kind is not None and stored_kind != canonical_kind:
            item["stored_kind"] = stored_kind
            item["kind_corrected"] = True
        stored_verified = item.get("completion_verified")
        if stored_verified is not None and stored_verified is not verified:
            item["stored_completion_verified"] = stored_verified
        stored_counts = item.get("counts_as_minute_sync_completion")
        if stored_counts is not None and stored_counts is not verified:
            item["stored_counts_as_minute_sync_completion"] = stored_counts
    item["schema_version"] = SCHEMA_VERSION
    item["kind"] = canonical_kind
    item["completion_verified"] = verified
    item["counts_as_minute_sync_completion"] = verified
    return item


def build_cycle_record(
    *,
    source: str,
    symbols: list[str],
    asset_type: str,
    start_time: datetime | None,
    end_time: datetime | None,
    frames: list[pl.DataFrame],
    provider=None,
    operation: str = "live_fetch",
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    duration_ms: float | None = None,
    error: BaseException | None = None,
    retry_of: str | None = None,
    cache_fallback: bool = False,
    merged: bool = False,
) -> dict:
    """Pure normalization used by the capture and offline tests."""
    completed_at = completed_at or cn_now()
    contract = minute_time_contract(provider)
    by_symbol: dict[str, list[dict]] = {symbol: [] for symbol in symbols}
    unscoped_rows = 0
    frame_count = 0
    for frame in frames:
        if not isinstance(frame, pl.DataFrame) or frame.is_empty():
            continue
        frame_count += 1
        for row in frame.to_dicts():
            symbol = row.get("symbol")
            if symbol in by_symbol:
                by_symbol[symbol].append(row)
            else:
                unscoped_rows += 1

    details: dict[str, dict] = {}
    body_data: dict[str, list[dict]] = {}
    all_issues: list[str] = []
    for symbol in symbols:
        summary, issues, rows = _symbol_summary(
            by_symbol[symbol], contract, completed_at
        )
        details[symbol] = summary
        body_data[symbol] = rows or []
        all_issues.extend(f"{symbol}:{issue}" for issue in issues)
    if unscoped_rows:
        all_issues.append("rows_outside_request_scope")

    has_rows = any(item["returned_rows"] for item in details.values())
    all_present = all(item["returned_rows"] > 0 for item in details.values())
    if error is not None:
        status = "partial" if has_rows else "failed"
        all_issues.append(f"fetch_error:{type(error).__name__}")
    elif not has_rows:
        status = "failed"
    elif all_present and not all_issues:
        status = "complete"
    else:
        status = "partial"
    verified = status == "complete" and contract_is_trusted(contract)
    dates = sorted({
        stamp.date().isoformat()
        for item in details.values()
        if isinstance(item["first_raw_time"], str)
        for stamp in [datetime.fromisoformat(item["first_raw_time"])]
    })
    trading_day = dates[0] if len(dates) == 1 else None
    cycle_id = str(uuid.uuid4())
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": (
            MINUTE_SYNC_COMPLETED_KIND if verified else MINUTE_SYNC_ATTEMPT_KIND
        ),
        "event_type": operation,
        "source": source,
        "sync_id": cycle_id,
        "cycle_id": cycle_id,
        "trading_day": trading_day,
        "requested_trading_day": (
            start_time.date().isoformat() if start_time else None
        ),
        "started_at": _iso(started_at),
        "completed_at": _iso(completed_at),
        "completion_clock": "host_receipt",
        "duration_ms": duration_ms,
        "request_scope": {
            "symbols": list(symbols),
            "asset_type": asset_type,
            "freq": "1m",
            "start": _iso(start_time),
            "end": _iso(end_time),
        },
        "frame_count": frame_count,
        "status": status,
        "completion_verified": verified,
        "counts_as_minute_sync_completion": verified,
        "time_contract": contract,
        "symbols": details,
        "issues": sorted(set(all_issues)),
        "error": None if error is None else f"{type(error).__name__}: {error}",
        "flags": {
            "realtime_fetch": operation in {"live_fetch", "live_monitor_fetch"},
            "historical_write": operation == "history_write",
            "cache_fallback": bool(cache_fallback),
            "merged": bool(merged),
            "retry": retry_of is not None,
        },
        "retry_of": retry_of,
        "body": {"data": body_data},
    }
    return record


def append_cycle_record(data_dir: Path | str, record: dict) -> dict:
    """Allocate a monotonic version and append under an inter-process file lock."""
    root = Path(data_dir) / "minute_sync_cycles"
    root.mkdir(parents=True, exist_ok=True)
    journal = root / "cycles.jsonl"
    state_path = root / "state.json"
    lock_path = root / ".lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        _lock(lock)
        try:
            state = (
                json.loads(state_path.read_text(encoding="utf-8"))
                if state_path.exists()
                else {"epoch": uuid.uuid4().hex[:16], "sequence": 0}
            )
            if journal.exists():
                for line in journal.read_text(encoding="utf-8").splitlines():
                    try:
                        previous = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if int(previous.get("cycle_sequence", 0)) > int(state["sequence"]):
                        state = {
                            "epoch": previous.get(
                                "minute_epoch", state["epoch"]
                            ),
                            "sequence": int(previous["cycle_sequence"]),
                        }
            sequence = int(state["sequence"]) + 1
            item = _canonicalize_cycle_record(
                record, preserve_stored_claims=False
            )
            item["cycle_sequence"] = sequence
            item["minute_epoch"] = state["epoch"]
            item["minute_version"] = f"{state['epoch']}:{sequence}"
            line = json.dumps(
                item,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            with journal.open("a", encoding="utf-8") as output:
                output.write(line + "\n")
                output.flush()
                os.fsync(output.fileno())
            temp = state_path.with_suffix(".tmp")
            temp.write_text(
                json.dumps({"epoch": state["epoch"], "sequence": sequence}),
                encoding="utf-8",
            )
            os.replace(temp, state_path)
            return item
        finally:
            _unlock(lock)


def read_cycle_records(
    data_dir: Path | str,
    *,
    trading_day: str | None = None,
    since_sequence: int | None = None,
    limit: int = 100,
) -> dict:
    """Read-only query over append-only records; never creates files or directories."""
    journal = Path(data_dir) / "minute_sync_cycles" / "cycles.jsonl"
    if not journal.exists():
        return {
            "records": [],
            "count": 0,
            "total": 0,
            "verified_completion_count": 0,
            "verified_completion_total": 0,
            "unverified_record_count": 0,
            "legacy_corrected_count": 0,
            "malformed_lines": 0,
            "read_only": True,
        }
    records: list[dict] = []
    malformed = 0
    with journal.open("r", encoding="utf-8") as source:
        for line in source:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            item = _canonicalize_cycle_record(
                item, preserve_stored_claims=True
            )
            if trading_day is not None and item.get("trading_day") != trading_day:
                continue
            if (
                since_sequence is not None
                and int(item.get("cycle_sequence", 0)) < since_sequence
            ):
                continue
            records.append(item)
    total = len(records)
    capped = max(1, min(int(limit), 500))
    page = records[-capped:]
    return {
        "records": page,
        "count": len(page),
        "total": total,
        "verified_completion_count": sum(
            1
            for item in page
            if item["counts_as_minute_sync_completion"] is True
        ),
        "verified_completion_total": sum(
            1
            for item in records
            if item["counts_as_minute_sync_completion"] is True
        ),
        "unverified_record_count": sum(
            1
            for item in page
            if item["counts_as_minute_sync_completion"] is not True
        ),
        "legacy_corrected_count": sum(
            1 for item in page if item.get("kind_corrected") is True
        ),
        "malformed_lines": malformed,
        "read_only": True,
    }


def append_source_observation(
    data_dir: Path | str,
    *,
    event_type: str,
    asset_type: str,
    symbols: Iterable[str],
    status: str,
    clock: Callable[[], datetime] = cn_now,
    sync_id: str | None = None,
    details: dict | None = None,
) -> dict:
    """Record reads and merges separately so they never consume minute versions."""
    root = Path(data_dir) / "minute_sync_cycles"
    root.mkdir(parents=True, exist_ok=True)
    journal = root / "observations.jsonl"
    lock_path = root / ".lock"
    item = {
        "schema_version": 1,
        "kind": "minute_source_observation",
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "sync_id": sync_id,
        "observed_at": _iso(_clock_value(clock)),
        "asset_type": asset_type,
        "symbols": list(dict.fromkeys(symbols)),
        "status": status,
        "counts_as_minute_sync_completion": False,
        "details": copy.deepcopy(details or {}),
    }
    with lock_path.open("a+", encoding="utf-8") as lock:
        _lock(lock)
        try:
            with journal.open("a", encoding="utf-8") as output:
                output.write(
                    json.dumps(
                        item,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                output.flush()
                os.fsync(output.fileno())
            return item
        finally:
            _unlock(lock)


def read_source_observations(data_dir: Path | str, *, limit: int = 100) -> dict:
    journal = Path(data_dir) / "minute_sync_cycles" / "observations.jsonl"
    if not journal.exists():
        return {"observations": [], "count": 0, "read_only": True}
    values = []
    with journal.open("r", encoding="utf-8") as source:
        for line in source:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            stored_counts = item.get("counts_as_minute_sync_completion")
            if stored_counts is not False:
                if stored_counts is not None:
                    item["stored_counts_as_minute_sync_completion"] = stored_counts
                item["counts_as_minute_sync_completion"] = False
                item["counts_corrected"] = True
            values.append(item)
    values = values[-max(1, min(int(limit), 500)):]
    return {"observations": values, "count": len(values), "read_only": True}


def _finish_cycle_capture(
    capture: MinuteCycleCapture | None,
    error: BaseException | None = None,
):
    """Journaling must not replace the minute result or its original exception."""
    if capture is None or capture.finished:
        return None
    try:
        return capture.finish(error=error)
    except Exception:  # noqa: BLE001
        logger.warning("minute cycle record append failed", exc_info=True)
        return None
