#!/bin/bash
# Download the pinned uv release as a Tauri sidecar binary.
# Output: src-tauri/binaries/mnemosyne-uv-<target-triple>[.exe]
# The checksum is the release's own <asset>.sha256.
set -euo pipefail

UV_VERSION="${UV_VERSION:-0.10.4}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# shellcheck source=platform.sh
source "$SCRIPT_DIR/platform.sh"
OUT_DIR="$PROJECT_ROOT/src-tauri/binaries"
OUT="$OUT_DIR/mnemosyne-uv-$TRIPLE$EXE"

if [ -x "$OUT" ] && "$OUT" --version 2>/dev/null | grep -q " $UV_VERSION"; then
  echo "uv $UV_VERSION sidecar already present: $OUT"
  exit 0
fi

# Windows builds are zips with uv.exe at the top; the others tarballs with a uv-<triple>/ folder.
if is_windows; then
  ASSET="uv-$TRIPLE.zip"
else
  ASSET="uv-$TRIPLE.tar.gz"
fi
BASE="https://github.com/astral-sh/uv/releases/download/$UV_VERSION"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "Downloading uv $UV_VERSION for $TRIPLE..."
curl -fsSL -o "$TMP/$ASSET" "$BASE/$ASSET"
curl -fsSL -o "$TMP/$ASSET.sha256" "$BASE/$ASSET.sha256"
ACTUAL="$(sha256_of "$TMP/$ASSET")"
EXPECTED="$(cut -d' ' -f1 "$TMP/$ASSET.sha256" | tr -d '\r')"
if [ "$ACTUAL" != "$EXPECTED" ]; then
  echo "uv checksum mismatch for $ASSET: expected $EXPECTED, got $ACTUAL" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
if is_windows; then
  unzip -q -o "$TMP/$ASSET" -d "$TMP/uv"
  cp "$(find "$TMP/uv" -name uv.exe | head -n 1)" "$OUT"
else
  tar -xzf "$TMP/$ASSET" -C "$TMP"
  cp "$TMP/uv-$TRIPLE/uv" "$OUT"
fi
chmod +x "$OUT"
echo "Wrote $OUT ($("$OUT" --version))"
