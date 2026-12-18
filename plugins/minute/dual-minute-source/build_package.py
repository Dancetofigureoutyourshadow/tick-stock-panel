"""Build the combined ELTDX/Tencent minute source package."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

FILES = (
    "plugin.yaml",
    "provider.py",
    "eltdx_provider.py",
    "eltdx_client.py",
    "tencent_provider.py",
    "tencent_client.py",
    "README.md",
)


def build(output: Path) -> str:
    root = Path(__file__).resolve().parent
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as handle, ZipFile(handle, "w", compression=ZIP_DEFLATED) as archive:
        for filename in FILES:
            archive.write(root / filename, arcname=filename)
    return hashlib.sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(build(args.output))
