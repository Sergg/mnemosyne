# mnemosyne-capture

Audio capture sidecar. It keeps `pw-record`'s contract with the backend (see
`backend/mnemosyne/audio/capture.py`), so the live transcript, level meters, capture health,
recovery and the Opus conversion do not change. On macOS it is what records (Core Audio: the
microphone and, through a process tap, the system's output), on Windows too (WASAPI: the
microphone and, through process loopback, the system's output); Linux records with `pw-record`.
Design: `docs/plans/2026-11-09-macos.md` ("The capture sidecar"), Windows in
`docs/plans/2026-12-16-windows.md` §5.2.

```bash
cargo test                                   # on any OS: the WAV writer, resampler and fake sources
cargo run -- record --fake tone out.wav      # a 440 Hz tone, in real time; Ctrl-C stops it cleanly
cargo run -- devices                         # JSON, the backend's AudioDevice shape ([] without a real source)
cargo run -- doctor                          # JSON: version, os, what can be recorded here
cargo run -- apps                            # JSON: processes capturing audio input (macOS, Windows; exit 2 elsewhere)
```

## record

```
mnemosyne-capture record --target <uid|endpoint id|system> [--voice-processing] [--rate 48000] [--channels 1]
                         [--log <file>] [--stdin-stop] <out.wav>
mnemosyne-capture record --fake <tone[:hz]|silence|file:<path.wav>> [...] <out.wav>
```

- The file starts with the 44-byte header the backend's `wav_header()` writes (RIFF and data
  sizes 0xFFFFFFFF), then 16-bit little-endian mono PCM, written about every 100 ms. Every 5 s the
  two sizes are rewritten to what is in the file, so a recorder killed outright leaves a valid
  WAV; `services/recovery.py` `repair_wav` finishes the job.
- SIGTERM, SIGINT (or end of stdin with `--stdin-stop`) writes the final sizes and exits 0. The
  backend sends SIGTERM and kills after 5 s. On Windows, where there is no SIGTERM, the sidecar
  creates a manual-reset named event `Local\mnemosyne-stop-<its pid>` before it opens the source
  and a thread waits on it; the backend sets it (`backend/mnemosyne/procs.py` `request_stop`) and
  the recording ends the same way. Ctrl+C / Ctrl+Break still work; TerminateProcess (the
  backend's kill) leaves the file as the last 5-second size rewrite had it.
- Whatever the source's rate, the output is one fixed rate (default 48 kHz; rubato's FFT
  resampler), downmixed to mono. A source may change rate mid-recording (AirPods opening the
  microphone): the old run is drained, the new one resampled, the file stays one WAV.
- Exit codes: 0 stopped or the source ended, 1 the source failed or disappeared (what was
  recorded is kept, with valid sizes), 2 usage or not supported on this system.
- `--log` appends `<UTC time> <event> key=value ...` lines: `started`, `input`, `rate_change`,
  every 60 s `stats` (buffers and exact-zero buffers per source) plus `digital_silence` when a
  whole interval was zero, `error`, `stopped`.

## macOS (`src/macos/`)

- `devices`: Core Audio's devices. `id` is the AudioObjectID, `name` the device UID (stable
  across reboots and replugging: it is what the UI saves and what `--target` takes),
  `description` the device's name. Each device with input channels is an `Audio/Source`;
  `default` marks the system's default input. Output devices are not listed: the system's audio
  is recorded only as a whole, by the one `Audio/Sink`, which comes first: `{id: 1, name: "system", description: "System
  audio (all apps)", media_class: "Audio/Sink"}` (1 is kAudioObjectSystemObject, never a real
  device). Listing needs no permission.
- `--target <uid>`: the microphone, a cpal input stream owned by a thread of its own (cpal
  streams stay on the thread that made them). cpal ends the stream when the device's rate
  changes (AirPods switching to the hands-free profile when a call opens the mic): the stream
  is opened again at the new rate and the file sees a `rate_change`. A device that is away for
  more than about 5 s (25 tries, 200 ms apart) ends the recording with exit 1 and an `error`
  line. The microphone permission is asked when the stream starts.
- `--target <uid> --voice-processing`: the microphone through Apple's voice processing
  (`src/macos/vpio.rs`), the echo cancellation the backend uses while `echo_cancel` is on: a
  `kAudioUnitSubType_VoiceProcessingIO` AudioUnit in place of cpal. It removes what the Mac plays
  (the far end of a call on laptop speakers) from the microphone and turns noise down. Setup:
  `kAudioOutputUnitProperty_EnableIO` on for the input (element 1) and the output (element 0; VPIO
  is full duplex, the output's render callback hands it silence flagged `OutputIsSilence`, as
  Chromium's VPIO input does), `kAudioOutputUnitProperty_CurrentDevice` = the microphone on
  element 1 and the default output (the echo reference) on element 0, Float32 mono at the unit's
  device-side rate on the input element's output scope (and the output element's input scope),
  `kAUVoiceIOProperty_VoiceProcessingEnableAGC` = 0 so levels stay those of the plain mic, and
  `kAUVoiceIOProperty_OtherAudioDuckingConfiguration` = {no advanced ducking, `Min`} (global
  scope, element 0, macOS 14+) so the Mac's other sound is not turned down; a `note` line says
  `rate`, `output`, `agc` and `ducking` (`unavailable:<status>` where it could not be set). The
  input callback renders into a buffer of its own (one allocation per callback, as mic.rs) and
  sends it down the same channel. The unit is built again (old one disposed of first: one voice
  processor per process) when the default output device changes, and when nothing arrives for
  3 s (a Bluetooth profile switch; at most three times in a row, then it waits, as the tap does);
  the new rate gives a `rate_change`. A device away for about 5 s ends the recording with exit 1
  and an `error` line. Refused (exit 2)
  with `--fake` (clap conflict), with `--target system`, and anywhere but macOS.
