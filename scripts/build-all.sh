#!/bin/bash
# Called by Tauri's beforeBuildCommand. Produces everything the bundle needs.
# Runs on Linux, macOS and Windows (Git Bash; Tauri runs beforeBuildCommand through cmd, which
# finds bash on the runner's PATH).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
# shellcheck source=platform.sh
source "$SCRIPT_DIR/platform.sh"

echo "--- Frontend ---"
(cd "$PROJECT_ROOT" && pnpm build)
# The same web app, served by the backend to a team on the network (services/team_host.py).
rm -rf "$PROJECT_ROOT/src-tauri/resources/web"
mkdir -p "$PROJECT_ROOT/src-tauri/resources"
cp -r "$PROJECT_ROOT/build" "$PROJECT_ROOT/src-tauri/resources/web"

echo "--- Backend sources ---"
bash "$SCRIPT_DIR/stage-backend.sh"

echo "--- uv sidecar ---"
bash "$SCRIPT_DIR/fetch-uv.sh"

# macOS and Windows bundle ffmpeg and record through the capture sidecar (Core Audio, WASAPI);
# Linux uses the system ffmpeg and pw-record.
if is_macos || is_windows; then
  echo "--- ffmpeg and ffprobe sidecars ---"
  bash "$SCRIPT_DIR/fetch-ffmpeg.sh"
  echo "--- audio capture sidecar ---"
  bash "$SCRIPT_DIR/build-capture.sh"
fi

echo "--- remote-access sidecar ---"
bash "$SCRIPT_DIR/build-link.sh"
