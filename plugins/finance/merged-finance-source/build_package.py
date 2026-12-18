"""Build a source-only installable ZIP, without tests or generated data."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT_FILES = ("plugin.yaml", "provider.py", "README.md")
PACKAGE_FILES = (
    *ROOT_FILES,
    "baostock_provider.py",
    "cninfo_provider.py",
    "cninfo_client.py",
)


def build(output: Path) -> str:
    root = Path(__file__).resolve().parent
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as handle, ZipFile(handle, "w", compression=ZIP_DEFLATED) as archive:
        for filename in PACKAGE_FILES:
            source = root / filename
            if not source.is_file():
                raise FileNotFoundError(f"缺少合并插件安装文件: {source}")
            archive.write(source, arcname=filename)
    return hashlib.sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(build(args.output))
