"""Build a source-only installable ZIP, without tests, caches or local data."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

FILES = ("plugin.yaml", "provider.py", "client.py", "README.md", "requirements.txt")


def build(output: Path) -> str:
    root = Path(__file__).resolve().parent
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as handle:
        with ZipFile(handle, "w", compression=ZIP_DEFLATED) as archive:
            for filename in FILES:
                archive.write(root / filename, arcname=filename)
    return hashlib.sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(build(args.output))
