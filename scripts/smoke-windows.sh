#!/usr/bin/env bash
# Smoke test for the Windows installer, run in CI (smoke-windows.yml) in Git Bash on windows-latest.
#
# 0. The NSIS installer installs silently for the current user (/S, no admin) and puts the app,
#    its sidecars (uv, link, capture, ffmpeg, ffprobe) and resources (backend, web) in place.
# 1. The installed app starts with MNEMOSYNE_SMOKE=1, installs its backend on first launch (the
#    bundled uv), opens a meeting that has Ogg audio and plays it, muted, in WebView2
#    (src/lib/app/smoke.ts, MNEMOSYNE_SMOKE in lib.rs), then exits with the result.
# 2. The app is started again and the meeting is transcribed on the CPU (Parakeet int8 + the onnx
#    diarizer): segments and at least two speakers are expected.
# 3. The silent uninstaller removes the app and keeps the data (docs/plans/2026-12-16-windows.md 5.5).
#
# CI only: it installs into the runner's profile and kills whatever listens on port 8008.
# Usage: scripts/smoke-windows.sh path/to/Mnemosyne_<version>_x64-setup.exe
set -euo pipefail

if [ -z "${CI:-}" ]; then
  echo "smoke-windows.sh installs the app and kills port 8008's listener; it only runs in CI" >&2
  exit 2
fi
case "$(uname -s)" in
  MINGW* | MSYS* | CYGWIN*) ;;
  *) echo "smoke-windows.sh runs in Git Bash on Windows" >&2; exit 2 ;;
esac

# Mixed paths (D:/a/...) work for bash and for the native programs alike (curl, the app).
setup="$(cygpath -m "$(cd "$(dirname "$1")" && pwd)/$(basename "$1")")"
here="$(cd "$(dirname "$0")" && pwd)"
sample="$(cygpath -m "$here/../backend/mnemosyne/samples/sample-meeting.ogg")"
[ -f "$setup" ] || { echo "no installer at $setup" >&2; exit 2; }
[ -f "$sample" ] || { echo "no sample at $sample" >&2; exit 2; }
local_app_data="$(cygpath -m "$LOCALAPPDATA")"

# The runner's temp dir is real disk.
work="$(cygpath -m "$(mktemp -d "$(cygpath -u "${RUNNER_TEMP:-$TEMP}")/mnemosyne-smoke.XXXXXX")")"
api=http://127.0.0.1:8008

# python3 may be the Microsoft Store stub on Windows; take the first one that runs.
PY=""
for candidate in python3 python py; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import json' >/dev/null 2>&1; then
    PY="$candidate"
    break
  fi
done
[ -n "$PY" ] || { echo "no Python to read the API's JSON" >&2; exit 2; }

backend_log() {
  find "$local_app_data" -maxdepth 5 -path '*com.corpetty.mnemosyne*' -name backend.log 2>/dev/null \
    | head -n 1
}
dump_logs() {
  echo "---- app log (last 150 lines)"
  tail -n 150 "$work/app.log" 2>/dev/null || true
  echo "---- app log of the second start (last 100 lines)"
  tail -n 100 "$work/app2.log" 2>/dev/null || true
  local log
  log="$(backend_log)"
  echo "---- backend log ${log:-(none found under $local_app_data)} (last 150 lines)"
  [ -z "$log" ] || tail -n 150 "$log" || true
}
fail() {
  echo "SMOKE FAIL: $1"
  dump_logs
  exit 1
}

# Windows has no lsof: netstat names the listening pid.
port_pids() {
  netstat -ano -p tcp 2>/dev/null | tr -d '\r' \
    | awk '$2 ~ /:8008$/ && $4 == "LISTENING" { print $5 }' | sort -u
}
stop_port() {
  local pid
  for pid in $(port_pids); do
    taskkill //F //T //PID "$pid" >/dev/null 2>&1 || true
  done
}
app=""
cleanup() {
  [ -z "$app" ] || kill "$app" 2>/dev/null || true
  stop_port
}
trap cleanup EXIT

echo "== Install (silent, current user)"
"$setup" /S || fail "the installer exited with $?"
bin=""
for dir in "$local_app_data/Mnemosyne" "$local_app_data/Programs/Mnemosyne"; do
  if [ -f "$dir/mnemosyne.exe" ]; then
    bin="$dir/mnemosyne.exe"
    break
  fi
done
if [ -z "$bin" ]; then
  bin="$(find "$local_app_data" -maxdepth 3 -iname mnemosyne.exe 2>/dev/null | head -n 1)"
fi
[ -n "$bin" ] || fail "no mnemosyne.exe under $local_app_data after the install"
install_dir="$(dirname "$bin")"
echo "Installed in $install_dir:"
ls -la "$install_dir"
# Tauri drops the target triple from sidecar names when it bundles them.
for name in mnemosyne-uv mnemosyne-link mnemosyne-capture ffmpeg ffprobe; do
  [ -f "$install_dir/$name.exe" ] || fail "sidecar $name.exe is not installed"
done
for res in backend/pyproject.toml backend/uv.lock web/index.html; do
  [ -f "$install_dir/$res" ] || fail "resource $res is not installed"
