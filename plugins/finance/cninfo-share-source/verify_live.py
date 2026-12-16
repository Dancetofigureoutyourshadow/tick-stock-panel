#!/usr/bin/env python3
"""Verify CNInfo capture in a fresh isolated data directory; never touches services."""
from __future__ import annotations

import argparse
import importlib
import json
import resource
import sys
import time
import types
from pathlib import Path
from uuid import uuid4


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", default=["000001.SZ", "002594.SZ", "300692.SZ", "600519.SH"])
    parser.add_argument("--all", action="store_true", help="read the project's A-share universe, serially")
    parser.add_argument("--output-dir", default="generated/cninfo-integration")
    parser.add_argument("--resume-dir", help="reuse only this isolated run's failed capture")
    args = parser.parse_args()
    project = Path(__file__).resolve().parent.parent
    # This standalone verification command runs outside the installed plugin.
    # The packaged provider itself never changes sys.path.
    sys.path.insert(0, str(project / "backend"))
    import polars as pl

    from app.services.share_sync import get_share_sync_status, sync_share_events

    package = types.ModuleType("_cninfo_live_verification")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[package.__name__] = package
    module = importlib.import_module(package.__name__ + ".provider")
    normalize_symbol = importlib.import_module(package.__name__ + ".client").normalize_symbol
    if args.all:
        instruments = project / "data/instruments/instruments.parquet"
        candidates = pl.read_parquet(instruments, columns=["symbol"])["symbol"].to_list()
        symbols = []
        for symbol in candidates:
            try:
                symbols.append(normalize_symbol(symbol))
            except ValueError:
                continue
            except RuntimeError:
                continue
        symbols = sorted(set(symbols))
    else:
        symbols = sorted(set(normalize_symbol(symbol) for symbol in args.symbols))
        if len(symbols) > 10:
            parser.error("small-sample verification accepts at most 10 symbols; use --all explicitly")
    if args.resume_dir:
        run_dir = Path(args.resume_dir).resolve()
        if not (run_dir / "isolated-verification.json").is_file():
            parser.error("resume directory is not an isolated verification run")
    else:
        run_dir = Path(args.output_dir).resolve() / ("live_" + uuid4().hex)
        run_dir.mkdir(parents=True, exist_ok=False)
        (run_dir / "isolated-verification.json").write_text(json.dumps({"symbols": symbols}))
    print(json.dumps({"run_dir": str(run_dir), "stocks": len(symbols)}, ensure_ascii=False), flush=True)
    provider = module.Provider(cache_dir=run_dir / "cninfo-cache")
    started = time.monotonic()
    ok, error = False, None
    try:
        rows = sync_share_events(run_dir, provider, symbols)
        ok = True
    except Exception as exc:  # noqa: BLE001 — retain the capture report on failure
        rows, error = 0, str(exc)
    finally:
        provider.close()
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mib = usage / (1024 * 1024) if sys.platform == "darwin" else usage / 1024
    report = {
        "ok": ok, "stocks": len(symbols), "rows": rows, "error": error,
        "elapsed_seconds": round(time.monotonic() - started, 3), "peak_rss_mib": round(rss_mib, 2),
        "sync_status": get_share_sync_status(run_dir), "scope": "isolated capture; production routing and services untouched",
    }
    if ok:
        history = pl.read_parquet(run_dir / "financials/shares/part.parquet")
        report["by_symbol"] = history.group_by("symbol").agg(
            pl.len().alias("rows"), pl.col("change_date").min().alias("first_change_date"),
            pl.col("change_date").max().alias("last_change_date"),
            pl.col("announce_date").null_count().alias("missing_announce_dates"),
        ).sort("symbol").to_dicts()
    (run_dir / "verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in (
        "ok", "stocks", "rows", "error", "elapsed_seconds", "peak_rss_mib",
    )}, ensure_ascii=False), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
