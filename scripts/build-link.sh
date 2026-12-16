#!/bin/bash
# Build the remote-access sidecar (link/, iroh) as a Tauri sidecar binary.
# Output: src-tauri/binaries/mnemosyne-link-<target-triple>[.exe]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# shellcheck source=platform.sh
source "$SCRIPT_DIR/platform.sh"
OUT_DIR="$PROJECT_ROOT/src-tauri/binaries"
OUT="$OUT_DIR/mnemosyne-link-$TRIPLE$EXE"

cargo build --release --locked --manifest-path "$PROJECT_ROOT/link/Cargo.toml"
mkdir -p "$OUT_DIR"
cp "$PROJECT_ROOT/link/target/release/mnemosyne-link$EXE" "$OUT"
chmod +x "$OUT"
echo "Wrote $OUT ($(du -h "$OUT" | cut -f1))"
