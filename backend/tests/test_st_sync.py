"""ST publication uses plugin history for every selected security."""
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import st_sync
from tests.st_history_fixtures import write_st_events


def source(monkeypatch, root, get):
    monkeypatch.setattr(st_sync.preferences, "get_st_data_provider", lambda: "fake")
    monkeypatch.setattr(st_sync.custom, "provider_has_dataset", lambda name, dataset: dataset == "st_history")
    monkeypatch.setattr(st_sync.custom, "get_provider", lambda name: SimpleNamespace(get_st_history=get))
    path = root / "instruments/instruments.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600001.SH", "600002.SH"], "type": ["stock", "stock"],
                  "name": ["普通快照", "*ST过时快照"]}).write_parquet(path)


def test_current_sync_queries_all_symbols_without_snapshot_shortcuts(tmp_path, monkeypatch):
    calls = []
    events = write_st_events(tmp_path, {"600001.SH": True, "600002.SH": False})
    def get(symbols, start, end, **kwargs):
        calls.append(symbols)
        return events
    source(monkeypatch, tmp_path, get)
    result = st_sync.sync_st_history(tmp_path, current_only=True)
    assert calls == [["600001.SH", "600002.SH"]]
    assert result["symbols_checked"] == 2
    assert result["symbols_unchanged"] == 0


def test_empty_response_does_not_invent_ordinary_state(tmp_path, monkeypatch):
    source(monkeypatch, tmp_path, lambda *args, **kwargs: pl.DataFrame(schema=st_sync.SCHEMA))
    result = st_sync.sync_st_history(tmp_path)
    assert result["events_total"] == 0
    assert not (tmp_path / "financials/st_name_changes/part.parquet").exists()
    assert not st_sync._read_state(tmp_path).get("through_date")


def test_first_history_sync_keeps_opening_events_after_partial_request(tmp_path, monkeypatch):
    events = pl.DataFrame([
        ("600001.SH", "2018-01-02", "2017-12-29", "原名", False, "fake"),
        ("600001.SH", "2025-06-03", "2025-06-02", "ST原名", True, "fake"),
    ], schema=st_sync.SCHEMA, orient="row")
    source(monkeypatch, tmp_path, lambda *args, **kwargs: events)
    st_sync.sync_st_history(tmp_path, start_date=date(2025, 6, 3), end_date=date(2025, 6, 3))
    assert not st_sync._read_state(tmp_path).get("through_date")
    result = st_sync.sync_st_history(tmp_path, end_date=date(2025, 6, 4))
    assert result["incremental"] is False
    assert result["events_total"] == 2
    assert st_sync._read_state(tmp_path)["through_date"] == "2025-06-04"


def test_failure_preserves_table_and_success_watermark(tmp_path, monkeypatch):
    write_st_events(tmp_path, {"600001.SH": True})
    path = tmp_path / "financials/st_name_changes/part.parquet"
    before = path.read_bytes()
    st_sync._write_state(tmp_path, {"through_date": "2026-01-01", "provider": "fake"})
    def fail(*args, **kwargs):
        raise RuntimeError("source unavailable")
    source(monkeypatch, tmp_path, fail)
    with pytest.raises(RuntimeError, match="source unavailable"):
        st_sync.sync_st_history(tmp_path)
    assert path.read_bytes() == before
    assert st_sync._read_state(tmp_path)["through_date"] == "2026-01-01"


def test_publication_journals_recomputation_until_acknowledged(tmp_path, monkeypatch):
    from datetime import date

    events = write_st_events(tmp_path, {"600001.SH": False})
    source(monkeypatch, tmp_path, lambda *args, **kwargs: events.with_columns(pl.lit(True).alias("is_st")))
    result = st_sync.sync_st_history(tmp_path, start_date=date(1990, 1, 1))
    assert result["changed_symbols"] == ["600001.SH"]
    assert st_sync._read_state(tmp_path)["pending_symbols"] == ["600001.SH"]
    st_sync.acknowledge_recomputed(tmp_path, result)
    assert st_sync._read_state(tmp_path)["pending_symbols"] == []


def test_conflicting_events_rejected():
    event = pl.DataFrame({"symbol": ["600001.SH"], "change_date": ["2026-01-01"],
        "announce_date": ["2025-12-31"], "name": ["历史事件"], "is_st": [False], "source": ["fake"]})
    with pytest.raises(ValueError, match="冲突"):
        st_sync._normalized(pl.concat([event, event.with_columns(pl.lit(True).alias("is_st"))]))


