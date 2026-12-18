from __future__ import annotations

from datetime import date

from app.jobs import daily_pipeline


def _daily_partition(root, day: date) -> None:
    (root / "kline_daily" / f"date={day.isoformat()}").mkdir(parents=True)


def test_scheduled_financial_sync_skips_without_trading_day_partition(
    monkeypatch, tmp_path
):
    from app.services import financial_sync

    calls = []
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: date(2026, 12, 18))
    monkeypatch.setattr(
        financial_sync.financial_scheduler,
        "trigger_incremental",
        lambda: calls.append("incremental") or {"started": True},
    )

    assert daily_pipeline._run_scheduled_financial_sync() == {
        "started": False,
        "reason": "not_trading_day",
    }
    assert calls == []


def test_scheduled_financial_sync_triggers_incremental_reports(monkeypatch, tmp_path):
    from app.services import financial_sync

    day = date(2026, 12, 18)
    _daily_partition(tmp_path, day)
    calls = []
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: day)

    def trigger_incremental():
        calls.append("incremental")
        return {"started": True}

    monkeypatch.setattr(
        financial_sync.financial_scheduler, "trigger_incremental", trigger_incremental
    )

    assert daily_pipeline._run_scheduled_financial_sync() == {"started": True}
    assert calls == ["incremental"]


def test_scheduled_financial_sync_isolates_trigger_failure(monkeypatch, tmp_path):
    from app.services import financial_sync

    day = date(2026, 12, 18)
    _daily_partition(tmp_path, day)
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: day)

    def trigger_incremental():
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(
        financial_sync.financial_scheduler, "trigger_incremental", trigger_incremental
    )

    assert daily_pipeline._run_scheduled_financial_sync() == {
        "started": False,
        "reason": "error",
    }


def test_financial_sync_job_is_registered_after_market_close():
    class FakeScheduler:
        def __init__(self):
            self.jobs = []

        def add_job(self, func, **kwargs):
            self.jobs.append((func, kwargs))

    scheduler = FakeScheduler()
    daily_pipeline._register_financial_sync_job(scheduler)

    assert len(scheduler.jobs) == 1
    func, options = scheduler.jobs[0]
    assert func is daily_pipeline._run_scheduled_financial_sync
    assert options["id"] == daily_pipeline.FINANCIAL_SYNC_JOB_ID
    assert options["replace_existing"] is True
    fields = {field.name: str(field) for field in options["trigger"].fields}
    assert fields["day_of_week"] == "mon-fri"
    assert fields["hour"] == "16"
    assert fields["minute"] == "0"
    assert str(options["trigger"].timezone) == "Asia/Shanghai"


def test_incremental_sync_fetches_only_latest_report_periods(monkeypatch, tmp_path):
    import polars as pl

    from app.data_providers.capability_set import Cap, CapabilityLimits, CapabilitySet
    from app.services import financial_sync

    symbols = ["600519.SH"]
    fetched = []
    written = {}

    def fetch(table, requested, capset, latest_only=True):
        fetched.append((table, requested, latest_only))
        return pl.DataFrame(
            {
                "symbol": ["600519.SH"],
                "period_end": ["2026-09-30"],
                "net_income": [99.0],
            }
        )

    def write(table, frame, data_dir):
        written[table] = frame
        return len(frame)

    monkeypatch.setattr(financial_sync, "_get_symbols", lambda data_dir: symbols)
    monkeypatch.setattr(financial_sync, "_fetch_table", fetch)
    monkeypatch.setattr(financial_sync, "get_financial_df", lambda data_dir, table: pl.DataFrame())
    monkeypatch.setattr(financial_sync, "_write_table", write)
    monkeypatch.setattr(financial_sync, "_refresh_financials_views", lambda data_dir: None)

    result = financial_sync.sync_latest_report_tables(
        tmp_path,
        CapabilitySet({Cap.FINANCIAL: CapabilityLimits()}),
    )

    assert result == {"metrics": 1, "income": 1, "balance_sheet": 1, "cash_flow": 1}
    assert fetched == [
        ("metrics", symbols, True),
        ("income", symbols, True),
        ("balance_sheet", symbols, True),
        ("cash_flow", symbols, True),
    ]
    assert set(written) == {"metrics", "income", "balance_sheet", "cash_flow"}
    assert "shares" not in fetched
    assert "shares" not in written


def test_incremental_sync_preserves_history_and_skips_empty_writes(monkeypatch, tmp_path):
    import polars as pl

    from app.data_providers.capability_set import Cap, CapabilityLimits, CapabilitySet
    from app.services import financial_sync

    existing = pl.DataFrame(
        {
            "symbol": ["600519.SH"],
            "period_end": ["2026-06-30"],
            "net_income": [90.0],
        }
    )
    latest = pl.DataFrame(
        {
            "symbol": ["600519.SH"],
            "period_end": ["2026-09-30"],
            "net_income": [99.0],
        }
    )
    written = {}

    monkeypatch.setattr(financial_sync, "_get_symbols", lambda data_dir: ["600519.SH"])
    monkeypatch.setattr(
        financial_sync,
        "_fetch_table",
        lambda table, symbols, capset, latest_only=True: (
            latest if table == "income" else pl.DataFrame()
        ),
    )
    monkeypatch.setattr(
        financial_sync,
        "get_financial_df",
        lambda data_dir, table: existing if table == "income" else pl.DataFrame(),
    )
    monkeypatch.setattr(
        financial_sync,
        "_write_table",
        lambda table, frame, data_dir: written.setdefault(table, frame) is frame and len(frame),
    )
    monkeypatch.setattr(financial_sync, "_refresh_financials_views", lambda data_dir: None)

    result = financial_sync.sync_latest_report_tables(
        tmp_path,
        CapabilitySet({Cap.FINANCIAL: CapabilityLimits()}),
    )

    assert result == {"metrics": 0, "income": 2, "balance_sheet": 0, "cash_flow": 0}
    assert set(written) == {"income"}
    assert written["income"].get_column("period_end").to_list() == ["2026-06-30", "2026-09-30"]
