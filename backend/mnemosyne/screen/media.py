"""Commands of the recorder's source and encoder processes, and the frame geometry.

Every frame between them is raw I420 (yuv420p) of one fixed size, even in both directions.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

from .. import procs

# Screen text needs more than film: "balanced" at CQ 28 left 1080p text soft (~250 MB an hour).
QUALITY_CRF = {"small": 28, "balanced": 23, "sharp": 19}
QUALITY_CQ = {"small": 30, "balanced": 24, "sharp": 20}  # nvenc
QUALITY_BPP = {"small": 0.02, "balanced": 0.04, "sharp": 0.08}  # VideoToolbox bits per pixel
MAX_SCREENS = 8  # Windows: displays probed by index (ddagrab output_idx)
FRAGMENT_US = 2_000_000  # a fragment every 2 s: a crash loses at most that


def even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def frame_size(w: int, h: int) -> int:
    return w * h * 3 // 2


@dataclass
class Box:
    """Where one captured stream goes in the output frame."""

    node_id: int
    x: int
    y: int
    w: int
    h: int


def layout(streams: list, max_width: int, default=(1920, 1080)) -> tuple[int, int, list[Box]]:
    """(width, height, boxes): the streams placed by their real geometry (portal positions),
    all scaled by one factor so the result is at most `max_width` wide. A stream with no size
    (a window the portal did not measure) gets `default`."""
    rects = []
    for s in streams:
        w, h = (s.w, s.h) if s.w > 0 and s.h > 0 else default
        rects.append((s.node_id, s.x, s.y, w, h))
    if len(rects) > 1:
        x0 = min(r[1] for r in rects)
        y0 = min(r[2] for r in rects)
        rects = [(n, x - x0, y - y0, w, h) for n, x, y, w, h in rects]
    else:
        rects = [(n, 0, 0, w, h) for n, _, _, w, h in rects]
    total_w = max(x + w for _, x, _, w, _ in rects)
    total_h = max(y + h for _, _, y, _, h in rects)
    scale = min(1.0, max_width / total_w) if total_w else 1.0
    boxes = [
        Box(n, int(x * scale) // 2 * 2, int(y * scale) // 2 * 2, even(w * scale), even(h * scale))
        for n, x, y, w, h in rects
    ]
    return even(total_w * scale), even(total_h * scale), boxes


# ---- sources ---------------------------------------------------------------------------


def gst_source(fd: int, width: int, height: int, boxes: list[Box]) -> list[str]:
    """gst-launch-1.0 reading the portal's PipeWire streams (one, or several composed by their
    geometry) and writing raw I420 frames of width x height to stdout."""
    caps = f"video/x-raw,format=I420,width={width},height={height}"
    head = ["gst-launch-1.0", "-q", "-e"]

    def src(node: int) -> list[str]:
        return [
            "pipewiresrc",
            f"fd={fd}",
            f"path={node}",
            "do-timestamp=true",
            "keepalive-time=1000",
            "always-copy=true",
            "!",
            "videoconvert",
            "!",
            "videoscale",
            "add-borders=true",
            "!",
        ]

    if len(boxes) == 1:
        return [*head, *src(boxes[0].node_id), caps, "!", "fdsink", "fd=1", "sync=false"]
    cmd = [*head, "compositor", "name=mix", "background=black"]
    for i, b in enumerate(boxes):
        cmd += [f"sink_{i}::xpos={b.x}", f"sink_{i}::ypos={b.y}"]
    cmd += ["!", "videoconvert", "!", caps, "!", "fdsink", "fd=1", "sync=false"]
    for i, b in enumerate(boxes):
        cmd += [*src(b.node_id), f"video/x-raw,width={b.w},height={b.h}", "!", f"mix.sink_{i}"]
    return cmd


def x11_source(width: int, height: int, fps: int, cursor: bool, display: str = "") -> list[str]:
    """No portal under a bare X11 window manager: the whole X screen with ximagesrc."""
    caps = f"video/x-raw,format=I420,width={width},height={height}"
    return [
        "gst-launch-1.0",
        "-q",
        "-e",
        "ximagesrc",
        f"show-pointer={'true' if cursor else 'false'}",
        "use-damage=false",
        *([f"display-name={display}"] if display else []),
        "!",
        f"video/x-raw,framerate={fps}/1",
        "!",
        "videoconvert",
        "!",
        "videoscale",
        "add-borders=true",
        "!",
        caps,
        "!",
        "fdsink",
        "fd=1",
        "sync=false",
    ]


def fake_source(width: int, height: int, fps: int) -> list[str]:
    """A test picture (colour bars with a moving clock) for tests and demo mode."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-re",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "rawvideo",
        "pipe:1",
    ]


