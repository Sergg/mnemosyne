#!/bin/bash
# Build the audio capture sidecar (capture/) as a Tauri sidecar binary. Used by the app on macOS
# (Core Audio) and Windows (WASAPI); Linux records with pw-record, but it builds anywhere.
# Output: src-tauri/binaries/mnemosyne-capture-<target-triple>[.exe]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# shellcheck source=platform.sh
source "$SCRIPT_DIR/platform.sh"
OUT_DIR="$PROJECT_ROOT/src-tauri/binaries"
OUT="$OUT_DIR/mnemosyne-capture-$TRIPLE$EXE"

cargo build --release --locked --manifest-path "$PROJECT_ROOT/capture/Cargo.toml"
mkdir -p "$OUT_DIR"
cp "$PROJECT_ROOT/capture/target/release/mnemosyne-capture$EXE" "$OUT"
chmod +x "$OUT"
echo "Wrote $OUT ($(du -h "$OUT" | cut -f1))"
