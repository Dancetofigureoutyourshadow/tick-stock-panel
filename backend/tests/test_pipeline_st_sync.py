from types import SimpleNamespace

import pytest

from app.jobs import daily_pipeline


def test_manual_st_sync_recomputes_changed_symbols_before_ack(tmp_path, monkeypatch):
    from app.services import st_sync

    enriched = tmp_path / "kline_daily_enriched/date=2026-12-08"
    enriched.mkdir(parents=True)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    result = {"changed_symbols": ["600001.SH"], "events_changed": 1,
              "symbols_unchanged": 0, "unsupported_symbols": []}
    events = []

    monkeypatch.setattr(st_sync, "sync_st_history", lambda *args, **kwargs: result)
    monkeypatch.setattr(st_sync, "acknowledge_recomputed", lambda *args: events.append("ack"))
    monkeypatch.setattr(
        daily_pipeline, "run_pipeline",
        lambda **kwargs: events.append(("compute", kwargs["symbols"], kwargs["data_dir"])) or 1,
    )
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *args: None)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *args: None)

    output = daily_pipeline.run_st_sync(
        repo, on_progress=lambda stage, pct, message, **kwargs: events.append(stage)
    )

    assert output == {"st_sync": result, "enriched_days": 1}
    assert ("compute", ["600001.SH"], tmp_path) in events
    assert events.index(("compute", ["600001.SH"], tmp_path)) < events.index("ack")


def test_manual_st_sync_does_not_ack_when_recomputation_writes_nothing(tmp_path, monkeypatch):
    from app.services import st_sync

    (tmp_path / "kline_daily_enriched/date=2026-12-08").mkdir(parents=True)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    result = {"changed_symbols": ["600001.SH"], "events_changed": 1,
              "symbols_unchanged": 0, "unsupported_symbols": []}
    acknowledged = []

    monkeypatch.setattr(st_sync, "sync_st_history", lambda *args, **kwargs: result)
    monkeypatch.setattr(st_sync, "acknowledge_recomputed", lambda *args: acknowledged.append(True))
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kwargs: 0)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *args: None)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *args: None)

    daily_pipeline.run_st_sync(repo)

    assert acknowledged == []


def test_default_manual_st_sync_uses_success_watermark(tmp_path, monkeypatch):
    from app.services import st_sync

    calls = []
    def sync(*args, **kwargs):
        calls.append((args, kwargs))
        return {"changed_symbols": [], "events_changed": 0, "unsupported_symbols": []}

    monkeypatch.setattr(st_sync, "sync_st_history", sync)
    daily_pipeline.run_st_sync(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    assert calls[0][0] == (tmp_path, None, None)
    assert calls[0][1].get("current_only", False) is False


@pytest.mark.parametrize("repair", [False, True])
def test_daily_and_price_repair_keep_st_incremental(tmp_path, monkeypatch, repair):
    from datetime import date

    from app.data_providers import custom
    from app.services import preferences, st_sync

    today = date(2026, 12, 9)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: today)
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [])
    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_and_persist_daily_batch", lambda *a, **kw: 0)
    monkeypatch.setattr(preferences, "load", lambda: {"pipeline_pull_a_share": False})
    monkeypatch.setattr(st_sync, "resolve_symbols", lambda *_: ["600001.SH"])
    monkeypatch.setattr(custom, "provider_has_dataset", lambda _source, ds: ds == "st_history")
    class ReachedStError(Exception):
        pass

    def sync(*args, **kwargs):
        assert args == (tmp_path,)
        assert kwargs["end_date"] == today
        assert kwargs.get("start_date") is None
        raise ReachedStError

    monkeypatch.setattr(st_sync, "sync_st_history", sync)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), latest_daily_date=lambda: today)
    with pytest.raises(ReachedStError):
        daily_pipeline.run_now(repo, SimpleNamespace(has=lambda _: False),
                               override_start_date=date(2000, 1, 1) if repair else None)