- `--target system`: a **global** process tap (`CATapDescription
  initStereoGlobalTapButExcludeProcesses` with an empty list: every process, whichever output
  device it plays to, so switching to AirPods mid-call keeps the far end), private and unmuted,
  read through a private aggregate device (tap list with drift compensation, tap auto-start,
  the default output device as main sub-device when there is one) whose IOProc hands the
  buffers over. When the default output device changes, or nothing arrives for 10 s, the tap
  and the aggregate are built again (a `note` line). The "System Audio Recording Only"
  permission is checked when the IOProc is **created** on the tap's aggregate device
  (`AudioDeviceCreateIOProcID`), not when the tap is made: on the hosted runner (macOS 15.8.2,
  no grant, nobody to click) the tap and the aggregate device are created in 80 ms and that
  call never returns, while an IOProc on a tap-less aggregate returns in 20 ms. So `record
  --target system` opens no file until the prompt is answered. A denied tap delivers exact
  zeros that look like silence, which the `stats` and `digital_silence` log lines make
  visible. `MNEMOSYNE_CAPTURE_TRACE=1` prints each Core Audio step with its time. The aggregate device and the tap are destroyed on
  stop and on SIGTERM (the source is dropped before the process exits); they belong to this
  process's HAL client, so coreaudiod drops them with the client when the process is killed
  outright (expected; to be confirmed on a real Mac).
- `doctor` adds `macos_version`, `mic_authorization` (not_determined, restricted, denied,
  authorized), `default_input` / `default_output` (id, uid, name, rate), `taps_supported`,
  `voice_processing` (the VoiceProcessingIO unit exists; `false` on other systems) and
  `sources: ["fake", "device", "system"]`.
- `apps` (auto-record, backend/mnemosyne/audio/streams.py): Core Audio's process objects
  (`kAudioHardwarePropertyProcessObjectList`) whose `kAudioProcessPropertyIsRunningInput` is
  set, as `[{pid, bundle_id, name}]` (`name` is the executable's file name from `proc_pidpath`;
  `bundle_id` is "" without a bundle), without the sidecar's own pid. Browsers show up as their
  helpers (`com.google.Chrome.helper`, `com.apple.WebKit.GPU`); the backend names them. Needs no
  permission.
- `--log` gets `note` lines from the sources (`source=mic stream_ended=...`,
  `source=system reason=default_output_changed output=...`).

Crates (pinned): cpal 0.18.2, objc2 0.6.5, objc2-audio-toolbox / -core-audio / -core-audio-types /
-core-foundation / -foundation 0.3.2 (what cpal 0.18 itself uses; its
`host/coreaudio/macos/loopback.rs`, insidegui/AudioCap and makeusabrew/audiotee are the
references). `cargo check --target aarch64-apple-darwin` type-checks it on Linux once
`rustup target add aarch64-apple-darwin` is done (no SDK needed); only the macOS CI job links
and runs it. Hosted runners have no TCC grants and maybe no audio device, so the macOS tests
only check shapes and that the tap either opens, fails with a clear error, or waits at the
permission step after the tap and the aggregate device were made (the test prints probes of
where an IOProc waits).

## Windows (`src/windows/`)

Windows 10 22H2 and 11, x64. Raw WASAPI through Microsoft's `windows` crate (no cpal: the
loopback paths need it anyway, and one capture loop serves every source). Every COM object lives
on the source's own thread (MTA); streams are shared mode with a 200 ms buffer, read every 10 ms.

- `devices`: `{id: 1, name: "system", description: "System audio (all apps)", media_class:
  "Audio/Sink"}` first, then every active input endpoint as an `Audio/Source` and every active
  output endpoint as an `Audio/Sink`. `name` is the endpoint id string
  (`{0.0.1.00000000}.{guid}` for inputs, `{0.0.0.00000000}.{guid}` for outputs), stable across
  reboots: what the UI saves and `--target` takes. `description` is the FriendlyName ("Microphone
  (Realtek(R) Audio)"). `id` is a 31-bit FNV-1a hash of the endpoint id (Windows has no integer
  ids; never 0 or 1, a collision takes the next number), so it is stable too. `default` marks the
  default input and the default output (console role). `is_monitor` and `is_echo_cancelled` are
  false.