done
"$install_dir/ffmpeg.exe" -hide_banner -filters 2>/dev/null | grep -q ddagrab \
  || fail "the bundled ffmpeg has no ddagrab (screen recording)"

echo "== Launch 1: first start installs the backend, then plays a meeting's Ogg audio"
MNEMOSYNE_SMOKE=1 "$bin" >"$work/app.log" 2>&1 &
app=$!

echo "Waiting for the backend (first launch installs it)..."
for _ in $(seq 1500); do
  curl -sf $api/health >/dev/null && break
  kill -0 "$app" 2>/dev/null || fail "the app exited before its backend came up"
  sleep 1
done
curl -sf $api/health >/dev/null || fail "backend never became healthy"

status=$(curl -s -o "$work/import.json" -w '%{http_code}' -F "file=@$sample" \
  -F name="Smoke test" -F transcribe=false $api/api/audio/import)
[ "$status" = 200 ] || fail "import returned $status: $(cat "$work/import.json")"
sid="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["session"]["id"])' "$work/import.json" | tr -d '\r')"

echo "Waiting for the app to report..."
for _ in $(seq 180); do
  kill -0 "$app" 2>/dev/null || break
  sleep 1
done
kill -0 "$app" 2>/dev/null && fail "no result within 3 minutes"
set +e
wait "$app"
code=$?
set -e
app=""
grep -o 'SMOKE .*' "$work/app.log" || true
[ "$code" -eq 0 ] || fail "the app exited with $code"
if grep -q 'SMOKE ' "$work/app.log"; then
  grep -q 'SMOKE OK' "$work/app.log" || fail "no SMOKE OK line"
else
  # A GUI-subsystem exe may have no usable stdout; exit code 0 comes only from smoke_result(ok).
  echo "::warning::the app printed no SMOKE line (stdout not captured); exit code 0 taken as OK"
fi

echo "== Launch 2: transcribe the meeting on the CPU"
# The backend ends with the app (Job Object in the shell); give it a moment, then say if it did not.
for _ in $(seq 30); do
  [ -z "$(port_pids)" ] && break
  sleep 1
done
if [ -n "$(port_pids)" ]; then
  echo "::warning::the backend still listened on 8008 30 s after the app exited; killing it"
  stop_port
fi
"$bin" >"$work/app2.log" 2>&1 &
app=$!
for _ in $(seq 300); do
  curl -sf $api/health >/dev/null && break
  kill -0 "$app" 2>/dev/null || fail "the app exited before its backend came up (second start)"
  sleep 1
done
curl -sf $api/health >/dev/null || fail "backend never became healthy (second start)"

curl -sf -X POST $api/api/sessions/"$sid"/transcribe -o "$work/job.json" \
  || fail "starting the transcription failed"
job="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$work/job.json" | tr -d '\r')"
echo "Transcribing (job $job; the first run downloads the models)..."
state=""
for _ in $(seq 1500); do
  curl -sf $api/api/jobs/"$job" -o "$work/job.json" || fail "job $job not readable"
  state="$("$PY" -c 'import json,sys; j=json.load(open(sys.argv[1])); print(j["status"], j.get("message",""), j.get("error") or "")' "$work/job.json" | tr -d '\r')"
  case "$state" in completed* | failed* | cancelled*) break ;; esac
  sleep 2
done
echo "Job: $state"
case "$state" in completed*) ;; *) fail "the transcription did not complete: $state" ;; esac

curl -sf $api/api/sessions/"$sid" -o "$work/session.json" || fail "reading the meeting failed"
"$PY" - "$work/session.json" <<'PY' || fail "the transcript is not what was expected"
import json, sys
t = json.load(open(sys.argv[1], encoding="utf-8"))["transcript"]
speakers = {s["speaker"] for s in t}
print(f"{len(t)} segments, speakers: {sorted(speakers)}")
if not t:
    sys.exit("no segments")
if len(speakers) < 2:
    sys.exit(f"expected at least 2 speakers, got {len(speakers)}")
PY

data="$(dirname "$(backend_log)")"
data="$(dirname "$data")" # <data>/logs/backend.log -> <data>
kill "$app" 2>/dev/null || true
wait "$app" 2>/dev/null || true
app=""
for _ in $(seq 30); do
  [ -z "$(port_pids)" ] && break
  sleep 1
done
stop_port

echo "== Uninstall (silent): the app goes, the data stays"
uninstaller="$install_dir/uninstall.exe"
[ -f "$uninstaller" ] || fail "no uninstall.exe in $install_dir"
# NSIS copies its uninstaller to %TEMP% and returns at once; wait for the app to go.
"$uninstaller" /S || fail "the uninstaller exited with $?"
for _ in $(seq 120); do
  [ -f "$bin" ] || break
  sleep 1
done
[ -f "$bin" ] && fail "mnemosyne.exe is still there 2 minutes after the uninstall"
if [ -n "$data" ] && [ "$data" != . ]; then
  [ -d "$data" ] || fail "the uninstaller removed the data at $data"
  echo "Data kept at $data"
fi
echo "Smoke test passed"
