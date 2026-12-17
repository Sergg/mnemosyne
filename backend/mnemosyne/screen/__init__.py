"""The screen recorder: a process of its own, like pw-record for audio
(docs/plans/2026-12-14-video-recording.md 5.1).

    python -m mnemosyne.screen pick   --kind window|monitor|all [--restore <token>]
    python -m mnemosyne.screen record --kind ... [--restore <token>] [--display <id>...]
            --fps 10 --max-width 1920 --encoder auto --quality balanced [--cursor]
            [--window <hwnd> | --window-exe <exe> [--window-title <t>] [--any-window]]
            --log <file> <out.mp4>
    python -m mnemosyne.screen doctor
    python -m mnemosyne.screen record --fake bars ... <out.mp4>

`record` writes a fragmented MP4 (a fragment every 2 s, so a file cut short by a crash still
plays up to its last fragment). It reads commands on stdin (`snap <path.webp> [quality]`: the
current frame as a WebP; `stop`) and writes one JSON event per line to stdout and --log:
started (with `t_first_frame`, unix ns of the video's first frame), snap, source_lost, error,
stopped. SIGTERM (Windows: the stop event, mnemosyne/procs.py) is a clean end. Exit codes: 0 a
clean end, 1 the source went away or the encoder failed, 2 not supported or no permission, 3 the
person cancelled the choice.

How it records: a SOURCE process writes raw I420 frames of a fixed size to a pipe (Linux:
gst-launch-1.0 with pipewiresrc on the fd of an xdg-desktop-portal ScreenCast session held by
this process; a Mac: ffmpeg's avfoundation; Windows: ffmpeg's ddagrab, Desktop Duplication,
for monitors and gfxcapture, Windows.Graphics.Capture, for one window (win_windows.py);
--fake: ffmpeg's testsrc2), this process paces them to a constant frame rate (the
newest frame at each tick, so the video's length is wall time and it stays in step with the audio)
and feeds an ENCODER (ffmpeg: nvenc, vaapi, Quick Sync, AMF, x264 or VideoToolbox). Never imports
anything heavier than jeepney.
"""

EXIT_OK = 0
EXIT_LOST = 1
EXIT_UNSUPPORTED = 2
EXIT_CANCELLED = 3
