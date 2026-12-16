"""valuation_sync 每日估值增量单测 (假 client, 不触网)。

覆盖: 正常写入(值与 schema) / 同日晚间重复写入幂等 / 配置缺失软跳过 /
未配 Key 软跳过 / 快照为空软跳过 / 接口异常软跳过。
"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest
from app.services import valuation_sync
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField


class FakeClient:
    def __init__(self, priorities, valuations):
        self._prices = priorities
        self._vals = valuations

    def snapshot_all(self):
        return ([{"thscode": c} for c in self._prices], 0)

    def valuations_snapshot(self, thscodes):
        wanted = set(thscodes)
        return [r for r in self._vals if r["thscode"] in wanted]


class BoomClient:
    def snapshot_all(self):
        raise RuntimeError("接口炸了")


def _make_config(tmp_path):
    ExtConfigStore(tmp_path).create(
        ExtConfig(
            id="valuation_hist",
            label="估值序列",
            mode="timeseries",
            fields=[
                ExtField("pb_mrq", "float", "市净率"),
                ExtField("pe_ttm", "float", "市盈率"),
                ExtField("pcf_ttm", "float", "市现率"),
            ],
        )
    )


def _part(tmp_path, day="2026-01-05"):
    return (
        tmp_path / "ext_data" / "valuation_hist" / "timeseries"
        / f"date={day}" / "part.parquet"
    )


def test_sync_writes_partition_with_values(tmp_path):
    _make_config(tmp_path)
    client = FakeClient(
        priorities=["600519.SH", "000001.SZ", "000002.SZ"],
        valuations=[
            {"thscode": "600519.SH", "pb_mrq": "6.80", "pe_ttm": "22.44", "pcf_ttm": "17.17"},
            {"thscode": "000001.SZ", "pb_mrq": "0.50", "pe_ttm": "5.53", "pcf_ttm": "0.46"},
            {"thscode": "000002.SZ", "pb_mrq": "0.36", "pe_ttm": None, "pcf_ttm": "12.38"},
        ],
    )
    n = valuation_sync.sync_fuyao_valuation(
        tmp_path, client=client, snapshot_date=date(2026, 1, 5)
    )
    assert n == 3
    df = pl.read_parquet(_part(tmp_path))
    assert df.schema["symbol"] == pl.Utf8
    rows = {r["symbol"]: r for r in df.to_dicts()}
    assert rows["600519.SH"]["pb_mrq"] == pytest.approx(6.80)
    assert rows["600519.SH"]["pe_ttm"] == pytest.approx(22.44)
    assert rows["000001.SZ"]["pcf_ttm"] == pytest.approx(0.46)
    # 缺失值写 null, 不是 0/NaN
    assert rows["000002.SZ"]["pe_ttm"] is None


def test_sync_is_idempotent_same_day(tmp_path):
    _make_config(tmp_path)
    client = FakeClient(
        priorities=["600519.SH"],
        valuations=[{"thscode": "600519.SH", "pb_mrq": 6.8, "pe_ttm": 22.4, "pcf_ttm": 17.2}],
    )
    for _ in range(2):
        valuation_sync.sync_fuyao_valuation(tmp_path, client=client, snapshot_date=date(2026, 1, 5))
    df = pl.read_parquet(_part(tmp_path))
    assert df.height == 1  # 同日重复写按 symbol 去重, 不叠加


def test_missing_config_soft_skip(tmp_path):
    # 未建配置 → 直接跳过返回 0
    n = valuation_sync.sync_fuyao_valuation(tmp_path, client=FakeClient([], []), snapshot_date=date(2026, 1, 5))
    assert n == 0


def test_no_key_soft_skip(tmp_path, monkeypatch):
    _make_config(tmp_path)
    monkeypatch.setattr(valuation_sync, "_build_client", lambda: None)
    n = valuation_sync.sync_fuyao_valuation(tmp_path, snapshot_date=date(2026, 1, 5))
    assert n == 0


def test_empty_snapshot_soft_skip(tmp_path):
    _make_config(tmp_path)
    n = valuation_sync.sync_fuyao_valuation(
        tmp_path, client=FakeClient(priorities=["600519.SH"], valuations=[]), snapshot_date=date(2026, 1, 5)
    )
    assert n == 0


def test_fetch_exception_soft_skip(tmp_path):
    _make_config(tmp_path)
    n = valuation_sync.sync_fuyao_valuation(tmp_path, client=BoomClient(), snapshot_date=date(2026, 1, 5))
    assert n == 0
