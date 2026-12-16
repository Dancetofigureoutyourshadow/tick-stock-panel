from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.api.kline import get_minute_sync_cycles
from app.data_providers.base import ProviderRequestError
from app.data_providers.minute_normalizer import _normalize_minute
from app.services import kline_sync, minute_cycle_records
from app.services.minute_cycle_records import (
    MinuteCycleCapture,
    append_cycle_record,
    read_cycle_records,
)

START_CONTRACT = {
    "schema_version": 1,
    "period": "1m",
    "bar_label": "start",
    "bar_closed_proven": True,
    "closure_basis": "fixture: explicit interval [label,label+1m)",
    "sessions": [["09:30", "11:29"], ["13:00", "14:59"]],
    "source_lunch_mapping_proven": True,
}
END_CONTRACT = {
    **START_CONTRACT,
    "bar_label": "end",
    "closure_basis": "fixture: explicit completed-end labels",
    "sessions": [["09:31", "11:30"], ["13:01", "15:00"]],
}


def _frame(symbol: str, first: str, last: str) -> pl.DataFrame:
    stamp = datetime.fromisoformat(first)
    end = datetime.fromisoformat(last)
    rows = []
    while stamp <= end:
        rows.append({
            "symbol": symbol,
            "datetime": stamp,
            "open": 10.0,
            "high": 10.2,
            "low": 9.8,
            "close": 10.1,
            "volume": 100.0,
            "amount": 1010.0,
        })
        stamp += timedelta(minutes=1)
    return pl.DataFrame(rows)


class KnownProvider:
    def __init__(self, contract=END_CONTRACT, calls=None):
        self.contract = contract
        self.calls = calls if calls is not None else []

    def minute_time_contract(self):
        return dict(self.contract)

    def get_minute(self, symbols, start_time=None, end_time=None, **kwargs):
        self.calls.append((list(symbols), start_time, end_time))
        time.sleep(0.12)
        parts = [
            _frame(symbol, "2026-12-16 09:31", "2026-12-16 09:46")
            for symbol in symbols
        ]
        return pl.concat(parts)


class PartialStreamProvider(KnownProvider):
    def iter_minute(self, symbols, **kwargs):
        self.calls.append((list(symbols), kwargs.get("start_time"), kwargs.get("end_time")))
        yield _frame(symbols[0], "2026-12-16 09:31", "2026-12-16 09:45")
        raise ProviderRequestError("fixture_source_interrupted")


def _capture(tmp_path, times, provider=None, symbols=None, operation="live_fetch"):
    clock_values = iter(times)
    return MinuteCycleCapture(
        tmp_path,
        source="fixture_minute",
        symbols=symbols or ["000001.SZ"],
        asset_type="stock",
        start_time=datetime(2026, 12, 16, 9, 25),
        end_time=datetime(2026, 12, 16, 9, 47),
        provider=provider,
        operation=operation,
        clock=lambda: next(clock_values),
    )


def _append(tmp_path, frame, *, provider, at, symbols=None, error=None):
    capture = _capture(
        tmp_path,
        [at - timedelta(seconds=1), at],
        provider=provider,
        symbols=symbols,
    )
    capture.observe(frame)
    return capture.finish(error=error)


def test_unknown_source_contract_stays_an_unverified_attempt(tmp_path):
    raw = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 11:29")
    extra = _frame("000001.SZ", "2026-12-16 13:00", "2026-12-16 13:00")
    frame = pl.concat([raw, extra])
    record = _append(
        tmp_path,
        frame,
        provider=None,
        at=datetime(2026, 12, 16, 13, 1),
    )

    assert record["status"] == "partial"
    assert record["completion_verified"] is False
    assert record["kind"] == "minute_sync_attempt"
    assert record["counts_as_minute_sync_completion"] is False
    assert record["time_contract"]["bar_label"] == "unknown"
    summary = record["symbols"]["000001.SZ"]
    assert summary["first_raw_time"] == "2026-12-16T09:31:00"
    assert summary["last_raw_time"] == "2026-12-16T13:00:00"
    assert summary["last_confirmed_closed_time"] is None
    assert "time_semantics_unverified" in summary["issues"]


def test_two_adjacent_independent_cycles_are_verified_and_advance(tmp_path):
    first = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45")
    second = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:46")

    one = _append(
        tmp_path,
        first,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 45, 23),
    )
    two = _append(
        tmp_path,
        second,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )

    assert one["kind"] == "minute_sync_completed"
    assert one["completion_verified"] is True
    assert two["completion_verified"] is True
    assert one["sync_id"] != two["sync_id"]
    assert two["cycle_sequence"] == one["cycle_sequence"] + 1
    assert one["symbols"]["000001.SZ"]["confirmed_closed_minute_count"] == 15
    assert two["symbols"]["000001.SZ"]["confirmed_closed_minute_count"] == 16
    assert two["symbols"]["000001.SZ"]["last_confirmed_closed_time"] == "2026-12-16T09:46:00"


