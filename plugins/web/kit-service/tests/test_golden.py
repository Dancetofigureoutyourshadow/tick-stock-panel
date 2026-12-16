"""Opt-in golden test against the upstream CLI (needs ckpt + demo data).

Run with: KIT_GOLDEN=1 uv run pytest tests/test_golden.py -q
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(
    os.environ.get("KIT_GOLDEN") != "1",
    reason="set KIT_GOLDEN=1 to run the slow upstream comparison",
)
def test_golden_day_scale():
    ckpt = ROOT / "ckpt" / "step_market_284M.pt"
    demo = ROOT / "data" / "ashare" / "1d" / "300368.SZ.parquet"
    if not ckpt.is_file() or not demo.is_file():
        pytest.skip("checkpoint or demo data missing; run scripts/bootstrap.sh")

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "calibrate.py"),
            "--case",
            "300368.SZ,1d,2026-01-05",
            "--paths",
            "4",
            "--steps",
            "2",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
