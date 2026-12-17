# Mnemosyne on Windows

Test builds for Windows 10 22H2 and Windows 11 (x64). The first half is for someone trying a build; the
second is the checklist to go through on every build. The plan and its reasons are in
[plans/2026-12-16-windows.md](plans/2026-12-16-windows.md).

## Trying a test build

### Requirements

- Windows 11, or Windows 10 22H2 (build 19045), 64-bit (x64). Windows on ARM is not built.
- About 3 GB of free disk (the engine and the speech models), and an internet connection on first launch.
- No administrator rights are needed: the app installs for the current user only.

### Where builds come from

Builds are on the [release page](https://github.com/corpetty/mnemosyne/releases): download
`Mnemosyne_<version>_x64-setup.exe`. Once installed, the app offers updates itself. Pull-request builds are
kept for 7 days as the `mnemosyne-windows-setup` artifact of a "Smoke test (Windows)" run; you are sent the
link when needed.

### Install

1. Run `Mnemosyne_<version>_x64-setup.exe`.
2. Test builds are not signed, so SmartScreen says "Windows protected your PC". Click **More info**, then
   **Run anyway**. Some antivirus programs also stop the helper programs (`mnemosyne-capture.exe`,
   `mnemosyne-link.exe`, `mnemosyne-uv.exe`): allow them, or add `%LOCALAPPDATA%\Mnemosyne` and
   `%LOCALAPPDATA%\Mn` to the exclusions while testing.
3. On Windows 10 without Microsoft Edge WebView2, the installer fetches it first.
4. The first launch installs the engine (Python and its packages) into `%LOCALAPPDATA%\Mn` for a few minutes.
   Let it finish, then go through the setup.

Uninstalling keeps your meetings (`%LOCALAPPDATA%\com.corpetty.mnemosyne`) unless you tick the box to
delete app data (then the engine in `%LOCALAPPDATA%\Mn` goes too).

### Permissions

| Setting | Where | Why |
|---|---|---|
| Microphone access | Settings → Privacy & security → Microphone: "Microphone access" and "Let desktop apps access your microphone" both on | your voice |
| Firewall | asked by Windows Defender Firewall the first time you share with your team or use remote access | your other computers and teammates reaching this one |

System audio (the other people on a call) needs no permission. If your microphone level stays flat, look at
the privacy setting first: Copy diagnostics (Settings → About) says when Windows blocks it.

### What works in this build

- Recording: your microphone and the system audio in separate tracks, live transcript, recovery after a
  crash. On Windows 11 the system audio is taken from all apps but Mnemosyne itself and follows you when you
  switch to a headset; on Windows 10 it is taken from the default output device and re-opened when the
  default changes (a short silence at the switch).
- Transcription on the CPU with Parakeet, or Phonon-2 for English (installed on demand, CPU), speakers with
  the onnx diarizer and voice profiles. With an NVIDIA GPU, the GPU support offered in setup adds WhisperX,
  pyannote and Nemotron (live speakers included; attention runs through PyTorch's SDPA, there is no Triton on
  Windows).
- Echo cancellation: Windows' own Voice Capture DSP on the recorded microphone (also suppresses noise),
  like Apple's voice processing on a Mac. How well it works depends on the sound card's driver: test with
  speakers, not headphones.
- Narration voices (Qwen3-TTS, KittenTTS), installed on demand; CUDA when an NVIDIA GPU answers.
- Summaries: cloud providers, Ollama, a server on your network, the built-in model.
- Screen video of one window (Windows.Graphics.Capture through ffmpeg's `gfxcapture`; Windows 10 may draw a
  yellow border around it), one monitor or all monitors, key frames.
- Obsidian, Google Drive, projects, library sync and remote access with your other computers.
- Calendar: "This computer's calendars" reads classic Outlook (each mailbox's default calendar, through
  Outlook's COM interface; Outlook is started for the read and closed again if it was not running). The new
  Outlook has no such interface: use a private ICS link there, or "Google Calendar (sign in)" for a Google
  account (every OS; the Google Calendar API turned on in the app's Google Cloud project).

Not on Windows yet: separate noise suppression (DeepFilterNet; the echo canceller's own suppression is
there), Windows on Arm for Phonon-2 and narration voices, and encryption at rest (the database cannot be encrypted on Windows yet, so the whole
setting is off there; BitLocker protects the disk meanwhile).

## Checklist for each build

Go through it on a real PC and send the results with Copy diagnostics attached.

1. Install from the setup exe without admin rights; setup installs the engine; transcribe the sample meeting.
2. A 1–2 hour call in Zoom, Teams and Google Meet (Chrome or Edge), without headphones: your microphone and
   the others in separate tracks, live transcript, speakers, a summary after stopping.
3. Mid-call, switch the output to a Bluetooth headset: the others keep being recorded.
4. During a recording, end `mnemosyne.exe` in Task Manager: the recording goes on; start the app again
   within 15 minutes and it takes the recording over.
5. Sleep / close the lid during a recording: the PC does not sleep while recording; after a forced sleep
   the meeting is recovered.
6. Record the screen of one monitor and of all monitors, with key frames.
7. Export to an Obsidian vault on another drive (`D:\Obsidian\Work`), with Cyrillic in meeting and project
   names, and with a Windows user name in Cyrillic (`C:\Users\Сергей`).
8. Update over the previous build with the in-app updater: nothing lost, no admin prompt.
9. Pair with a Linux computer and sync the library both ways.
10. Sign out of Windows during a recording: on the next start the meeting is recovered.

## For the maintainer

- Signing: test builds are unsigned (plan §11.2). For a public release use Azure Trusted Signing (or an OV
  certificate); sign the installer, `mnemosyne.exe` and every sidecar (`mnemosyne-uv`, `mnemosyne-link`,
  `mnemosyne-capture`, `ffmpeg`, `ffprobe`). The release workflow has a placeholder step for it.
- The updater entry is `windows-x86_64` in `latest.json`, the NSIS setup exe signed with the Tauri key.
- Where things are: the app `%LOCALAPPDATA%\Mnemosyne`; the venv `%LOCALAPPDATA%\Mn\venv` (short:
  MAX_PATH) and uv's Python `%LOCALAPPDATA%\Mn\python`; data `%LOCALAPPDATA%\com.corpetty.mnemosyne\data`
  (backend log `data\logs\backend.log`, capture log `data\logs\capture.log`); the backend, web app and
  sidecars run from `%LOCALAPPDATA%\com.corpetty.mnemosyne\runtime\<version>`; config
  `%APPDATA%\com.corpetty.mnemosyne\config.toml`.
- Which system-audio path a recording used is the first `note` line of `capture.log`
  (`capture=process_loopback`, or `capture=output_loopback reason=...`). `MNEMOSYNE_CAPTURE_LOOPBACK=output`
  forces the Windows 10 path on Windows 11, to test it.
- Stopping children: there are no signals on Windows. The backend, the capture sidecar, the screen recorder
  and link each wait on the named event `Local\mnemosyne-stop-<pid>` (backend/mnemosyne/procs.py); the shell
  first asks `POST /api/system/shutdown`, then sets the event, then ends the process tree after 10 s.
- Mnemosyne's own playback is recorded with the system audio (the loopback leaves out only the capture
  sidecar), as on the Mac.
