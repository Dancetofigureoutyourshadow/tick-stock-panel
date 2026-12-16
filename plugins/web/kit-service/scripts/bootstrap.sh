#!/usr/bin/env bash
# Fetch the pinned KiT source tree, checkpoint and demo data.
#
# Everything lands under kit-service/ and is git-ignored. Safe to re-run:
# existing files are kept, only missing ones are downloaded.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
KIT_REPO="${KIT_REPO:-https://github.com/Luciferbobo/KiT.git}"
KIT_COMMIT="78acec5f9de5787672f0f9cc201f73c6e3526c43"

CKPT_URL="$HF_ENDPOINT/Lucifer744/KiT_model/resolve/main/step_market_284M/step_market_284M.pt"
CKPT_SHA256="7637d62c76ab9cce78de04a439f952b25c2a427cd46d4292d4ad9511633ed0b7"
DATA_URL="$HF_ENDPOINT/datasets/Lucifer744/KiT_data_demo/resolve/main"

# Demo parquet files used by the golden calibration (one per supported scale).
DEMO_FILES=(
  "ashare/1m/600681.SH.parquet"
  "ashare/5m/300591.SZ.parquet"
  "ashare/15m/600989.SH.parquet"
  "ashare/30m/300260.SZ.parquet"
  "ashare/1d/300368.SZ.parquet"
)

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

fetch() {
  local url="$1" dest="$2"
  if [[ -s "$dest" ]]; then
    echo "skip  $(basename "$dest") (exists)"
    return
  fi
  mkdir -p "$(dirname "$dest")"
  echo "fetch $url"
  curl -fL --retry 5 --retry-delay 3 --connect-timeout 20 -o "$dest.part" "$url"
  mv "$dest.part" "$dest"
}

echo "== KiT source @ ${KIT_COMMIT:0:7} =="
if [[ -d "$ROOT/vendor/KiT/kit_v1" ]]; then
  echo "skip  vendor/KiT (using existing source; unchanged)"
else
  if [[ -e "$ROOT/vendor/KiT" ]]; then
    echo "ERROR: existing source directory is incomplete; kept unchanged: $ROOT/vendor/KiT" >&2
    exit 1
  fi
  mkdir -p "$ROOT/vendor"
  git clone "$KIT_REPO" "$ROOT/vendor/KiT"
  git -C "$ROOT/vendor/KiT" fetch --depth 1 origin "$KIT_COMMIT" 2>/dev/null || true
  git -C "$ROOT/vendor/KiT" checkout --quiet "$KIT_COMMIT"
  echo "ok    vendor/KiT"
fi

echo "== checkpoint =="
fetch "$CKPT_URL" "$ROOT/ckpt/step_market_284M.pt"
actual="$(sha256 "$ROOT/ckpt/step_market_284M.pt")"
if [[ "$actual" != "$CKPT_SHA256" ]]; then
  echo "ERROR: checkpoint sha256 mismatch" >&2
  echo "  expected $CKPT_SHA256" >&2
  echo "  actual   $actual" >&2
  exit 1
fi
echo "ok    ckpt/step_market_284M.pt ($actual)"

echo "== normalization stats / instruments / trading days =="
for name in stats.json instruments.json trade_dates.csv; do
  fetch "$DATA_URL/$name" "$ROOT/data/$name"
  echo "ok    data/$name ($(sha256 "$ROOT/data/$name"))"
done

echo "== demo parquet =="
for rel in "${DEMO_FILES[@]}"; do
  fetch "$DATA_URL/$rel" "$ROOT/data/$rel"
done

echo
echo "Done. Next:"
echo "  cd kit-service && uv sync && ./scripts/run.sh"