- `--target <input endpoint id>`: the microphone, a shared-mode capture stream at the endpoint's
  mix format (float32, s16, s24, s32, u8 or float64, any channel count, downmixed and resampled
  to 48 kHz as on the Mac). When the endpoint goes away or changes format (a Bluetooth headset
  switching to the hands-free profile) WASAPI answers `AUDCLNT_E_DEVICE_INVALIDATED`: the stream is
  opened again (`note source=mic stream_ended=... reopened=true format=...`, then `rate_change`),
  for up to about 5 s (25 tries, 200 ms apart), after which the recording ends with exit 1. A
  microphone the privacy settings block delivers silence, which `stats` / `digital_silence` show.
- `--target system`: **process loopback** (`ActivateAudioInterfaceAsync` on
  `VAD\Process_Loopback`, `PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE` on the sidecar's own
  pid): every process's audio whichever output device it plays to, so switching to a headset
  mid-call keeps the far end. Format chosen by us (48 kHz stereo float32, else s16, converted by
  WASAPI). It exists from build 20348 (Windows 11). Where it does not open (Windows 10 22H2 is
  19045), the fallback is the **classic loopback** of the default output endpoint
  (`AUDCLNT_STREAMFLAGS_LOOPBACK`), polled every 500 ms for a new default and opened again on it
  (`note source=system reason=default_output_changed output="..."`); a process loopback that fails
  25 times in a row mid-recording falls back the same way. With no output device at all it records
  silence and keeps looking. `MNEMOSYNE_CAPTURE_LOOPBACK=output` forces the fallback (to test it on
  Windows 11). The first `note` line says which: `capture=process_loopback` or
  `capture=output_loopback` (with the `reason` process loopback did not open).
- `--target <output endpoint id>`: that output's classic loopback; away for about 5 s = exit 1.
- Silence on the timeline (`src/windows/timeline.rs`): loopback hands over **no packets** while
  nothing plays and none while a device is opened again, where the Mac's tap delivers zeros. So
  after 150 ms without packets the sidecar writes silence up to 150 ms behind now, and a packet
  that follows a hole in the packets' own QPC timestamps gets the missing silence before it. The
  file grows in real time and stays as long as the recording, and mic and system files line up.
  Nothing is inserted while audio flows (no clicks from clock drift; the drift is caught up in the
  next quiet stretch). Silence counts as zero buffers in `stats`.
- `doctor` adds `windows_version` ("10.0.19045.5371"), `windows_build`, `windows_display_version`
  ("22H2"), `windows_product` (the registry's ProductName, which says "Windows 10" on 11 too),
  `process_loopback` (it was opened and started just now), `process_loopback_error`,
  `process_loopback_expected` (build >= 20348), `taps_supported` (= `process_loopback`),
  `mic_authorization` (authorized, denied or unknown, from the privacy switches) with the raw
  `mic_consent` {machine, user, desktop_apps} (`ConsentStore\microphone` `Value` under HKLM and
  HKCU, and HKCU's `NonPackaged\Value`, "Allow" or "Deny"), `default_input` / `default_output`
  ({id, uid, name, rate, channels, format, format_error}) and `sources: ["fake", "device",
  "system"]`, `real_capture: true`, `voice_processing: false`.
- `apps`: the audio sessions on every active capture endpoint (`IAudioSessionManager2`, as the
  volume mixer reads them; the system-sounds session skipped) whose state is active, as `[{pid,
  bundle_id, name}]` where `bundle_id` and `name` are both the executable's file name
  (`Zoom.exe`, `ms-teams.exe`, `Teams.exe`, `chrome.exe`, `msedge.exe`, `firefox.exe`; "" when
  the process cannot be opened). The backend (`audio/streams.py`) tells a Windows entry by the
  ".exe". Needs no permission.
- `--voice-processing` is refused (exit 2), as everywhere but macOS.

Crates (pinned): `windows` / `windows-core` 0.62.2 (the version cpal 0.18.2 uses).
`cargo check --target x86_64-pc-windows-msvc` and `cargo clippy` with that target type-check it
on Linux once `rustup target add x86_64-pc-windows-msvc` is done (no MSVC needed); only a
Windows CI job links and runs it. The pure parts (`format.rs`: WASAPI sample formats to f32,
`timeline.rs`, `info.rs`: endpoint ids, device ids, the privacy switches, version text, the stop
event's name) build and are tested on every OS. Hosted runners have no audio devices, so the
Windows tests check shapes, the stop event, a bogus endpoint's error and the fake sources; real
capture (microphone, both loopbacks, a device switch, a Bluetooth profile switch) needs a real PC.

Fake sources (every OS) are for tests: `--fake-fast` (no real-time pacing), `--fake-duration`,
`--fake-switch-rate-after 2s:16000`, `--fake-vanish-after 1s`, `--fake-rate`, `--fake-channels`.
Hidden: `--size-interval-ms`, `--stats-interval-ms`.

`backend/tests/test_capture_sidecar.py` drives the built binary (set `MNEMOSYNE_CAPTURE_BIN`, or
build it so `capture/target/debug` has it).
