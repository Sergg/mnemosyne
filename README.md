# Nadezhda

**Meeting recorder and notes: recording, transcription and summaries, on your own computer.**

[![CI](https://github.com/Sergg/mnemosyne/actions/workflows/ci.yml/badge.svg)](https://github.com/Sergg/mnemosyne/actions/workflows/ci.yml)

Nadezhda records your calls and meetings (your microphone and the other side's audio, on separate
tracks), transcribes them while they happen, tells the speakers apart, summarizes them with the LLM
you choose and keeps everything searchable: decisions, action items, notes, key frames from the
screen. It runs locally on Linux, Windows and macOS. Nothing leaves your machine unless you send it.

## The name

Nadezhda (Надежда) means "hope". She follows **Vera** ("faith"), our corporate agent: Vera, Nadezhda
and, one day, Lyubov.

Nadezhda is based on [Mnemosyne](https://github.com/corpetty/mnemosyne) by Corey Petty, released under
the MIT license (see [License](#license)). The rename is in progress: the app's commands, packages,
data folders and environment variables are still called `mnemosyne` (for example `mnemosyne --toggle`,
`~/.local/share/com.corpetty.mnemosyne/`, `MNEMOSYNE_*`), and this README uses those names until the
code is renamed too.

## What it does

**Recording**
- Microphone and system audio captured separately, so your own words are labelled with your name and
  only the remote side is diarized; level meters, a capture self-test, recovery after a crash.
- Echo cancellation: PipeWire's WebRTC canceller on Linux (with optional DeepFilterNet noise
  suppression), Apple's voice processing on a Mac, Windows' Voice Capture DSP on Windows.
- Auto-record when a call starts, stop after long silence, a tray icon and a global shortcut.
- Screen video beside the audio (a window, a monitor or all monitors) and key frames with OCR.

**Transcription and speakers**
- A live transcript a few seconds behind speech, with live speaker labels.
- Engines that fit the machine: Phonon-2 for English (CPU), WhisperX (NVIDIA GPU), NVIDIA Parakeet
  through ONNX (any CPU), or any OpenAI-compatible speech server.
- Speakers: NVIDIA Nemotron on NVIDIA GPUs, pyannote, or a small ONNX model on any CPU. Rename a
  speaker once and the voice is recognised in later meetings.
- Glossary for names and jargon, editable transcripts, echo-safe attribution on calls without headphones.

**Summaries and follow-up**
- Structured summaries (decisions, action items with owners and due dates, open questions, chapters)
  in styles for meetings, stand-ups, interviews, lectures and client calls, plus meeting types with
  their own agenda and sections.
- A built-in summary model (Qwen3 through llama.cpp), Ollama, vLLM, OpenAI or Anthropic.
- A live copilot during the meeting, follow-up drafts, a pre-meeting brief, a weekly digest, tasks across
  meetings, "Ask your meetings" with citations (Ctrl+K).

**Notes, sharing and integrations**
- Live shared notes edited by everyone in the meeting, guests included, through a link.
- Calendar: a private ICS link, Google Calendar (sign in with Google), GNOME Online Accounts on Linux,
  classic Outlook on Windows.
- Obsidian export with `[[people]]` links and tasks that sync back, Google Drive, projects, Markdown and
  subtitle export, GitHub issues, Linear, Jira, Slack, Matrix, HubSpot.
- Library sync between your own computers, a laptop recording into your main computer, a team server for
  a group, publications behind encrypted links, an MCP server for Claude and other MCP clients.

**Privacy**
- Local first: no telemetry, no account, no cloud model unless you configure one. Encryption at rest
  (Linux and macOS), identifier redaction, records with chained seals, retention periods and legal holds.

## Platforms

| | Recording | Install |
|---|---|---|
| Linux | PipeWire (`pw-record`) | AppImage, deb, rpm, Flatpak |
| Windows 10 22H2 / 11, x64 | WASAPI through the `mnemosyne-capture` sidecar | NSIS installer, per user, no administrator; guide: [docs/windows.md](docs/windows.md) |
| macOS 15.4+, Apple silicon | Core Audio through the `mnemosyne-capture` sidecar | signed app and dmg; guide: [docs/macos.md](docs/macos.md) |

Installers carry no Python, torch or models: on first launch the app installs its backend with `uv`
into a per-user folder and downloads the models you choose, with progress. An offline AppImage carries
the CPU engines for machines without a network.

Not on Windows yet: DeepFilterNet noise suppression and encryption at rest.

## Architecture

```
Tauri v2 (Rust)          window, tray, installing and supervising the backend
SvelteKit (Svelte 5)     the UI, a static single-page app
Python 3.13 FastAPI      recording, ML, storage, the API on 127.0.0.1:8008
capture/ (Rust)          audio capture sidecar on Windows and macOS
link/ (Rust, iroh)       remote access, library sync, guest notes
```

The UI talks to the backend over REST and a WebSocket. Details: [docs/architecture.md](docs/architecture.md),
the HTTP and WebSocket contract: [docs/api-reference.md](docs/api-reference.md).

## Developing

You need [Rust](https://rustup.rs/), [Node.js](https://nodejs.org/) 22 (`.nvmrc`), [pnpm](https://pnpm.io/)
10+ and [uv](https://docs.astral.sh/uv/). On Linux also PipeWire, ffmpeg and Tauri's system packages
(Fedora: `webkit2gtk4.1-devel openssl-devel libappindicator-gtk3-devel librsvg2-devel pango-devel`); on
Windows Git for Windows (the build scripts run in Git Bash) and Visual Studio Build Tools with C++.

```bash
pnpm install
cd backend && uv sync --extra onnx --group dev    # add --extra gpu for torch, WhisperX and NeMo (several GB)
cd .. && pnpm tauri dev                           # Vite + the Tauri window + the backend
```

Checks:

```bash
pnpm check          # svelte-check, must stay at 0 errors
pnpm test:backend   # backend pytest (no GPU or network needed)
pnpm lint:backend   # ruff
pnpm test:e2e       # Playwright against a demo-mode backend
```

`MNEMOSYNE_DEMO=1` gives canned transcripts and LLM replies, handy for trying the UI with no models
(`bash tests-e2e/start-backend.sh`). `cd backend && uv run mnemosyne-bench --synthetic` measures word
error rate, speaker accuracy and speed of an engine. Conventions for contributors: [CLAUDE.md](CLAUDE.md)
and [docs/development.md](docs/development.md).

## Building

```bash
pnpm tauri build --bundles deb,rpm,appimage   # Linux
pnpm tauri build --bundles nsis               # Windows (Git Bash)
pnpm tauri build --bundles app,dmg            # macOS
```

Tauri first runs `scripts/build-all.sh`: it builds the web app, stages the backend sources and
`uv.lock`, fetches the pinned `uv` (and on Windows and macOS ffmpeg) and builds the Rust sidecars.
Bundles land in `src-tauri/target/release/bundle/`. Release builds, signing and smoke tests run in
GitHub Actions (`.github/workflows/release.yml`).

## Using it

On first launch a short setup walks through your audio devices, the transcription engine, the summary
model and optionally your Obsidian vault and calendar.

| Shortcut | Action |
|---|---|
| `Ctrl+R` | Start recording |
| `Ctrl+S` | Stop recording and transcribe |
| `Ctrl+K` | Ask your meetings |
| `Ctrl+E` | Export to Obsidian |
| `Ctrl+B` | Toggle the sidebar |

From a desktop shortcut or a script: `mnemosyne --toggle`, `--start`, `--stop`, `--mark`, `--keyframe`.

MCP (Claude Code, Claude Desktop or any MCP client), with the app installed on Linux:

```bash
claude mcp add mnemosyne -- ~/.local/share/com.corpetty.mnemosyne/venv/bin/mnemosyne-mcp
```

## Documentation

- [Windows](docs/windows.md) and [macOS](docs/macos.md) tester guides
- [Architecture](docs/architecture.md), [API reference](docs/api-reference.md), [Development](docs/development.md)
- [Video and key frames](docs/video.md), [Publishing](docs/publishing.md), [Guest notes](docs/guest-notes.md)
- [Remote access](docs/remote-access.md), [Team server](docs/team-server.md), [Troubleshooting](docs/troubleshooting.md)

## License

MIT. Nadezhda is a modified version of Mnemosyne; the original copyright and license are kept in
[LICENSE](LICENSE):

```
Copyright (c) 2025 Corey Petty
```

Components installed on request keep their own licenses and are downloaded onto your machine, not
shipped with the app:

- Phonon-2 by Fermion Research (model weights CC BY 4.0, derived from NVIDIA Parakeet TDT 0.6B v3;
  the `fermion-research` package Apache-2.0).
- KittenTTS weights (narration voices) under the Stellon Labs Community License, accepted at install.
- Speech, speaker and summary models under their authors' licenses (NVIDIA, pyannote, Qwen and others).

The Windows and macOS builds ship an ffmpeg binary under its own license (GPL for the builds used),
as a separate program.
