"""Request/response contracts for the kit-service HTTP API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Scale = Literal["1m", "5m", "15m", "30m", "1h", "2h", "1d"]


class Dist(BaseModel):
    mean: float
    q05: float
    q25: float
    q50: float
    q75: float
    q95: float


class PredictRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, pattern=r"^[0-9A-Za-z._-]+$")
    scale: Scale = "1d"
    asof: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    n_paths: int = Field(default=64, ge=4, le=256)
    steps: int = Field(default=32, ge=4, le=128)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)


class BatchRequest(BaseModel):
    symbols: list[str] = Field(min_length=1, max_length=100)
    scale: Scale = "1d"
    asof: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    n_paths: int = Field(default=64, ge=4, le=256)
    steps: int = Field(default=32, ge=4, le=128)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)


class RepresentativeBar(BaseModel):
    datetime: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class PredictResponse(BaseModel):
    id: str
    symbol: str
    scale: Scale
    asof_bar: str
    context_start: str
    context_bars: int
    prev_close: float
    n_paths: int
    forward_bars: int
    probability_up: float
    terminal_return: Dist
    max_drawdown: Dist
    realized_vol: Dist
    representative: dict[str, Any]
    close_bands: dict[str, list[float]]
    context_tail: list[dict[str, Any]]
    future_timestamps: list[str]
    latency_ms: int
    cached: bool
    model: dict[str, Any]
    data_fingerprint: str
    warnings: list[str] = Field(default_factory=list)


class SearchItem(BaseModel):
    symbol: str
    name: str = ""
    code: str = ""
    asset_type: str = ""


class JobResponse(BaseModel):
    id: str
    status: str
    total: int
    done: int
    params: dict[str, Any] = Field(default_factory=dict)
    results: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None
    created_at: float | None = None
    updated_at: float | None = None
