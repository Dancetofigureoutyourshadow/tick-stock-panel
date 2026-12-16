"""HTTP contract tests with a fake service (no model, no panel)."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.adapter import DataError
from app.contracts import PredictRequest
from app.main import create_app
from app.panel_client import PanelError
from app.settings import Settings
from app.store import ResultStore

SUMMARY = {
    "id": "prd_test",
    "symbol": "000001.SZ",
    "scale": "1d",
    "asof_bar": "2026-11-14T15:00:00",
    "context_start": "2025-10-24T15:00:00",
    "context_bars": 250,
    "prev_close": 12.34,
    "n_paths": 8,
    "forward_bars": 2,
    "probability_up": 0.58,
    "terminal_return": {
        "mean": 0.01,
        "q05": -0.04,
        "q25": -0.01,
        "q50": 0.01,
        "q75": 0.03,
        "q95": 0.07,
    },
    "max_drawdown": {
        "mean": -0.04,
        "q05": 0.01,
        "q25": 0.02,
        "q50": 0.03,
        "q75": 0.06,
        "q95": 0.09,
    },
    "realized_vol": {
        "mean": 0.02,
        "q05": 0.01,
        "q25": 0.015,
        "q50": 0.02,
        "q75": 0.025,
        "q95": 0.03,
    },
    "representative": {
        "path_index": 3,
        "ohlcv": [
            {
                "datetime": "2026-11-17T15:00:00",
                "open": 12.4,
                "high": 12.5,
                "low": 12.3,
                "close": 12.45,
                "volume": 1e6,
            }
        ],
    },
    "close_bands": {"q05": [12.1], "q25": [12.3], "q50": [12.4], "q75": [12.5], "q95": [12.7]},
    "context_tail": [
        {
            "datetime": "2026-11-14T15:00:00",
            "open": 12.3,
            "high": 12.4,
            "low": 12.2,
            "close": 12.34,
            "volume": 1e6,
        }
    ],
    "future_timestamps": ["2026-11-17T15:00:00"],
    "latency_ms": 123,
    "cached": False,
    "model": {"preset": "dit_100m", "kit_commit": "78acec5"},
    "data_fingerprint": "deadbeef",
    "warnings": [],
}


class FakeService:
    def __init__(self, results_dir: Path) -> None:
        self.store = ResultStore(results_dir)
        self.calls: list[str] = []
        self.fail: Exception | None = None

    async def startup(self) -> None:
        return None

    async def close(self) -> None:
        self.store.close()

    async def predict(self, req: PredictRequest) -> dict:
        if self.fail is not None:
            raise self.fail
        self.calls.append(req.symbol)
        return {**SUMMARY, "symbol": req.symbol}

    async def search(self, q: str, *, limit: int = 20) -> list[dict[str, str]]:
        return [{"symbol": "000001.SZ", "name": "平安银行", "code": "000001", "asset_type": "stock"}]

    def healthz(self) -> dict:
        return {"ok": True, "model_loaded": False, "device": "cpu", "load_seconds": 0.0}

    def meta(self) -> dict:
        return {"scales": [], "enabled_scales": ["1d"], "model": {}, "cache": self.store.stats()}


@pytest.fixture()
def client(tmp_path: Path):
    svc = FakeService(tmp_path / "results")
    settings = Settings(panel_token="test", results_dir=tmp_path / "results")
    with TestClient(create_app(settings, service=svc)) as c:
        c.svc = svc
        yield c


def test_healthz_and_meta(client):
    assert client.get("/healthz").json()["ok"] is True
    meta = client.get("/api/meta").json()
    assert meta["enabled_scales"] == ["1d"]


def test_predict_success_keeps_extra_fields(client):
    resp = client.post(
        "/api/predict", json={"symbol": "000001.SZ", "scale": "1d", "asof": "2026-11-14"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "000001.SZ"
    assert body["close_bands"]["q50"] == [12.4]
    assert body["context_tail"][0]["close"] == 12.34
    assert body["warnings"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"symbol": "000001.SZ", "scale": "3m"},
        {"symbol": "", "scale": "1d"},
        {"symbol": "000001.SZ", "scale": "1d", "n_paths": 2},
        {"symbol": "000001.SZ", "scale": "1d", "asof": "2026/11/14"},
    ],
)
def test_predict_validation_errors(client, payload):
    assert client.post("/api/predict", json=payload).status_code == 422


def test_predict_data_error_maps_422(client):
    client.svc.fail = DataError("窗口内缺少交易日")
    resp = client.post("/api/predict", json={"symbol": "000001.SZ", "scale": "1d"})
    assert resp.status_code == 422
    assert "缺少交易日" in resp.json()["detail"]


def test_predict_panel_error_maps_status(client):
    client.svc.fail = PanelError("Token 缺少 scope", status=403)
    assert client.post("/api/predict", json={"symbol": "000001.SZ"}).status_code == 403


def test_predict_panel_error_unknown_maps_502(client):
    client.svc.fail = PanelError("面板炸了")
    assert client.post("/api/predict", json={"symbol": "000001.SZ"}).status_code == 502


def test_search(client):
    items = client.get("/api/search", params={"q": "平安"}).json()["items"]
    assert items[0]["symbol"] == "000001.SZ"


def test_download_and_delete(client):
    arrays = {"paths": np.zeros((2, 1, 5), dtype=np.float32)}
    client.svc.store.put(
        run_id="prd_dl",
        cache_key="k1",
        symbol="000001.SZ",
        scale="1d",
        asof_bar="2026-11-14T15:00:00",
        summary=SUMMARY,
        arrays=arrays,
    )
    resp = client.get("/api/predict/prd_dl")
    assert resp.status_code == 200
    assert resp.content[:2] == b"PK"
    assert client.delete("/api/predict/prd_dl").json() == {"ok": True}
    assert client.get("/api/predict/prd_dl").status_code == 404


def test_batch_job_lifecycle(client):
    resp = client.post(
        "/api/jobs/batch",
        json={"symbols": ["000001.SZ", "600000.SH"], "scale": "1d", "asof": "2026-11-14"},
    )
    assert resp.status_code == 200
    job_id = resp.json()["id"]

    deadline = time.time() + 5
    job = resp.json()
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("succeeded", "failed"):
            break
        time.sleep(0.05)

    assert job["status"] == "succeeded"
    assert job["done"] == 2
    assert all(entry["ok"] for entry in job["results"])
    assert client.svc.calls == ["000001.SZ", "600000.SH"]
    assert client.get("/api/jobs").json()[0]["id"] == job_id
    assert client.get("/api/jobs/job_missing").status_code == 404
