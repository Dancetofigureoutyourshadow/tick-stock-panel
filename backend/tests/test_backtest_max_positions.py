from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from starlette.requests import Request

from app.api import backtest as backtest_api
from app.api.strategy import _strategy_detail
from app.strategy.engine import StrategyDef


def _request(strategy: object | None = None) -> Request:
    app = FastAPI()
    if strategy is not None:
        app.state.strategy_engine = SimpleNamespace(get=lambda _strategy_id: strategy)
    return Request({"type": "http", "app": app, "headers": []})


def test_request_defaults_to_five_and_rejects_out_of_range_values():
    assert backtest_api.StrategyBacktestRequest(strategy_id="demo").max_positions == 5
    with pytest.raises(ValidationError):
        backtest_api.StrategyBacktestRequest(strategy_id="demo", max_positions=0)
    with pytest.raises(ValidationError):
        backtest_api.StrategyBacktestRequest(strategy_id="demo", max_positions=11)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(0, 1), (1, 1), (2, 2), (5, 5), (10, 10), (11, 10)],
)
def test_requested_cap_is_clamped_when_strategy_has_no_declaration(requested, expected):
    strategy = SimpleNamespace(meta={"limit": 30})
    assert backtest_api._effective_strategy_max_positions(
        _request(strategy), "demo", requested,
    ) == expected


@pytest.mark.parametrize(
    ("declared", "expected"),
    [(1, 1), (3, 3), (5, 5), (10, 10), (12, 10), (0, 8), (-1, 8), (True, 8), (5.0, 8)],
)
def test_valid_strategy_max_positions_is_authoritative(declared, expected):
    strategy = SimpleNamespace(meta={"max_positions": declared, "limit": 30})
    assert backtest_api._effective_strategy_max_positions(
        _request(strategy), "demo", 8,
    ) == expected


def test_strategy_detail_exposes_declared_max_positions():
    strategy = StrategyDef(
        meta={"id": "bounded", "name": "五仓策略", "max_positions": 5},
        basic_filter={"enabled": True},
        entry_signals=[],
        exit_signals=[],
        stop_loss=-0.08,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=10,
        filter_fn=None,
        filter_history_fn=None,
        lookback_days=60,
        source="custom",
    )
    assert _strategy_detail(strategy, overrides=None)["max_positions"] == 5


def test_stream_job_key_uses_effective_strategy_cap(monkeypatch):
    captured: list[str] = []

    def capture_job(job_key, **_kwargs):
        captured.append(job_key)
        return SimpleNamespace(key=job_key), True

    monkeypatch.setattr(backtest_api, "_acquire_or_evict_job", capture_job)
    strategy = SimpleNamespace(meta={"max_positions": 5}, execution_backend="daily")
    request = _request(strategy)

    async def invoke(requested: int):
        response = await backtest_api.strategy_stream(
            request=request,
            strategy_id="bounded",
            start="2024-01-02",
            end="2024-01-05",
            max_positions=requested,
        )
        await response.body_iterator.aclose()

    asyncio.run(invoke(2))
    asyncio.run(invoke(10))

    assert captured[0] == captured[1]
