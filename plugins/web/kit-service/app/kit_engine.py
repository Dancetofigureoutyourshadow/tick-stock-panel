"""KiT model wrapper: loads the vendored model once and runs one prediction window."""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .adapter import (
    MARKET,
    SCALE_WINDOWS,
    DataError,
    anchor_bar,
    context_bars,
)
from .settings import Settings

logger = logging.getLogger(__name__)


class EngineUnavailable(RuntimeError):
    """Model files or runtime are missing; the service can start but cannot predict."""


@dataclass
class PredictionBundle:
    symbol: str
    scale: str
    anchor: datetime
    prev_close: float
    paths: np.ndarray
    ohlcv: dict[str, np.ndarray]
    summary: dict[str, Any]
    future_ts: list[str]
    ctx_start: datetime
    ctx_bars: int
    latency_ms: int
    context_tail: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class KitEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.device_name = "unloaded"
        self.model_loaded = False
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._model = None
        self._cfg = None
        self._stats: dict[str, float] | None = None
        self._instruments: dict[str, dict[str, Any]] = {}
        self._kit = None
        self.ckpt_sha = ""
        self.stats_sha = ""
        self.load_seconds: float | None = None
        self.last_error: str | None = None

    # -- loading ---------------------------------------------------------
    def _resolve_device(self, torch) -> str:
        pref = (self.settings.device or "auto").strip().lower()
        if pref != "auto":
            return pref
        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"

    def load(self) -> None:
        with self._lock:
            if self.model_loaded:
                return
            started = time.time()
            ckpt = self.settings.ckpt_path
            stats_path = self.settings.data_root / "stats.json"
            if not ckpt.is_file():
                raise EngineUnavailable(
                    f"缺少模型权重: {ckpt}。请先运行 scripts/bootstrap.sh 下载。"
                )
            if not stats_path.is_file():
                raise EngineUnavailable(
                    f"缺少归一化统计: {stats_path}。请先运行 scripts/bootstrap.sh 下载。"
                )
            vendor = self.settings.vendor_dir
            if not (vendor / "kit_v1").is_dir():
                raise EngineUnavailable(
                    f"缺少 KiT 源码: {vendor / 'kit_v1'}。请先运行 scripts/bootstrap.sh。"
                )

            import torch

            vendor_str = str(vendor)
            if vendor_str not in sys.path:
                sys.path.insert(0, vendor_str)

            from kit_v1.data.features import FEATURE_NAMES
            from kit_v1.data.normalize import load_stats, stats_key
            from kit_v1.infer import (
                denormalize_paths,
                flow_sample,
                load_model_and_config,
                paths_to_ohlcv,
                prepare_inference_window,
                summarize_paths,
            )

            self._kit = {
                "denormalize_paths": denormalize_paths,
                "flow_sample": flow_sample,
                "paths_to_ohlcv": paths_to_ohlcv,
                "prepare_inference_window": prepare_inference_window,
                "summarize_paths": summarize_paths,
                "stats_key": stats_key,
                "feature_names": FEATURE_NAMES,
            }

            logger.info("loading KiT checkpoint %s (this can take a while)", ckpt.name)
            model, cfg = load_model_and_config(str(ckpt), "tiny", 0)

            for scale in SCALE_WINDOWS:
                try:
                    actual = tuple(cfg.data.window_for(scale))
                except Exception as exc:
                    raise EngineUnavailable(
                        f"checkpoint 配置缺少 {scale} 窗口: {exc}"
                    ) from exc
                if actual != SCALE_WINDOWS[scale]:
                    raise EngineUnavailable(
                        f"模型窗口与适配层不一致: {scale} 模型 {actual} / 服务 {SCALE_WINDOWS[scale]}。"
                    )

            stats = load_stats(stats_path)
            missing = [
                stats_key(MARKET, scale, name)
                for scale in SCALE_WINDOWS
                for name in FEATURE_NAMES
                if stats_key(MARKET, scale, name) not in stats
            ]
            if missing:
                raise EngineUnavailable(f"stats.json 缺少键: {', '.join(missing[:5])}")

            self.device_name = self._resolve_device(torch)
            device = torch.device(self.device_name)
            model.to(device).eval()

            self._model = model
            self._cfg = cfg
            self._stats = stats
            self._torch = torch

            inst_path = self.settings.data_root / "instruments.json"
            if inst_path.is_file():
                try:
                    self._instruments = json.loads(inst_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    logger.warning("instruments.json 解析失败，inst/sector 全部回退 0")
                    self._instruments = {}

            self.ckpt_sha = _sha256(ckpt)
            self.stats_sha = _sha256(stats_path)
            self.load_seconds = round(time.time() - started, 2)
            self.model_loaded = True
            self.last_error = None
            logger.info(
                "KiT ready: device=%s ckpt=%s load=%.1fs",
                self.device_name,
                ckpt.name,
                self.load_seconds,
            )

    def ensure_loaded(self) -> None:
        if not self.model_loaded:
            try:
                self.load()
            except Exception as exc:
                self.last_error = str(exc)
                raise

    # -- inference -------------------------------------------------------
    def _run_window(
        self,
        df: pd.DataFrame,
        *,
        scale: str,
        Lc: int,
        Lh: int,
        anchor: datetime,
        trading_days: np.ndarray,
        n_paths: int,
        steps: int,
        seed: int,
        inst_id: int,
        sector_id: int,
    ) -> tuple[dict[str, Any], dict[str, np.ndarray], dict[str, Any], np.ndarray]:
        torch = self._torch
        kit = self._kit
        assert kit is not None and self._cfg is not None and self._stats is not None

        device = torch.device(self.device_name)
        precision = "bf16" if self.device_name == "cuda" else "fp32"
        with self._infer_lock, torch.inference_mode():
            window = kit["prepare_inference_window"](
                df,
                MARKET,
                scale,
                Lc=Lc,
                Lh=Lh,
                stats=self._stats,
                soft_clip_c=self._cfg.data.soft_clip_c,
                half_life_days=self._cfg.data.vol_ema_half_life_days,
                end_ts=pd.Timestamp(anchor),
                sector_id=sector_id,
                inst_id=inst_id,
                trading_days=trading_days,
            )
            if window["n_pad"] != 0:
                raise DataError(
                    f"有效历史仅 {Lc - int(window['n_pad'])} 根 < {Lc}，拒绝补零预测。"
                )

            paths = kit["flow_sample"](
                self._model,
                window["x_ctx"],
                window["cond"],
                Lh=Lh,
                steps=steps,
                solver="euler",
                n_paths=n_paths,
                cfg_w=1.0,
                hist_cfg_w=1.0,
                generator=torch.Generator().manual_seed(seed),
                device=device,
                chunk_size=16,
                precision=precision,
            )
            feats = kit["denormalize_paths"](
                paths, MARKET, scale, self._stats, c=self._cfg.data.soft_clip_c
            )[0]
            ohlcv_raw = kit["paths_to_ohlcv"](
                feats,
                float(window["prev_close"]),
                float(window["prev_ema"]),
                float(window["half_life_bars"]),
            )
            ohlcv = {k: np.asarray(v, dtype=np.float64) for k, v in ohlcv_raw.items()}
            summary = kit["summarize_paths"](ohlcv, float(window["prev_close"]))
        return window, ohlcv, summary, np.asarray(feats, dtype=np.float32)

    def predict(
        self,
        df: pd.DataFrame,
        *,
        symbol: str,
        scale: str,
        trading_days: np.ndarray,
        n_paths: int,
        steps: int,
        seed: int,
    ) -> PredictionBundle:
        self.ensure_loaded()
        if scale not in SCALE_WINDOWS:
            raise DataError(f"不支持的尺度: {scale}")
        Lc, Lh = SCALE_WINDOWS[scale]
        ctx = context_bars(df, scale)
        if len(ctx) < Lc:
            raise DataError(f"上下文仅 {len(ctx)} 根，需要 {Lc} 根。")
        anchor = anchor_bar(ctx)

        info = self._instruments.get(symbol, {})
        inst_id = int(info.get("vocab_index", 0) or 0)
        sector_id = int(info.get("sector", 0) or 0)

        assert self._kit is not None and self._cfg is not None and self._stats is not None

        started = time.time()
        try:
            window, ohlcv, summary, feats = self._run_window(
                df,
                scale=scale,
                Lc=Lc,
                Lh=Lh,
                anchor=anchor,
                trading_days=trading_days,
                n_paths=n_paths,
                steps=steps,
                seed=seed,
                inst_id=inst_id,
                sector_id=sector_id,
            )
        except RuntimeError as exc:
            if self.device_name != "mps":
                raise
            logger.warning("MPS 推理失败，回退 CPU：%s", exc)
            with self._lock:
                self._model.to("cpu")
                self.device_name = "cpu"
            window, ohlcv, summary, feats = self._run_window(
                df,
                scale=scale,
                Lc=Lc,
                Lh=Lh,
                anchor=anchor,
                trading_days=trading_days,
                n_paths=n_paths,
                steps=steps,
                seed=seed,
                inst_id=inst_id,
                sector_id=sector_id,
            )

        precision = "bf16" if self.device_name == "cuda" else "fp32"
        future_ts = [pd.Timestamp(ts).strftime("%Y-%m-%dT%H:%M:%S") for ts in window["future_timestamps"]]
        ctx_ts = pd.DatetimeIndex(window["ctx_timestamps"])
        meta = {
            "device": self.device_name,
            "precision": precision,
            "kit_commit": "78acec5",
            "ckpt": self.settings.ckpt_path.name,
            "ckpt_sha256": self.ckpt_sha,
            "stats_sha256": self.stats_sha,
            "inst_id": inst_id,
            "sector_id": sector_id,
            "Lc": Lc,
            "Lh": Lh,
            "n_paths": n_paths,
            "steps": steps,
            "seed": seed,
        }
        return PredictionBundle(
            symbol=symbol,
            scale=scale,
            anchor=anchor,
            prev_close=float(window["prev_close"]),
            paths=feats,
            ohlcv=ohlcv,
            summary=summary,
            future_ts=future_ts,
            ctx_start=ctx_ts[0].to_pydatetime().replace(tzinfo=None),
            ctx_bars=len(ctx_ts),
            latency_ms=int((time.time() - started) * 1000),
            context_tail=[
                {
                    "datetime": pd.Timestamp(row.datetime).strftime("%Y-%m-%dT%H:%M:%S"),
                    "close": float(row.close),
                }
                for row in ctx.tail(40).itertuples(index=False)
            ],
            meta=meta,
        )

    def describe(self) -> dict[str, Any]:
        return {
            "model_loaded": self.model_loaded,
            "device": self.device_name,
            "ckpt": self.settings.ckpt_path.name,
            "ckpt_sha256": self.ckpt_sha,
            "load_seconds": self.load_seconds,
            "last_error": self.last_error,
        }