@pytest.mark.parametrize("mutation,issue", [
    (lambda frame: pl.concat([frame, frame.tail(1)]), "duplicate_minute"),
    (lambda frame: frame.reverse(), "out_of_order_minutes"),
    (
        lambda frame: frame.with_columns(
            pl.when(pl.int_range(pl.len()) == 0)
            .then(0.0)
            .otherwise(pl.col("open"))
            .alias("open")
        ),
        "invalid_price_volume_or_amount",
    ),
    (
        lambda frame: frame.with_columns(
            pl.when(pl.int_range(pl.len()) == 0)
            .then(None)
            .otherwise(pl.col("amount"))
            .alias("amount")
        ),
        "invalid_price_volume_or_amount",
    ),
])
def test_invalid_rows_cannot_pass(tmp_path, mutation, issue):
    frame = mutation(_frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45"))
    record = _append(
        tmp_path,
        frame,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )

    assert record["status"] == "partial"
    assert record["completion_verified"] is False
    assert issue in record["symbols"]["000001.SZ"]["issues"]


def test_lunch_mismatch_and_unfinished_bar_are_rejected_without_relabeling(tmp_path):
    morning = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 11:29")
    afternoon = _frame("000001.SZ", "2026-12-16 13:00", "2026-12-16 13:02")
    record = _append(
        tmp_path,
        pl.concat([morning, afternoon]),
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 13, 2, 5),
    )

    assert record["completion_verified"] is False
    summary = record["symbols"]["000001.SZ"]
    assert "2026-12-16T11:30:00" in summary["missing_completed_minutes"]
    assert "2026-12-16T13:00:00" in summary["extra_or_misaligned_minutes"]
    assert summary["last_confirmed_closed_time"] != "2026-12-16T11:30:00"


def test_failed_cycle_consumes_version_and_retry_is_distinct(tmp_path):
    at = datetime(2026, 12, 16, 9, 46, 23)
    failed = _append(
        tmp_path,
        pl.DataFrame(),
        provider=KnownProvider(),
        at=at,
        error=RuntimeError("upstream"),
    )
    retried = _append(
        tmp_path,
        _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:46"),
        provider=KnownProvider(),
        at=at + timedelta(seconds=1),
    )

    assert failed["status"] == "failed"
    assert retried["cycle_sequence"] == failed["cycle_sequence"] + 1
    assert failed["sync_id"] != retried["sync_id"]


def test_legacy_unverified_completion_is_corrected_only_on_read(tmp_path):
    frame = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45")
    record = _append(
        tmp_path,
        frame,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )
    journal = tmp_path / "minute_sync_cycles/cycles.jsonl"
    legacy = json.loads(journal.read_text(encoding="utf-8").splitlines()[0])
    legacy.update({
        "schema_version": 1,
        "kind": "minute_sync_completed",
        "completion_verified": True,
        "counts_as_minute_sync_completion": True,
        "time_contract": {
            **deepcopy(record["time_contract"]),
            "bar_label": "unknown",
            "bar_closed_proven": False,
        },
    })
    journal.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    before = journal.read_bytes()

    queried = read_cycle_records(tmp_path)
    item = queried["records"][0]

    assert item["kind"] == "minute_sync_attempt"
    assert item["completion_verified"] is False
    assert item["stored_kind"] == "minute_sync_completed"
    assert item["stored_completion_verified"] is True
    assert journal.read_bytes() == before


def test_source_observation_never_consumes_minute_version(tmp_path):
    frame = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45")
    first = _append(
        tmp_path,
        frame,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )
    observation = minute_cycle_records.append_source_observation(
        tmp_path,
        event_type="cache_fallback",
        asset_type="mixed",
        symbols=["000001.SZ"],
        status="truncated_cache",
        sync_id=first["sync_id"],
    )
    second = _append(
        tmp_path,
        frame,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 24),
    )

    assert observation["counts_as_minute_sync_completion"] is False
    assert second["cycle_sequence"] == first["cycle_sequence"] + 1
    observations = minute_cycle_records.read_source_observations(tmp_path)
    assert observations["observations"][0]["event_type"] == "cache_fallback"


