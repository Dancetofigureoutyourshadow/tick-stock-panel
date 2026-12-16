"""Small-sample live smoke for the Tencent depth plugin (real network, bounded)."""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
import types
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO / "backend"))

PACKAGE = "_live_tencent_depth"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
provider_module = importlib.import_module(f"{PACKAGE}.provider")

DEFAULT_SYMBOLS = ["600000.SH", "000001.SZ", "300750.SZ", "601318.SH"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="*", default=DEFAULT_SYMBOLS)
    parser.add_argument("--report-dir", type=Path, default=REPO / "generated" / "tencent-depth-live")
    args = parser.parse_args()
    symbols = list(dict.fromkeys(args.symbols))
    if not symbols or len(symbols) > 10:
        parser.error("实测冒烟仅允许 1..10 只标的")

    source = provider_module.Provider()
    started = time.perf_counter()
    try:
        depth = source.get_depth_batch(symbols)
        error = None
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本需要完整记录失败原因
        depth, error = {}, f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - started
    source.close()

    report = {
        "source": "tencent_depth",
        "requested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "symbols": symbols,
        "returned": len(depth),
        "elapsed_seconds": round(elapsed, 3),
        "error": error,
        "depth": depth,
    }
    args.report_dir.mkdir(parents=True, exist_ok=True)
    path = args.report_dir / f"smoke-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("returned", "elapsed_seconds", "error")},
                     ensure_ascii=False))
    print(f"report: {path}")
    return 1 if error or not depth else 0


if __name__ == "__main__":
    raise SystemExit(main())