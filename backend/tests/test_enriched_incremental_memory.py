from datetime import date, timedelta

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from app.enriched_generation import get_enriched_generation
from app.indicators import pipeline
from app.services import preferences


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "get_enriched_batch_size", lambda: 2)
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})
    monkeypatch.setattr(pipeline, "_adaptive_sym_batch", lambda default, rows: 2)
    symbols = [f"{600000 + i}.SH" for i in range(5)]
    rows = []
    for day in range(12):
        for i, symbol in enumerate(symbols):
            close = 10.0 + i + day * 0.1
            rows.append({
                "symbol": symbol, "date": date(2026, 8, 1) + timedelta(days=day),
                "open": close, "high": close + 0.1, "low": close - 0.1,
                "close": close, "volume": 0.0 if i == 4 else 1000.0 + day,
                "amount": 0.0 if i == 4 else 10000.0, "quote_ts": 0,
            })
    raw = pl.DataFrame(rows)
    for frame in raw.partition_by("date"):
        out = tmp_path / "kline_daily" / f"date={frame['date'][0]}" / "part.parquet"
        out.parent.mkdir(parents=True)
        frame.write_parquet(out)
    instruments = pl.DataFrame({
        "symbol": symbols, "name": ["stock"] * 5, "float_shares": [1000000.0] * 5,
    })
    factors = pl.DataFrame({
        "symbol": symbols[:3], "trade_date": [date(2026, 8, 8)] * 3, "ex_factor": [1.1] * 3,
    })
    shares = pl.DataFrame({
        "symbol": symbols[:2], "period_end": [date(2026, 6, 30)] * 2,
        "announce_date": [date(2026, 8, 5)] * 2, "float_shares": [800000.0] * 2,
    })
    for name, frame in (("instruments/all.parquet", instruments), ("adj_factor/all.parquet", factors),
                        ("financials/shares/part.parquet", shares)):
        out = tmp_path / name
        out.parent.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(out)
    return raw, instruments, factors, shares


@pytest.mark.parametrize("adjustment_only", [False, True])
def test_incremental_batches_preserve_values_and_generation(sample, tmp_path, monkeypatch, adjustment_only):
    raw, instruments, factors, shares = sample
    expected = pipeline._select_storage_cols(pipeline.compute_enriched(
        raw, instruments=instruments, factors=factors, historical_shares=shares,
    )).sort("symbol", "date")
    if adjustment_only:
        for frame in raw.partition_by("date"):
            out = tmp_path / "kline_daily_enriched" / f"date={frame['date'][0]}" / "part.parquet"
            out.parent.mkdir(parents=True)
            frame.write_parquet(out)
    original_compute = pipeline.compute_enriched

    def bounded_compute(frame, **kwargs):
        assert frame["symbol"].n_unique() <= 2, "incremental wide compute must be batched"
        return original_compute(frame, **kwargs)

    monkeypatch.setattr(pipeline, "compute_enriched", bounded_compute)
    generation = get_enriched_generation(tmp_path)
    symbols = raw["symbol"].unique().to_list() if adjustment_only else None
    written = pipeline.run_pipeline(tmp_path, symbols=symbols, new_dates_only=True)
    actual = pl.read_parquet(str(tmp_path / "kline_daily_enriched/**/*.parquet"))
    if adjustment_only:
        actual = actual.select(expected.columns)
    assert written > 0
    assert_frame_equal(actual.sort("symbol", "date"), expected, check_exact=True)
    assert get_enriched_generation(tmp_path) != generation


