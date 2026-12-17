# Screen video and key frames

Mnemosyne can record your screen together with a meeting's audio, and keep **key frames**: moments of
the screen kept as pictures, read (text on screen, a short description) and given to the summary. The
design is in [plans/2026-12-14-video-recording.md](plans/2026-12-14-video-recording.md); the HTTP side is in
[api-reference.md](api-reference.md#video-and-keyframes).

## What is recorded

- The screen only: no webcam, no audio inside the video file. The audio is recorded as before; the player
  plays the two together on one timeline.
- One file per **segment**: a recording part, or the part of it after you switched sources. Files are H.264
  in MP4, `recordings/<meeting>/video-<part>-<segment>.mp4`, at 10 frames a second by default
  (Settings: frame rate, quality, encoder, maximum width, cursor).
- The video starts after the audio. If it cannot start (you cancelled the dialog, no permission, no portal),
  the audio goes on and the app says why. Video never stops the audio.
- Stop, restart and the silence stop apply to the video too: after a silence stop the video is cut at the
  same moment as the audio.

## Sources

- **Window**: one application window (Linux only for now).
- **Monitor**: one screen.
- **All monitors**: every screen in **one** video, placed as they are arranged (Linux) or side by side
  (Mac). The width is limited to 3840 pixels by default.

Choose the source when you start recording, or set a default in the video settings. During a recording you can switch the source or stop only the video.

### The system dialog and remembered sources (Linux)

On Linux the desktop's screen-sharing dialog (xdg-desktop-portal: GNOME, KDE and others) asks which
window or monitor to share. With remembering the source on (off by default) Mnemosyne keeps the portal's
permission and uses the same source next time without asking. Forget remembered sources in the video
settings. Some desktops or older portals cannot remember; then the dialog comes every time.

Automatic recordings (auto-record when a call starts) record video **without asking** only when a video
default is set and its source is remembered; otherwise they record audio only.

### Mac

- Monitor and all monitors only: recording a single window is not supported yet.
- macOS asks for **Screen Recording** permission (System Settings → Privacy & Security → Screen &
  System Audio Recording). Until you allow it the video fails with "allow Screen Recording for
  Mnemosyne" and the audio goes on. Restart Mnemosyne after allowing it.
- All monitors are placed side by side at the same height, not by their real arrangement.

### Windows

- A window, one monitor or all monitors. Monitors come from ffmpeg's `ddagrab` (Desktop Duplication), a window from
  `gfxcapture` (Windows.Graphics.Capture, ffmpeg 8.1+); no permission prompt. Before a recording you can pick the window
  from the list of open ones; otherwise the remembered window (its program and title) or the frontmost one that is not
  Mnemosyne is recorded. The canvas keeps the window's starting size: a resized window is scaled into it. A minimized
  window repeats its last picture; a closed one ends the video (the audio goes on).
- Encoders: NVIDIA (NVENC), Intel (Quick Sync), AMD (AMF), then x264, each tried with a few black frames first.

## A video file of the call

Recorded the call in Zoom, Meet or OBS too? Open the meeting, Transcript tab: **Attach a video of this call…**
(or **Attach video…** under a video already there). Mnemosyne finds where the file's sound matches the
meeting's and puts the video there; when it cannot tell (no sound, other sound), the video starts with the
meeting and **Move…** sets its start (m:ss). H.264 files are kept as they are; other formats are converted to
H.264, which takes a while for a long file. Importing a video file as a new meeting keeps its picture the same
way. Attached videos follow the same rules as recorded ones: deleting, retention, records, Obsidian.

## Key frames

- **While recording**: the frame button while recording, Ctrl+K "Key frame", the tray's "Key frame"
  item, or `mnemosyne --keyframe [--note "the roadmap slide"]` (bind it to a desktop shortcut like
  `--mark`). The frame on screen at that moment is kept as a lossless WebP (a frame marked while
  watching is cut from the video file, also lossless); click one to see it at 1:1.
- A **bookmark** made while video records also keeps a frame (a setting, on by default).
- **After the meeting**: keep the frame shown in the player, or the frame at a transcript line's moment.
- Edit a frame's note, move it in time (the picture is taken again) or delete it.
- **Suggestions** (a setting, off by default): after a recording Mnemosyne looks for
  slide changes in the video and suggests frames, shown grey with Accept and Hide. At most 30 a meeting.
  Only accepted ones count.

Each frame is read after the meeting (and at once while recording, for the live copilot):

- **Text on screen (OCR)**: RapidOCR when installed (the `onnx` extra), else `tesseract` when it is on
  PATH (a setting turns reading off).
- **A description** by a vision model of your summary provider (Ollama, vLLM/OpenAI-compatible, OpenAI,
  Anthropic, or a paired computer's), when it has one (settings: describe on/off, which vision model).

The summary gets each frame's time, note, description and text, and lists what mattered on screen
("On screen"). It waits for the frames to be read for at most 5 minutes.

## Privacy

- Video never leaves this computer by itself: not in library sync (the other computer streams it from
  here), not when sharing a meeting with someone, not in publications or guest notes.
- Key frames travel where the meeting does (library sync), and only when you choose:
  - Sharing a meeting with a person: the "Key frames" part, off by default.
  - A publication: you choose the frames; each goes out with its note as the caption. The text read off
    the screen and the description never go out (they may hold what the redaction hides).
- For a **local-only** meeting no cloud model ever sees a frame. Otherwise cloud vision models are
  allowed, and the text read off a frame goes through the same redaction as the transcript before it
  reaches a cloud provider.
- A screen can show anything: notifications, passwords, other people's messages. Prefer a single window,
  and delete the video when you no longer need it.

## Storage, retention and deleting

- Video is large. Target figures for one 1080p monitor at 10 frames a second (not yet measured on many
  machines): about 150-300 MB an hour at "small", 300-600 MB at "balanced", 0.8-1.5 GB at "sharp"; about
  twice that for all monitors. The storage report shows audio, video and key frames apart.
- With encryption at rest on, video files are sealed like the audio (`.enc`) and decrypted while played.
- **Delete video** on a meeting removes only the video; the audio, transcript and key frames stay.
  Deleting the audio deletes the video too. Both are recorded in the meeting's record and history.
- **Video retention** (storage settings): delete videos after N days, sooner than the audio; 0 = as long
  as the audio. A legal hold keeps videos too.
- Backups leave video out unless the setting to include it is on.

### Obsidian copies

- With copying video to Obsidian on (off by default), each video is copied into the vault's attachments folder **with the
  part's audio inside**, and the note gets a Video section that plays it. Key frames are embedded as
  pictures with their time, note, description and (folded) text on screen.
- The copies in the vault are **not encrypted**, even with encryption at rest on.
- Deleting the video (or the meeting) in Mnemosyne **does not delete the copy in the vault**. Delete it
  there yourself.

## What Linux needs

`python -m mnemosyne.screen doctor` (run inside the backend's environment; the video settings show the same
check, `GET /api/video/doctor`) names what is missing:

- `ffmpeg` (encoding, frames, playback copies).
- GStreamer tools and the PipeWire plugin: `gstreamer1.0-tools` and `gstreamer1.0-pipewire` (Ubuntu),
  `gstreamer1-plugins-base-tools` and `pipewire-gstreamer` (Fedora); `gstreamer1.0-plugins-base` for
  `videoconvert` / `compositor`.
- To **play** H.264 in the app window (WebKitGTK): `gstreamer1.0-libav` (Ubuntu) or
  `gstreamer1-plugin-openh264` (Fedora).
- An encoder: NVIDIA (`h264_nvenc`), Intel/AMD (`h264_vaapi`) or the CPU (`libx264`), whatever your
  ffmpeg has. "auto" picks the first that works.
- A portal with ScreenCast (xdg-desktop-portal plus your desktop's backend).

## Manual checklist for a real screen recording

Automated tests only use a test picture (`--fake bars`). Before a release, on a real machine (Linux with
GNOME or KDE, and a Mac), check by hand. Never play test sounds through the speakers of a machine others
are using.

1. **Doctor**: the video settings show no missing package and at least one encoder.
2. **Window**: start a recording with Window, pick a window in the dialog. The pill shows video
   recording. Type and scroll in that window for a minute, stop. The meeting shows the video and the
   player follows the audio, kept in step with the audio element's clock; seeking in the transcript moves both.
   Under the video: play/pause, ±5 s, frame steps, a seek bar with the key frames on it, a time
   box to type a time into (m:ss.s), the speed and a larger size. Keys when the video has focus:
   Space/k, ←/→ (5 s, Shift 1 s), j/l (10 s), `,`/`.` (a frame), f (size).
3. **Monitor**: the same with one monitor. With remembering on, the next recording starts
   without the dialog.
4. **All monitors**: with two monitors, one video shows both, placed as arranged (side by side on a Mac).
5. **Sync**: with the camera of a phone or a second person: clap once while a full-screen white flash is
   shown (for example a white page shown and hidden at the clap). In the recorded meeting the clap in the
   audio and the flash in the video are at most 250 ms apart.
6. **Source lost**: record a window and close that window. The app says the source was lost; the audio
   goes on; switching to another source starts a new segment. Unplugging a monitor while recording it does
   the same.
7. **Restart**: during a recording use Restart (or force one by unplugging the microphone): the next part
   records video from the same source without a dialog.
8. **Key frames**: take a frame with the button, with the tray item and with
   `mnemosyne --keyframe --note "test"`; make a bookmark. After stop each has a picture; after reading,
   text and (with a vision model) a description; the summary has an "On screen" section.
9. **Crash recovery**: during a recording with video kill the app and its backend
   (`fuser -k 8008/tcp`). Start again: the recording is recovered with its video up to the crash, and no
   recorder process is left behind (`pgrep -af 'mnemosyne.scree[n]'`).
10. **Deleting**: Delete video keeps the audio and key frames; the storage report goes down. With
    encryption on, the video still plays.
11. **Mac**: the first recording asks for Screen Recording; before allowing it the audio records alone with
    a clear message; after allowing it (and restarting the app) video records.
