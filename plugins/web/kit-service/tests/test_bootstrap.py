from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

EXPECTED_SHA = "7637d62c76ab9cce78de04a439f952b25c2a427cd46d4292d4ad9511633ed0b7"


@pytest.fixture
def bootstrap(tmp_path):
    root = tmp_path / "service"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "scripts" / "bootstrap.sh"
    script = scripts / source.name
    shutil.copyfile(source, script)
    commands = tmp_path / "commands"
    commands.mkdir()
    log = tmp_path / "commands.log"
    stubs = {
        "git": """#!/usr/bin/env bash
set -euo pipefail
printf 'git %s\\n' "$*" >> "$COMMAND_LOG"
if [[ "$1" == "clone" ]]; then
  mkdir -p "$3/kit_v1" "$3/.git" "$3/results"
  printf 'source result\\n' > "$3/results/keep.txt"
elif [[ "$1" == "-C" && ! -d "$2/.git" ]]; then
  exit 128
fi
""",
        "curl": """#!/usr/bin/env bash
set -euo pipefail
printf 'curl %s\\n' "$*" >> "$COMMAND_LOG"
while (( $# )); do
  if [[ "$1" == "-o" ]]; then
    printf 'download fixture\\n' > "$2"
    exit 0
  fi
  shift
done
exit 1
""",
        "sha256sum": f"#!/usr/bin/env bash\nprintf '{EXPECTED_SHA}  %s\\n' \"$1\"\n",
    }
    for name, text in stubs.items():
        path = commands / name
        path.write_text(text)
        path.chmod(0o755)
    env = {**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"],
           "COMMAND_LOG": str(log), "KIT_REPO": "https://fixtures.invalid/KiT.git",
           "HF_ENDPOINT": "https://fixtures.invalid"}

    def run():
        return subprocess.run(["bash", str(script)], cwd=root, env=env,
                              capture_output=True, text=True, timeout=10, check=False)

    def calls():
        return log.read_text().splitlines() if log.exists() else []

    return root, run, calls


def test_existing_legacy_source_skips_git_and_is_preserved(bootstrap):
    root, run, calls = bootstrap
    source = root / "vendor" / "KiT"
    (source / "kit_v1").mkdir(parents=True)
    sentinel = source / "kit_v1" / "existing.py"
    sentinel.write_text("existing source\n")

    result = run()

    assert result.returncode == 0, result.stderr
    assert "using existing source" in result.stdout
    assert not [line for line in calls() if line.startswith("git ")]
    assert sentinel.read_text() == "existing source\n"
    assert not (source / ".git").exists()


def test_first_install_pins_source_once_and_keeps_it_on_rerun(bootstrap):
    root, run, calls = bootstrap

    first = run()
    assert first.returncode == 0, first.stderr
    source = root / "vendor" / "KiT"
    assert (source / ".git").is_dir()
    assert (source / "results" / "keep.txt").read_text() == "source result\n"
    initial = calls()

    second = run()

    assert second.returncode == 0, second.stderr
    assert calls() == initial  # Existing source and downloaded files cause no new requests.
    git_calls = [line for line in initial if line.startswith("git ")]
    assert len(git_calls) == 3
    assert "clone https://fixtures.invalid/KiT.git" in git_calls[0]
    assert "fetch --depth 1 origin 78acec5f9de5787672f0f9cc201f73c6e3526c43" in git_calls[1]
    assert "checkout --quiet 78acec5f9de5787672f0f9cc201f73c6e3526c43" in git_calls[2]


def test_incomplete_existing_source_is_rejected_without_overwrite(bootstrap):
    root, run, calls = bootstrap
    source = root / "vendor" / "KiT"
    source.mkdir(parents=True)
    sentinel = source / "unfinished.txt"
    sentinel.write_text("preserve\n")

    result = run()

    assert result.returncode != 0
    assert "existing source directory is incomplete" in result.stderr
    assert calls() == []
    assert sentinel.read_text() == "preserve\n"