def test_concurrent_append_has_unique_contiguous_versions(tmp_path):
    frame = _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45")
    base = _append(
        tmp_path,
        frame,
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )
    barrier = threading.Barrier(10)

    def append(index):
        item = {
            key: value
            for key, value in base.items()
            if key not in {
                "cycle_sequence",
                "minute_epoch",
                "minute_version",
                "sync_id",
                "cycle_id",
            }
        }
        item["sync_id"] = item["cycle_id"] = f"concurrent-{index}"
        barrier.wait()
        return append_cycle_record(tmp_path, item)

    with ThreadPoolExecutor(max_workers=10) as pool:
        records = list(pool.map(append, range(10)))

    assert sorted(item["cycle_sequence"] for item in records) == list(range(2, 12))
    assert len(read_cycle_records(tmp_path)["records"]) == 11


def test_readonly_query_does_not_create_state_and_api_is_read_only(tmp_path):
    missing = tmp_path / "never_created"
    assert read_cycle_records(missing)["records"] == []
    assert not missing.exists()

    _append(
        tmp_path,
        _frame("000001.SZ", "2026-12-16 09:31", "2026-12-16 09:45"),
        provider=KnownProvider(),
        at=datetime(2026, 12, 16, 9, 46, 23),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                repo=SimpleNamespace(
                    store=SimpleNamespace(data_dir=tmp_path)
                )
            )
        )
    )

    response = get_minute_sync_cycles(
        request,
        trading_day="2026-12-16",
        since_sequence=None,
        limit=100,
    )

    assert response["read_only"] is True
    assert response["count"] == 1
    assert response["verified_completion_count"] == 0
    assert response["unverified_record_count"] == 1
    assert response["observation_count"] == 0


def test_eltdx_normalizer_refuses_unproven_clock_shift_but_keeps_raw_labels():
    utc_like = pl.DataFrame({
        "symbol": ["000001.SZ"],
        "datetime": [datetime(2026, 12, 16, 1, 31)],
        "open": [10.0],
        "high": [10.2],
        "low": [9.8],
        "close": [10.1],
        "volume": [100.0],
        "amount": [1010.0],
    })
    with pytest.raises(ValueError, match="未经证实"):
        _normalize_minute(
            utc_like,
            source="eltdx_minute",
            allow_clock_shift=False,
        )
    legacy = _normalize_minute(utc_like, source="legacy_provider")
    assert legacy["datetime"].to_list() == [datetime(2026, 12, 16, 9, 31)]

    lunch = pl.DataFrame({
        "symbol": ["510300.SH", "510300.SH"],
        "datetime": [
            datetime(2026, 12, 16, 11, 30),
            datetime(2026, 12, 16, 13, 0),
        ],
        "open": [10.0, 10.0],
        "high": [10.2, 10.2],
        "low": [9.8, 9.8],
        "close": [10.1, 10.1],
        "volume": [100.0, 100.0],
        "amount": [1010.0, 1010.0],
    })
    unchanged = _normalize_minute(
        lunch,
        source="eltdx_minute",
        allow_clock_shift=False,
    )
    assert unchanged["datetime"].to_list() == [
        datetime(2026, 12, 16, 11, 30),
        datetime(2026, 12, 16, 13, 0),
    ]


def test_sync_minute_batch_records_verified_cycle(tmp_path, monkeypatch):
    provider = KnownProvider()
    monkeypatch.setattr(
        kline_sync,
        "_selected_minute_provider_name",
        lambda: "fixture_minute",
    )
    monkeypatch.setattr(
        kline_sync,
        "_resolve_minute_provider",
        lambda name: (provider, False, None),
    )
    times = iter([
        datetime(2026, 12, 16, 9, 46, 22),
        datetime(2026, 12, 16, 9, 46, 23),
    ])
    capture = MinuteCycleCapture(
        tmp_path,
        source="fixture_minute",
        symbols=["000001.SZ"],
        asset_type="stock",
        start_time=datetime(2026, 12, 16, 9, 25),
        end_time=datetime(2026, 12, 16, 9, 47),
        provider=provider,
        clock=lambda: next(times),
    )

    frame = kline_sync.sync_minute_batch(
        ["000001.SZ"],
        start_time=datetime(2026, 12, 16, 9, 25),
        end_time=datetime(2026, 12, 16, 9, 47),
        cycle_capture=capture,
    )
    record = capture.finish()

    assert frame.height == 16
    assert record["completion_verified"] is True
    assert record["status"] == "complete"


