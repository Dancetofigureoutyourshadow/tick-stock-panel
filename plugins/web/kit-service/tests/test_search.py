"""Symbol search: panel instruments table + full-market snapshot fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.service import KitService
from app.settings import Settings


class _Panel:
    def __init__(self, hits: list[dict], snapshot: list[dict]) -> None:
        self.hits = hits
        self.snapshot = snapshot
        self.snapshot_calls = 0

    async def search(self, q: str, *, limit: int = 20) -> list[dict]:
        needle = q.upper()
        return [
            row for row in self.hits
            if needle in str(row["symbol"]).upper() or needle in str(row.get("name") or "").upper()
        ][:limit]

    async def market_snapshot(self) -> list[dict]:
        self.snapshot_calls += 1
        return list(self.snapshot)

    async def close(self) -> None:
        return None


def _service(tmp_path: Path, panel: _Panel) -> KitService:
    settings = Settings(panel_token="test", results_dir=tmp_path / "results")
    return KitService(settings, engine=object(), panel=panel)


def test_search_falls_back_to_full_market_snapshot(tmp_path: Path) -> None:
    panel = _Panel(
        hits=[{"symbol": "600901.SH", "name": "江苏金租", "code": "600901", "asset_type": "stock"}],
        snapshot=[
            {"symbol": "000001.SZ", "name": None},
            {"symbol": "300368.SZ", "name": None},
        ],
    )
    svc = _service(tmp_path, panel)
    try:
        rows = asyncio.run(svc.search("000001"))
    finally:
        svc.store.close()
    assert [r["symbol"] for r in rows] == ["000001.SZ"]
    assert rows[0]["name"] == ""
    assert rows[0]["code"] == "000001"


def test_search_keeps_panel_names_and_dedupes(tmp_path: Path) -> None:
    panel = _Panel(
        hits=[{"symbol": "600901.SH", "name": "江苏金租", "code": "600901", "asset_type": "stock"}],
        snapshot=[
            {"symbol": "600901.SH", "name": None},
            {"symbol": "600578.SH", "name": None},
        ],
    )
    svc = _service(tmp_path, panel)
    try:
        rows = asyncio.run(svc.search("6009"))
    finally:
        svc.store.close()
    assert [r["symbol"] for r in rows] == ["600901.SH"]
    assert rows[0]["name"] == "江苏金租"


def test_search_orders_code_prefix_before_name_match_and_caches(tmp_path: Path) -> None:
    panel = _Panel(hits=[], snapshot=[
        {"symbol": "000002.SZ", "name": ""},
        {"symbol": "600000.SH", "name": "浦发银行"},
        {"symbol": "000001.SZ", "name": ""},
    ])
    svc = _service(tmp_path, panel)
    try:
        first = asyncio.run(svc.search("0000"))
        second = asyncio.run(svc.search("浦发"))
    finally:
        svc.store.close()
    assert [r["symbol"] for r in first] == ["000001.SZ", "000002.SZ", "600000.SH"]
    assert [r["symbol"] for r in second] == ["600000.SH"]
    assert panel.snapshot_calls == 1