def test_incremental_source_uses_watermark_and_preserves_older_history(tmp_path, monkeypatch):
    from datetime import date

    old = write_st_events(tmp_path, {"600001.SH": True, "600002.SH": False})
    calls = []
    source(monkeypatch, tmp_path, lambda *a, **kw: pytest.fail("不得调用全历史入口"))
    st_sync._write_state(tmp_path, {"provider": "fake", "through_date": "2026-12-08"})
    monkeypatch.setattr(st_sync, "cn_today", lambda: date(2026, 12, 9))

    def delta(symbols, start, end, **_kwargs):
        calls.append((symbols, start, end))
        return pl.DataFrame([
            {"symbol": "600001.SH", "change_date": "2026-12-10", "announce_date": "2026-12-09",
             "name": "历史摘帽", "is_st": False, "source": "fake"},
        ], schema=st_sync.SCHEMA)

    monkeypatch.setattr(st_sync.custom, "get_provider", lambda _: SimpleNamespace(get_st_history_incremental=delta))
    result = st_sync.sync_st_history(tmp_path)
    assert calls == [(["600001.SH", "600002.SH"], "2026-12-01", "2026-12-09")]
    merged = pl.read_parquet(tmp_path / "financials/st_name_changes/part.parquet")
    assert merged.height == old.height + 1
    assert result["events_changed"] == 1
    assert result["incremental"] is True
    assert st_sync._read_state(tmp_path)["through_date"] == "2026-12-09"


def test_legacy_full_history_response_does_not_rewrite_outside_incremental_window(tmp_path, monkeypatch):
    from datetime import date

    old = write_st_events(tmp_path, {"600001.SH": True})
    source(monkeypatch, tmp_path, lambda *a, **kw: old.with_columns(pl.lit(False).alias("is_st")))
    monkeypatch.setattr(st_sync, "cn_today", lambda: date(2026, 12, 9))
    st_sync._write_state(tmp_path, {"provider": "fake", "through_date": "2026-12-08"})
    result = st_sync.sync_st_history(tmp_path)
    assert result["events_changed"] == 0
    assert pl.read_parquet(tmp_path / "financials/st_name_changes/part.parquet").equals(old)


def test_current_only_queries_today_without_advancing_history_watermark(tmp_path, monkeypatch):
    from datetime import date

    source(monkeypatch, tmp_path, lambda *a, **kw: pl.DataFrame(schema=st_sync.SCHEMA))
    monkeypatch.setattr(st_sync, "cn_today", lambda: date(2026, 12, 9))
    st_sync._write_state(tmp_path, {"provider": "fake", "through_date": "2026-12-08"})
    result = st_sync.sync_st_history(tmp_path, current_only=True)
    assert result["start_date"] == result["end_date"] == "2026-12-09"
    assert st_sync._read_state(tmp_path)["through_date"] == "2026-12-08"


def test_coverage_upgrade_bootstraps_and_replaces_incomplete_history(tmp_path, monkeypatch):
    from datetime import date

    old = write_st_events(tmp_path, {"600001.SH": True, "600002.SH": False})
    stale = pl.DataFrame({
        "symbol": ["600001.SH"],
        "change_date": [date(2000, 1, 1)],
        "announce_date": [date(2000, 1, 1)],
        "name": ["旧来源误判"],
        "is_st": [True],
        "source": ["test:legacy"],
    })
    pl.concat([old, stale]).write_parquet(
        tmp_path / "financials/st_name_changes/part.parquet",
    )
    source(monkeypatch, tmp_path, lambda *_args, **_kwargs: pytest.fail("升级应走全历史入口"))
    full = pl.DataFrame([
        ("600001.SH", "1991-01-02", "1991-01-02", "普通简称", False, "test:merged"),
        ("600001.SH", "2024-05-06", "2024-05-06", "*ST简称", True, "test:merged"),
        ("600002.SH", "1993-02-03", "1993-02-03", "普通简称", False, "test:merged"),
    ], schema=st_sync.SCHEMA, orient="row")
    calls = []

    def full_history(symbols, start, end, **_kwargs):
        calls.append((symbols, start, end))
        return full

    provider = SimpleNamespace(
        get_st_history=full_history,
        st_history_coverage="merged-v2",
    )
    monkeypatch.setattr(st_sync.custom, "get_provider", lambda _: provider)
    monkeypatch.setattr(st_sync, "cn_today", lambda: date(2026, 12, 9))
    st_sync._write_state(tmp_path, {
        "provider": "fake",
        "through_date": "2026-12-08",
        "coverage_version": "legacy",
    })

    result = st_sync.sync_st_history(tmp_path)

    assert calls == [(["600001.SH", "600002.SH"], "1990-01-01", "2026-12-09")]
    assert result["incremental"] is False
    assert result["events_total"] == 3
    assert result["changed_symbols"] == ["600001.SH", "600002.SH"]
    merged = pl.read_parquet(tmp_path / "financials/st_name_changes/part.parquet")
    assert merged["change_date"].to_list() == ["1991-01-02", "2024-05-06", "1993-02-03"]
    state = st_sync._read_state(tmp_path)
    assert state["coverage_version"] == "merged-v2"
    assert state["through_date"] == "2026-12-09"