def test_failed_compute_batch_publishes_no_partial_new_dates(sample, tmp_path, monkeypatch):
    original_compute = pipeline.compute_enriched
    calls = 0

    def fail_second(frame, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("batch failed")
        return original_compute(frame, **kwargs)

    monkeypatch.setattr(pipeline, "compute_enriched", fail_second)
    generation = get_enriched_generation(tmp_path)
    with pytest.raises(RuntimeError, match="batch failed"):
        pipeline.run_pipeline(tmp_path, new_dates_only=True)
    assert not list((tmp_path / "kline_daily_enriched").rglob("*.parquet"))
    assert get_enriched_generation(tmp_path) == generation


def test_backfill_long_streaks_across_holiday_and_suspension(tmp_path, monkeypatch):
    from app.services.etf_sync import trading_dates
    from tests.st_history_fixtures import write_st_events

    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})
    symbols = ["600001.SH", "600002.SH"]
    write_st_events(tmp_path, dict.fromkeys(symbols, False))
    (tmp_path / "instruments").mkdir()
    pl.DataFrame({"symbol": symbols}).write_parquet(tmp_path / "instruments/all.parquet")
    days = list(trading_dates(date(2024, 6, 1), date(2024, 10, 10)))[-73:]
    ticks = [1000, 100000]
    for index, day in enumerate(days):
        rows = []
        for side, symbol in enumerate(symbols):
            if side == 1 and index == 68:
                continue
            if index:
                ticks[side] = (ticks[side] * (110 if side == 0 else 90) + 50) // 100
            price = ticks[side] / 100
            rows.append((symbol, day, price, price, price, price, 1000.0, 1000.0 * price))
        frame = pl.DataFrame(rows, schema=["symbol", "date", "open", "high", "low", "close", "volume", "amount"], orient="row")
        folder = tmp_path / "kline_daily" / f"date={day}"
        folder.mkdir(parents=True)
        frame.write_parquet(folder / "part.parquet")
    enriched = tmp_path / "kline_daily_enriched"
    pipeline.run_pipeline(tmp_path, new_dates_only=True)
    missing = [days[69], days[70], days[72]]
    for day in missing:
        (enriched / f"date={day}").rename(tmp_path / f"original-{day}")
    assert pipeline.run_pipeline(tmp_path, new_dates_only=True) == 6
    for day in missing:
        actual = pl.read_parquet(enriched / f"date={day}/part.parquet")
        assert actual["consecutive_limit_ups"].to_list() == [days.index(day), 0]
        assert actual["consecutive_limit_downs"].to_list() == [0, days.index(day) - 1]


@pytest.mark.parametrize(("close", "suspended", "expected"), [(11.0, False, 70), (10.0, False, 0), (11.0, True, 70)])
def test_incremental_uses_enriched_seed_when_raw_history_is_trimmed(tmp_path, monkeypatch, close, suspended, expected):
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})
    symbol = "600001.SH"
    prior, day = date(2026, 9, 29 if suspended else 30), date(2026, 10, 8)
    (tmp_path / "instruments").mkdir()
    pl.DataFrame({"symbol": [symbol]}).write_parquet(tmp_path / "instruments/all.parquet")
    (tmp_path / "adj_factor").mkdir()
    pl.DataFrame({"symbol": [symbol], "trade_date": [day], "ex_factor": [2.0]}).write_parquet(
        tmp_path / "adj_factor/all.parquet",
    )
    for folder, trade_day, price in [("kline_daily_enriched", prior, 10.0), ("kline_daily", day, close)]:
        part = tmp_path / folder / f"date={trade_day}"
        part.mkdir(parents=True)
        row = pl.DataFrame({"symbol": [symbol], "date": [trade_day], "volume": [100.0], "amount": [1000.0],
                            "open": [price], "high": [price], "low": [price], "close": [price]})
        if trade_day == prior:
            row = row.with_columns(
                pl.lit(20.0).alias("raw_close"),
                pl.lit(69, dtype=pl.Int64).alias("consecutive_limit_ups"),
                pl.lit(0, dtype=pl.Int64).alias("consecutive_limit_downs"),
            )
            if suspended:
                gap = part.parent / "date=2026-09-30"
                gap.mkdir()
                row.with_columns(
                    pl.lit("600002.SH").alias("symbol"), pl.lit(date(2026, 9, 30)).alias("date"),
                ).write_parquet(gap / "part.parquet")
        row.write_parquet(part / "part.parquet")
    assert pipeline.run_pipeline(tmp_path, new_dates_only=True) == 1
    output = pl.read_parquet(tmp_path / f"kline_daily_enriched/date={day}/part.parquet")
    assert output["consecutive_limit_ups"].item() == expected
    assert output["raw_close"].item() == close
