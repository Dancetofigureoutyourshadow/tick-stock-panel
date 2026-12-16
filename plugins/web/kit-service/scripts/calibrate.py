#!/usr/bin/env python
"""Golden calibration: run upstream KiT CLI and kit-service engine on the same window.

Both sides must see identical bars, seed, paths and steps, and run on the same
device (default cpu) so the comparison is deterministic. Exits non-zero when the
predicted OHLCV paths differ beyond tolerance.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.adapter import SCALE_WINDOWS, DataError, warmup_bars
from app.kit_engine import KitEngine
from app.settings import Settings

KEYS = ("open", "high", "low", "close", "volume")


def parse_anchor(text: str) -> tuple[str, str, pd.Timestamp]:
    parts = [p.strip() for p in text.split(",", 2)]
    if len(parts) != 3 or not all(parts):
        raise SystemExit(f"--case must be code,scale,anchor; got {text!r}")
    code, scale, when = parts
    if scale not in SCALE_WINDOWS:
        raise SystemExit(f"unknown scale {scale!r}")
    ts = pd.Timestamp(when)
    end = pd.Timestamp(f"{when} 23:59:59") if len(when) <= 10 else ts
    return code, scale, end


def load_window(data_root: Path, code: str, scale: str, end: pd.Timestamp) -> pd.DataFrame:
    path = data_root / "ashare" / scale / f"{code}.parquet"
    if not path.is_file():
        raise SystemExit(f"{code} has no {scale} demo data: {path}")
    df = pd.read_parquet(path, columns=["datetime", "open", "high", "low", "close", "volume"])
    df = df.sort_values("datetime").reset_index(drop=True)
    n_hist = int(pd.DatetimeIndex(df["datetime"]).searchsorted(end, side="right"))
    Lc, _ = SCALE_WINDOWS[scale]
    if n_hist < Lc:
        raise SystemExit(f"only {n_hist} bars before {end}, need {Lc}")
    keep = Lc + warmup_bars(scale)
    return df.iloc[max(0, n_hist - keep) : n_hist].reset_index(drop=True)


def run_upstream(
    *,
    code: str,
    scale: str,
    anchor: str,
    paths: int,
    steps: int,
    seed: int,
    device: str,
    data_root: Path,
    ckpt: Path,
    out_dir: Path,
) -> Path:
    cmd = [
        sys.executable,
        str(ROOT / "vendor" / "KiT" / "eval" / "infer_for_pred.py"),
        "--case",
        f"{code},{scale},{anchor}",
        "--data-root",
        str(data_root),
        "--ckpt",
        str(ckpt),
        "--out",
        str(out_dir),
        "--paths",
        str(paths),
        "--steps",
        str(steps),
        "--seed",
        str(seed),
        "--device",
        device,
        "--no-plot",
    ]
    print("running upstream:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=True)
    files = sorted(out_dir.glob(f"{code}_{scale}_*.npz"))
    if not files:
        raise SystemExit(f"upstream produced no npz under {out_dir}")
    return files[-1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--case", default="300368.SZ,1d,2026-01-05", help="code,scale,anchor")
    ap.add_argument("--paths", type=int, default=8)
    ap.add_argument("--steps", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--device", default="cpu", help="cpu keeps both sides bit-comparable")
    ap.add_argument("--data-root", type=Path, default=ROOT / "data")
    ap.add_argument("--ckpt", type=Path, default=ROOT / "ckpt" / "step_market_284M.pt")
    ap.add_argument("--work-dir", type=Path, default=ROOT / "results" / "calibrate")
    ap.add_argument("--tolerance", type=float, default=2e-5)
    ap.add_argument("--skip-upstream", action="store_true", help="reuse the existing upstream npz")
    args = ap.parse_args()

    code, scale, end = parse_anchor(args.case)
    frame = load_window(args.data_root, code, scale, end)
    anchor_text = end.strftime("%Y-%m-%d") if end.hour == 23 else end.strftime("%Y-%m-%d %H:%M")

    work = args.work_dir
    up_dir = work / "upstream"
    if args.skip_upstream and up_dir.is_dir():
        files = sorted(up_dir.glob(f"{code}_{scale}_*.npz"))
        if not files:
            raise SystemExit(f"no upstream npz in {up_dir}")
        npz_path = files[-1]
    else:
        npz_path = run_upstream(
            code=code,
            scale=scale,
            anchor=anchor_text,
            paths=args.paths,
            steps=args.steps,
            seed=args.seed,
            device=args.device,
            data_root=args.data_root,
            ckpt=args.ckpt,
            out_dir=up_dir,
        )

    settings = Settings(
        ckpt_path=args.ckpt,
        data_root=args.data_root,
        vendor_dir=ROOT / "vendor" / "KiT",
        results_dir=work / "engine",
        device=args.device,
    )
    vendor = str(settings.vendor_dir)
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    from kit_v1.data.calendar import load_trading_days

    days = load_trading_days(args.data_root / "trade_dates.csv")
    if days is None:
        raise SystemExit("missing data/trade_dates.csv")

    started = time.time()
    bundle = KitEngine(settings).predict(
        frame,
        symbol=code,
        scale=scale,
        trading_days=days,
        n_paths=args.paths,
        steps=args.steps,
        seed=args.seed,
    )
    elapsed = time.time() - started

    upstream = np.load(npz_path)
    report: dict[str, object] = {
        "case": args.case,
        "device": args.device,
        "n_paths": args.paths,
        "steps": args.steps,
        "seed": args.seed,
        "engine_seconds": round(elapsed, 2),
        "upstream_npz": str(npz_path),
        "checks": {},
    }
    ok = True
    for key in KEYS:
        ref = np.asarray(upstream[f"pred_{key}"], dtype=np.float64)
        got = np.asarray(bundle.ohlcv[key], dtype=np.float64)
        if ref.shape != got.shape:
            raise SystemExit(f"{key}: shape mismatch upstream {ref.shape} vs engine {got.shape}")
        diff = float(np.max(np.abs(ref - got)))
        rel = diff / max(1e-12, float(np.max(np.abs(ref))))
        passed = bool(np.allclose(ref, got, rtol=1e-5, atol=args.tolerance))
        ok = ok and passed
        report["checks"][key] = {"max_abs_diff": diff, "max_rel_diff": rel, "passed": passed}

    fut_ref = [pd.Timestamp(t) for t in np.asarray(upstream["fut_ts"], dtype="datetime64[ns]")]
    ts_match = fut_ref == [pd.Timestamp(t) for t in bundle.future_ts]
    prev_close = float(upstream["prev_close"])
    report["future_timestamps_match"] = ts_match
    report["prev_close"] = {"upstream": prev_close, "engine": bundle.prev_close}
    ok = ok and ts_match and abs(prev_close - bundle.prev_close) < 1e-9

    work.mkdir(parents=True, exist_ok=True)
    (work / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n{'PASS' if ok else 'FAIL'}: {args.case} (engine {elapsed:.1f}s)")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DataError as exc:
        raise SystemExit(f"data error: {exc}")
