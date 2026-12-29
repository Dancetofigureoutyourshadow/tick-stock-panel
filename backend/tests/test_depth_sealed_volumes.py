"""封单量含小数手(科创板零股)时的类型一致性与连板梯队回归。"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl

from app.api import screener as screener_api
from app.services.depth_service import DepthService
from app.services.screener import ScreenerService

_AS_OF = date(2026, 12, 29)


def _enriched_snapshot() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH", "688981.SH"],
        "name": ["主板示例", "科创示例"],
        "close": [11.0, 50.0],
        "change_pct": [0.1, 0.2],
        "consecutive_limit_ups": [1, 1],
        "consecutive_limit_downs": [0, 0],
        "signal_broken_limit_up": [False, False],
    })


def _stub_enriched(monkeypatch, snapshot: pl.DataFrame) -> None:
    monkeypatch.setattr(
        ScreenerService, "_load_enriched_for_date", lambda self, day: snapshot
    )
    monkeypatch.setattr(
        ScreenerService, "load_prior_consecutive", lambda self, day, column: pl.DataFrame()
    )


def test_limit_ladder_handles_mixed_int_and_fractional_sealed_volumes(tmp_path, monkeypatch):
    _stub_enriched(monkeypatch, _enriched_snapshot())

    class _Depth:
        def get_sealed_map(self, _as_of, is_down=False):
            # 首只整数手、后续科创板零股为小数手;
            # Polars 按首值推断 Int64 后会因 float 抛 TypeError。
            return {
                "600000.SH": {"sealed": True, "vol": 100},
                "688981.SH": {"sealed": True, "vol": 2.5},
            }

        def is_sealed_ready(self, _as_of):
            return True

        def get_sealed_age(self, _as_of):
            return 1.0

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(repo=repo, depth_service=_Depth()),
        ),
    )

    payload = screener_api.limit_ladder(
        request, as_of=_AS_OF, direction="up", ext_columns=None,
    )

    stocks = {
        stock["symbol"]: stock
        for tier in payload["tiers"]
        for stock in tier["stocks"]
    }
    assert payload["counts"]["up"] == 2
    assert stocks["600000.SH"]["sealed_status"] == "real"
    assert stocks["600000.SH"]["sealed_vol"] == 100
    assert stocks["688981.SH"]["sealed_status"] == "real"
    assert stocks["688981.SH"]["sealed_vol"] == 2.5


def test_seal_locked_normalizes_and_persists_fractional_lots(tmp_path, monkeypatch):
    svc = DepthService()
    svc.set_repo(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    svc._seal_locked(
        {
            "600000.SH": {"bid_volumes": [100], "ask_volumes": [0], "timestamp": 1000},
            "688981.SH": {"bid_volumes": [2.5], "ask_volumes": [0], "timestamp": 1000},
        },
        syms_up=["600000.SH", "688981.SH"],
        syms_down=[],
        enriched_date=_AS_OF,
        persist=True,
    )

    sealed = svc.get_sealed_map(_AS_OF, is_down=False)
    assert sealed["600000.SH"]["vol"] == 100
    assert sealed["688981.SH"]["vol"] == 2.5
    assert all(isinstance(info["vol"], float) for info in sealed.values())

    persisted = pl.read_parquet(
        tmp_path / "depth5" / f"date={_AS_OF.isoformat()}" / "part.parquet"
    )
    assert persisted.schema["bid1_vol"] == pl.Float64
    assert persisted.schema["ask1_vol"] == pl.Float64
    values = dict(zip(persisted["symbol"].to_list(), persisted["bid1_vol"].to_list(), strict=True))
    assert values == {"600000.SH": 100.0, "688981.SH": 2.5}

    _stub_enriched(monkeypatch, _enriched_snapshot())
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(repo=repo, depth_service=svc),
        ),
    )
    payload = screener_api.limit_ladder(
        request, as_of=_AS_OF, direction="up", ext_columns=None,
    )
    stocks = {
        stock["symbol"]: stock
        for tier in payload["tiers"]
        for stock in tier["stocks"]
    }
    assert stocks["600000.SH"]["sealed_vol"] == 100
    assert stocks["688981.SH"]["sealed_vol"] == 2.5