def mac_screens() -> list[tuple[int, str]]:
    """(avfoundation index, name) of every screen a Mac can capture."""
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True,
        text=True,
        timeout=10,
    )
    screens = []
    video = False
    for line in out.stderr.splitlines():
        if "AVFoundation video devices" in line:
            video = True
        elif "AVFoundation audio devices" in line:
            video = False
        elif video and (m := re.search(r"\[(\d+)\] (Capture screen .*)$", line)):
            screens.append((int(m.group(1)), m.group(2).strip()))
    return screens


def mac_source(indexes: list[int], width: int, height: int, fps: int, cursor: bool) -> list[str]:
    """ffmpeg's avfoundation: one screen, or several side by side, scaled into the frame."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for i in indexes:
        cmd += [
            "-f",
            "avfoundation",
            "-capture_cursor",
            "1" if cursor else "0",
            "-framerate",
            str(max(fps, 15)),
            "-i",
            f"{i}:none",
        ]
    fit = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    if len(indexes) == 1:
        cmd += ["-vf", fit]
    else:
        each = "".join(f"[{n}:v]scale=-2:1080[s{n}];" for n in range(len(indexes)))
        joined = "".join(f"[s{n}]" for n in range(len(indexes)))
        cmd += ["-filter_complex", f"{each}{joined}hstack=inputs={len(indexes)},{fit}"]
    return [*cmd, "-r", str(fps), "-f", "rawvideo", "pipe:1"]


# ---- Windows: Desktop Duplication through ffmpeg's ddagrab ------------------------------


@dataclass
class Screen:
    """One display Windows can duplicate: ddagrab's `output_idx` and its size."""

    index: int
    w: int
    h: int

    @property
    def name(self) -> str:
        return f"Display {self.index + 1} ({self.w}x{self.h})"


def ddagrab_input(index: int, fps: int, cursor: bool) -> list[str]:
    """ffmpeg input arguments for one display (D3D11 frames on the GPU)."""
    return [
        "-f",
        "lavfi",
        "-i",
        f"ddagrab=output_idx={index}:framerate={fps}:draw_mouse={1 if cursor else 0}",
    ]


def windows_screens(timeout: float = 10) -> list[Screen]:
    """The displays ddagrab can capture, by trying output_idx 0, 1, ... until one fails. One
    frame each, to nothing; the size comes from ffmpeg's stream line ("d3d11, 2560x1440")."""
    screens: list[Screen] = []
    for index in range(MAX_SCREENS):
        try:
            out = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    *ddagrab_input(index, 1, False),
                    "-frames:v",
                    "1",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **procs.no_window_kwargs(),
            )
        except Exception:
            break
        size = parse_stream_size(out.stderr) if out.returncode == 0 else None
        if size is None:
            break
        screens.append(Screen(index, *size))
    return screens


def parse_stream_size(stderr: str) -> tuple[int, int] | None:
    """The first video stream's size in ffmpeg's log ("Video: d3d11, ... 1920x1080")."""
    for line in stderr.splitlines():
        if "Video:" in line and (m := re.search(r"\b(\d{2,5})x(\d{2,5})\b", line)):
            return int(m.group(1)), int(m.group(2))
    return None


