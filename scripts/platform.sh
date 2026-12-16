#!/bin/bash
# Sourced by the build scripts: what this machine is, in the names Tauri's sidecars use.
#   TRIPLE  rustc's host triple (x86_64-unknown-linux-gnu, aarch64-apple-darwin, x86_64-pc-windows-msvc)
#   EXE     ".exe" on Windows (Git Bash on windows-latest), else empty
#   is_windows / is_macos  true or false
is_windows() {
  case "$(uname -s)" in
    MINGW* | MSYS* | CYGWIN*) return 0 ;;
  esac
  [ "${OS:-}" = "Windows_NT" ]
}
is_macos() { [ "$(uname -s)" = "Darwin" ]; }

# rustc on Windows may end its lines with CR; a triple with a CR in it names no file.
# Empty when there is no rustc (fetch-ffmpeg.sh on Linux needs none).
TRIPLE="$(rustc -vV 2>/dev/null | sed -n 's/^host: //p' | tr -d '\r' || true)"
EXE=""
if is_windows; then EXE=".exe"; fi

# sha256sum is GNU (Linux, Git Bash); macOS ships shasum.
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}
