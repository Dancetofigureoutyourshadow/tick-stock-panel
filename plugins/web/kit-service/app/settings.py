"""Runtime configuration loaded from environment / kit-service/.env."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("KIT_ENV_FILE", str(BASE_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    panel_base_url: str = "http://127.0.0.1:3018"
    panel_token: str = ""
    panel_timeout: float = 30.0

    # Sina is the primary minute source (free, no token, no extra deps); the
    # panel minute-range is only a 20-session fallback.
    minute_source: Literal["auto", "sina", "panel"] = "auto"
    sina_timeout: float = 20.0

    host: str = "127.0.0.1"
    port: int = 8817
    device: str = "auto"
    log_level: str = "info"

    ckpt_path: Path = BASE_DIR / "ckpt" / "step_market_284M.pt"
    data_root: Path = BASE_DIR / "data"
    vendor_dir: Path = BASE_DIR / "vendor" / "KiT"
    results_dir: Path = BASE_DIR / "results"

    default_paths: int = 64
    default_steps: int = 32
    default_seed: int = 42

    writeback: bool = False
    writeback_table: str = "kit_forecast"

    @field_validator("ckpt_path", "data_root", "vendor_dir", "results_dir", mode="after")
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else (BASE_DIR / value).resolve()


@lru_cache
def get_settings() -> Settings:
    return Settings()