def windows_frame(screens: list[Screen], max_width: int) -> tuple[int, int]:
    """The output size: one display scaled to at most `max_width`, or several side by side at
    1080 high (as on a Mac), then scaled to fit."""
    if len(screens) == 1:
        cw, ch = screens[0].w, screens[0].h
    else:
        cw = sum(int(s.w * 1080 / s.h) for s in screens)
        ch = 1080
    scale = min(1.0, max_width / cw) if cw else 1.0
    return even(cw * scale), even(ch * scale)


def windows_source(
    indexes: list[int], width: int, height: int, fps: int, cursor: bool
) -> list[str]:
    """ffmpeg's ddagrab: one display, or several side by side (hstack), downloaded from the
    GPU (`hwdownload,format=bgra`) and scaled into raw I420 frames on stdout. The recorder
    ends it with "q" on its stdin."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for i in indexes:
        cmd += ddagrab_input(i, fps, cursor)
    fit = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    if len(indexes) == 1:
        cmd += ["-vf", f"hwdownload,format=bgra,{fit}"]
    else:
        each = "".join(
            f"[{n}:v]hwdownload,format=bgra,scale=-2:1080[s{n}];" for n in range(len(indexes))
        )
        joined = "".join(f"[s{n}]" for n in range(len(indexes)))
        cmd += ["-filter_complex", f"{each}{joined}hstack=inputs={len(indexes)},{fit}"]
    return [*cmd, "-r", str(fps), "-f", "rawvideo", "pipe:1"]


def probe_size(args: list[str]) -> tuple[int, int] | None:
    """Width and height of what ffprobe reads with these input arguments."""
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                *args,
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            **procs.no_window_kwargs(),
        )
        w, h = out.stdout.strip().splitlines()[0].split(",")[:2]
        return int(w), int(h)
    except Exception:
        return None


# ---- encoder -----------------------------------------------------------------------------


@functools.cache
def ffmpeg_encoders() -> frozenset[str]:
    if not shutil.which("ffmpeg"):
        return frozenset()
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            **procs.no_window_kwargs(),
        ).stdout
    except Exception:
        return frozenset()
    return frozenset(m.group(1) for m in re.finditer(r"^\s*V\S*\s+(\S+)", out, re.M))


def vaapi_device() -> str | None:
    if sys.platform != "linux":
        return None
    for name in ("renderD128", "renderD129"):
        path = f"/dev/dri/{name}"
        if os.path.exists(path) and os.access(path, os.R_OK | os.W_OK):
            return path
    return None


ENCODER_NAMES = {
    "videotoolbox": "h264_videotoolbox",
    "nvenc": "h264_nvenc",
    "qsv": "h264_qsv",
    "amf": "h264_amf",
    "vaapi": "h264_vaapi",
    "software": "libx264",
}


def _nvidia_present() -> bool:
    """An NVIDIA driver is there to ask (Linux: its /proc entry). Windows has no such file:
    there the trial encode alone decides."""
    if sys.platform == "linux":
        return os.path.exists("/proc/driver/nvidia")
    return sys.platform == "win32"


def encoder_candidates(choice: str) -> list[str]:
    """The encoders worth trying for `choice` on this OS, best first, software last (before
    checking that ffmpeg has them or that they start)."""
    order: list[str] = []
    if choice in ("auto", "videotoolbox") and sys.platform == "darwin":
        order.append("videotoolbox")
    if choice in ("auto", "nvenc") and (choice == "nvenc" or _nvidia_present()):
        order.append("nvenc")
    if sys.platform == "win32":  # Intel Quick Sync, AMD AMF (Windows builds of ffmpeg have both)
        order += [e for e in ("qsv", "amf") if choice in ("auto", e)]
    if choice in ("auto", "vaapi") and vaapi_device():
        order.append("vaapi")
    order.append("software")
    return list(dict.fromkeys(order))


def encoder_order(choice: str) -> list[str]:
    """The encoders to try, best first: the choice, then software as the fallback."""
    have = ffmpeg_encoders()
    # A hardware encoder ffmpeg lists may still not start (no driver for the GPU, a VAAPI
    # device without H.264, an Intel encoder on an AMD machine): try each once with a few
    # black frames.
    return [
        e
        for e in encoder_candidates(choice)
        if ENCODER_NAMES[e] in have and (e in ("software", "videotoolbox") or hardware_works(e))
    ]


@functools.cache
def hardware_works(encoder: str) -> bool:
    """Whether a hardware H.264 encoder actually encodes here (cached for the process)."""
    w, h = 256, 144
    cmd = encoder_command(encoder, w, h, 10, "balanced", "-")
    cmd[cmd.index("-") :] = ["-f", "null", "-"]
    try:
        done = subprocess.run(
            cmd,
            input=bytes(w * h * 3 // 2 * 3),
            capture_output=True,
            timeout=15,
            **procs.no_window_kwargs(),
        )
    except Exception:
        return False
    return done.returncode == 0


def encoder_command(
    encoder: str, width: int, height: int, fps: int, quality: str, out: str
) -> list[str]:
    """ffmpeg encoding raw I420 frames from stdin to a fragmented H.264 MP4 (yuv420p, High).
    A keyframe every 2 s, so each 2 s fragment starts with one."""
    gop = str(max(1, fps * 2))
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        f"{width}x{height}",
        "-framerate",
        str(fps),
        "-i",
        "pipe:0",
    ]
    if encoder == "nvenc":
        cmd += [
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-cq",
            str(QUALITY_CQ.get(quality, 28)),
            "-b:v",
            "0",
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
        ]
    elif encoder == "qsv":
        cmd += [
            "-vf",
            "format=nv12",
            "-c:v",
            "h264_qsv",
            "-preset",
            "medium",
            "-global_quality",
            str(QUALITY_CQ.get(quality, 28)),
            "-look_ahead",
            "0",
            "-profile:v",
            "high",
        ]
    elif encoder == "amf":
        q = str(QUALITY_CQ.get(quality, 28))
        cmd += [
            "-c:v",
            "h264_amf",
            "-usage",
            "transcoding",
            "-rc",
            "cqp",
            "-qp_i",
            q,
            "-qp_p",
            q,
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
        ]
    elif encoder == "vaapi":
        cmd[1:1] = ["-vaapi_device", vaapi_device() or "/dev/dri/renderD128"]
        cmd += [
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "h264_vaapi",
            "-qp",
            str(QUALITY_CRF.get(quality, 26)),
            "-profile:v",
            "high",
        ]
    elif encoder == "videotoolbox":
        bitrate = int(width * height * fps * QUALITY_BPP.get(quality, 0.04))
        cmd += [
            "-c:v",
            "h264_videotoolbox",
            "-b:v",
            str(max(bitrate, 300_000)),
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
        ]
    else:
        cmd += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "stillimage",
            "-crf",
            str(QUALITY_CRF.get(quality, 26)),
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
        ]
    return [
        *cmd,
        "-g",
        gop,
        "-an",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration",
        str(FRAGMENT_US),
        "-f",
        "mp4",
        out,
    ]


def webp_args(quality: int) -> list[str]:
    """libwebp options: 100 = lossless (screen text stays sharp: lossy WebP halves the colour
    resolution and smears small letters), else lossy at that quality."""
    if quality >= 100:
        return ["-c:v", "libwebp", "-lossless", "1", "-compression_level", "4"]
    return ["-c:v", "libwebp", "-quality", str(quality)]


def snap_command(width: int, height: int, path: str, quality: int = 100) -> list[str]:
    """One raw frame on stdin to a WebP (the long side at most 2560), lossless by default."""
    scale = "scale='min(2560,iw)':-2" if width >= height else "scale=-2:'min(2560,ih)'"
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        f"{width}x{height}",
        "-i",
        "pipe:0",
        "-frames:v",
        "1",
        "-vf",
        scale,
        *webp_args(quality),
        "-f",
        "webp",
        path,
    ]