def test_streaming_failure_records_partial_but_never_completion(tmp_path, monkeypatch):
    provider = PartialStreamProvider()
    monkeypatch.setattr(
        kline_sync,
        "_selected_minute_provider_name",
        lambda: "fixture_minute",
    )
    monkeypatch.setattr(
        kline_sync,
        "_resolve_minute_provider",
        lambda name: (provider, False, None),
    )
    times = iter([
        datetime(2026, 12, 16, 9, 46, 22),
        datetime(2026, 12, 16, 9, 46, 23),
    ])
    capture = MinuteCycleCapture(
        tmp_path,
        source="fixture_minute",
        symbols=["000001.SZ", "510300.SH"],
        asset_type="stock",
        start_time=datetime(2026, 12, 16, 9, 25),
        end_time=datetime(2026, 12, 16, 9, 47),
        provider=provider,
        clock=lambda: next(times),
    )

    with pytest.raises(ProviderRequestError, match="fixture_source_interrupted"):
        kline_sync.sync_minute_batch(
            ["000001.SZ", "510300.SH"],
            start_time=datetime(2026, 12, 16, 9, 25),
            end_time=datetime(2026, 12, 16, 9, 47),
            on_segment=lambda frame: None,
            cycle_capture=capture,
        )
    record = capture.finish(
        error=ProviderRequestError("fixture_source_interrupted")
    )

    assert record["status"] == "partial"
    assert record["completion_verified"] is False
    assert record["symbols"]["000001.SZ"]["returned_rows"] == 15
    assert record["symbols"]["510300.SH"]["returned_rows"] == 0


def test_shared_pull_records_one_real_cycle(tmp_path, monkeypatch):
    from app.services import minute_adjust, minute_shared_pull

    calls = []
    provider = KnownProvider(calls=calls)
    stamp = kline_sync.MinuteSourceStamp(tmp_path, "fixture_minute", b"fixture")
    monkeypatch.setattr(kline_sync, "minute_source_stamp", lambda: stamp)
    monkeypatch.setattr(
        kline_sync,
        "_resolve_minute_provider",
        lambda name: (provider, False, None),
    )
    monkeypatch.setattr(minute_adjust, "minute_basis_is_raw", lambda root: True)
    monkeypatch.setattr(
        minute_cycle_records,
        "cn_now",
        lambda: datetime(2026, 12, 16, 9, 46, 23),
    )

    class Repo:
        store = SimpleNamespace(data_dir=tmp_path)
        _write_lock = threading.RLock()

    frame = minute_shared_pull.pull(
        Repo(),
        ["000001.SZ", "510300.SH"],
        asset_type="stock",
        start=datetime(2026, 12, 16, 9, 25),
        end=datetime(2026, 12, 16, 9, 47),
        batch_size=10,
        rpm=10,
        raw_basis=True,
        on_updated=lambda kind: None,
    )

    assert frame.height == 32
    record = read_cycle_records(tmp_path)["records"][0]
    assert record["event_type"] == "live_fetch"
    assert record["completion_verified"] is True
    assert record["flags"]["realtime_fetch"] is True


def test_history_write_records_separate_operation(tmp_path, monkeypatch):
    from app.services import minute_adjust

    provider = KnownProvider()
    stamp = kline_sync.MinuteSourceStamp(tmp_path, "fixture_minute", b"fixture")
    monkeypatch.setattr(kline_sync, "minute_source_stamp", lambda: stamp)
    monkeypatch.setattr(
        kline_sync,
        "_resolve_minute_provider",
        lambda name: (provider, False, None),
    )
    monkeypatch.setattr(
        kline_sync,
        "resolve_limit",
        lambda *args, **kwargs: SimpleNamespace(batch=10, rpm=10),
    )
    monkeypatch.setattr(
        kline_sync,
        "_cleanup_null_datetime_minute",
        lambda repo: None,
    )
    monkeypatch.setattr(
        kline_sync,
        "_migrate_symbol_to_date_partition",
        lambda repo, table=None: None,
    )
    monkeypatch.setattr(minute_adjust, "minute_basis_is_raw", lambda root: True)
    monkeypatch.setattr(
        kline_sync.preferences,
        "get_minute_sync_segment_days",
        lambda: 20,
    )
    monkeypatch.setattr(
        minute_cycle_records,
        "cn_now",
        lambda: datetime(2026, 12, 16, 9, 46, 23),
    )

    class Repo:
        store = SimpleNamespace(data_dir=tmp_path)
        _write_lock = threading.RLock()

        @staticmethod
        def refresh_view(*args, **kwargs):
            return None

    written = kline_sync.sync_and_persist_minute(
        ["000001.SZ"],
        Repo(),
        SimpleNamespace(),
        asset_type="stock",
        date_range=(
            datetime(2026, 12, 16).date(),
            datetime(2026, 12, 16).date(),
        ),
        expected_source=stamp,
    )
    record = read_cycle_records(tmp_path)["records"][0]

    assert written == 16
    assert record["event_type"] == "history_write"
    assert record["completion_verified"] is True
    assert record["flags"] == {
        "realtime_fetch": False,
        "historical_write": True,
        "cache_fallback": False,
        "merged": False,
        "retry": False,
    }
