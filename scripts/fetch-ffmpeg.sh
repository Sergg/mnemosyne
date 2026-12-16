#!/bin/bash
# Download pinned static ffmpeg and ffprobe builds as Tauri sidecar binaries (macOS Apple silicon
# and Windows x64). Linux uses the system ffmpeg, so there this script does nothing.
# Output: src-tauri/binaries/ffmpeg-<target-triple>[.exe] and ffprobe-<target-triple>[.exe]
#
# macOS: https://ffmpeg.martin-riedl.de/ release builds (version below); the SHA-256 values are the
#   ones the site publishes next to each zip (<url>.sha256), copied here so a changed download fails
#   the build.
# Windows: gyan.dev's "essentials" release build from its GitHub mirror (GyanD/codexffmpeg, tag =
#   the FFmpeg version; a release tag, not a dated git build, so it stays). It has what the app uses:
#   libx264, nvenc, qsv (libvpl), amf, the ddagrab screen grabber (d3d11) and libopus. The SHA-256 is
#   the release asset's `digest` (GitHub API: repos/GyanD/codexffmpeg/releases/tags/<version>).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# shellcheck source=platform.sh
source "$SCRIPT_DIR/platform.sh"
OUT_DIR="$PROJECT_ROOT/src-tauri/binaries"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$OUT_DIR"

check_sha256() { # <file> <expected>
  local got
  got="$(sha256_of "$1")"
  if [ "$got" != "$2" ]; then
    echo "$(basename "$1") checksum mismatch: expected $2, got $got" >&2
    exit 1
  fi
}

if is_windows; then
  FFMPEG_VERSION="9.1"
  ASSET="ffmpeg-$FFMPEG_VERSION-essentials_build.zip"
  URL="https://github.com/GyanD/codexffmpeg/releases/download/$FFMPEG_VERSION/$ASSET"
  ZIP_SHA256="b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
  TRIPLE="x86_64-pc-windows-msvc"
  ffmpeg_out="$OUT_DIR/ffmpeg-$TRIPLE.exe"
  ffprobe_out="$OUT_DIR/ffprobe-$TRIPLE.exe"
  if [ -x "$ffmpeg_out" ] && [ -x "$ffprobe_out" ] \
    && "$ffmpeg_out" -version 2>/dev/null | head -n 1 | grep -q "version $FFMPEG_VERSION"; then
    echo "ffmpeg $FFMPEG_VERSION sidecars already present: $ffmpeg_out"
    exit 0
  fi
  echo "Downloading ffmpeg $FFMPEG_VERSION (gyan.dev essentials) for $TRIPLE..."
  curl -fsSL -o "$TMP/$ASSET" "$URL"
  check_sha256 "$TMP/$ASSET" "$ZIP_SHA256"
  unzip -q -o "$TMP/$ASSET" -d "$TMP/ffmpeg"
  for name in ffmpeg ffprobe; do
    src="$(find "$TMP/ffmpeg" -path "*/bin/$name.exe" | head -n 1)"
    [ -n "$src" ] || { echo "no bin/$name.exe in $ASSET" >&2; exit 1; }
    cp "$src" "$OUT_DIR/$name-$TRIPLE.exe"
    echo "Wrote $OUT_DIR/$name-$TRIPLE.exe ($("$OUT_DIR/$name-$TRIPLE.exe" -version | head -n 1))"
  done
  exit 0
fi

if ! is_macos || [ "$(uname -m)" != "arm64" ]; then
  echo "fetch-ffmpeg: not macOS arm64 or Windows, nothing to do (Linux uses the system ffmpeg)"
  exit 0
fi

FFMPEG_VERSION="9.0.2"
BASE="https://ffmpeg.martin-riedl.de/download/macos/arm64/1789931890_$FFMPEG_VERSION"
FFMPEG_SHA256="c8ed4c4e6978a03c485edbfe4e0a5dc2380f8a30bba5150531b31b094492d924"
FFPROBE_SHA256="fcbe839537485eaee7a7a8bc5cbc0f90d53617e80943e8a5b2e31cb851197ea6"
TRIPLE="aarch64-apple-darwin"

fetch() { # <name> <expected sha256 of the zip>
  local name="$1" want="$2" out="$OUT_DIR/$1-$TRIPLE"
  if [ -x "$out" ] && "$out" -version 2>/dev/null | head -n 1 | grep -q "version $FFMPEG_VERSION"; then
    echo "$name $FFMPEG_VERSION sidecar already present: $out"
    return 0
  fi
  echo "Downloading $name $FFMPEG_VERSION for $TRIPLE..."
  curl -fsSL -o "$TMP/$name.zip" "$BASE/$name.zip"
  check_sha256 "$TMP/$name.zip" "$want"
  mkdir -p "$TMP/$name"
  unzip -q -o "$TMP/$name.zip" -d "$TMP/$name"
  cp "$TMP/$name/$name" "$out"
  chmod +x "$out"
  # A downloaded file carries the quarantine flag; drop it so the build can run it.
  xattr -d com.apple.quarantine "$out" 2>/dev/null || true
  echo "Wrote $out ($("$out" -version | head -n 1))"
}

fetch ffmpeg "$FFMPEG_SHA256"
fetch ffprobe "$FFPROBE_SHA256"
