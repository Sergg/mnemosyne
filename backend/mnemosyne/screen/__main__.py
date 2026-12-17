"""Command line of the screen recorder (see the package docstring)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from .. import procs
from . import EXIT_CANCELLED, EXIT_LOST, EXIT_OK, EXIT_UNSUPPORTED
from .media import (
    encoder_order,
    even,
    fake_source,
    ffmpeg_encoders,
    gst_source,
    layout,
    mac_screens,
    mac_source,
    probe_size,
    windows_frame,
    windows_screens,
    windows_source,
    x11_source,
)
from .record import Events, Recorder, close_fd
from .win_windows import choose, gfxcapture_source, has_gfxcapture, list_windows, window_frame

DEFAULT_WIDTH = {"window": 1920, "monitor": 1920, "all": 3840}


def _print(obj: dict) -> None:
    print(json.dumps(obj), flush=True)


def _gst_has(element: str) -> bool:
    if not shutil.which("gst-inspect-1.0"):
        return False
    try:
        return (
            subprocess.run(
                ["gst-inspect-1.0", "--exists", element], capture_output=True, timeout=10
            ).returncode
            == 0
        )
    except Exception:
        return False


def doctor() -> dict:
    """What this computer can record and play, with what is missing named."""
    out: dict = {
        "platform": sys.platform,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "encoders": encoder_order("auto") if shutil.which("ffmpeg") else [],
        "kinds": [],
        "missing": [],
        "portal": False,
    }
    if not out["ffmpeg"]:
        out["missing"].append("ffmpeg")
    if sys.platform in ("darwin", "win32"):
        # A Mac's avfoundation has no single window. Windows records one with ffmpeg's
        # gfxcapture (Windows.Graphics.Capture, FFmpeg 8.1+; gdigrab misses hardware-accelerated
        # windows), when this ffmpeg has it.
        out["kinds"] = ["monitor", "all_monitors"] if out["ffmpeg"] else []
        out["playback_h264"] = True  # WebKit on a Mac, WebView2 on Windows
        if sys.platform == "win32" and out["ffmpeg"]:
            if has_gfxcapture():
                out["kinds"] = ["window", *out["kinds"]]
            else:
                out["window_unavailable"] = "This ffmpeg cannot record one window (no gfxcapture)"
        return out
    from .portal import MONITOR, WINDOW, info

    portal = info()
    out["portal"] = bool(portal)
    out["portal_version"] = portal.get("version", 0)
    out["restore"] = portal.get("version", 0) >= 4
    gst = {e: _gst_has(e) for e in ("pipewiresrc", "videoconvert", "videoscale", "compositor")}
    out["gstreamer"] = gst
    for element, package in (
        ("pipewiresrc", "gstreamer1.0-pipewire (Ubuntu) / pipewire-gstreamer (Fedora)"),
        ("videoconvert", "gstreamer1.0-plugins-base"),
        ("compositor", "gstreamer1.0-plugins-base"),
    ):
        if not gst[element] and package not in out["missing"]:
            out["missing"].append(package)
    if not shutil.which("gst-launch-1.0"):
        out["missing"].append("gstreamer1.0-tools (gst-launch-1.0)")
    can = out["ffmpeg"] and shutil.which("gst-launch-1.0") and gst["videoconvert"]
    if can and portal and gst["pipewiresrc"]:
        types = portal.get("source_types", 0)
        if types & WINDOW:
            out["kinds"].append("window")
        if types & MONITOR:
            out["kinds"] += ["monitor", "all_monitors"]
    elif can and os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        out["kinds"] = ["monitor", "all_monitors"]  # bare X11: the whole screen, ximagesrc
        out["x11"] = True
    # WebKitGTK plays H.264 through GStreamer: a decoder must be there.
    out["playback_h264"] = _gst_has("avdec_h264") or _gst_has("openh264dec")
    if not out["playback_h264"]:
        out["missing"].append("gstreamer1.0-libav (Ubuntu) / gstreamer1-plugin-openh264 (Fedora)")
    return out


def _portal_streams(args, portal) -> tuple[list, str]:
    from .portal import PortalError

    try:
        started = portal.start(args.kind, args.restore or "", cursor=args.cursor)
    except PortalError as e:
        if args.restore and not e.cancelled:  # a stale token: ask once more
            started = portal.start(args.kind, "", cursor=args.cursor)
        else:
            raise
    return started.streams, started.restore_token


def cmd_pick(args) -> int:
    if sys.platform == "win32":
        # No system dialog: the list to choose from (windows by HWND, displays by index).
        if args.kind == "window":
            streams = [w.as_json() for w in list_windows()]
        else:
            streams = [{"display_id": s.index, "name": s.name} for s in windows_screens()]
        _print({"kind": args.kind, "streams": streams, "restore_token": ""})
        return EXIT_OK if streams else EXIT_UNSUPPORTED
    if sys.platform == "darwin":
        screens = mac_screens()
        _print(
            {
                "kind": args.kind,
                "streams": [{"display_id": i, "name": n} for i, n in screens],
                "restore_token": "",
            }
        )
        return EXIT_OK if screens else EXIT_UNSUPPORTED
    from .portal import Portal, PortalError

    try:
        portal = Portal()
    except PortalError as e:
        _print({"ev": "error", "why": "unsupported", "message": str(e)})
        return EXIT_UNSUPPORTED
    try:
        streams, token = _portal_streams(args, portal)
    except PortalError as e:
        _print({"ev": "error", "why": "cancelled" if e.cancelled else "portal", "message": str(e)})
        return EXIT_CANCELLED if e.cancelled else EXIT_UNSUPPORTED
    finally:
        portal.close()
    _print({"kind": args.kind, "streams": [s.as_json() for s in streams], "restore_token": token})
    return EXIT_OK


def _label(kind: str, streams: list) -> str:
    if kind == "all":
        return f"{len(streams)} monitors" if len(streams) > 1 else "All monitors"
    name = streams[0].name if streams and getattr(streams[0], "name", "") else ""
    if name.isdigit():
        name = ""  # GNOME gives the stream's number, not a window title
    if kind == "window":
        return name or "A window"
    return name or "Screen"


def _record_window_windows(args, events: Events, max_width: int, fps: int):
    """One window on Windows with gfxcapture: the HWND chosen from `pick --list`
    (`--window`), else the remembered executable and title found again (`--window-exe`,
    `--window-title`), else (or with `--any-window` when those are gone) the topmost window
    that is not Mnemosyne's."""
    if not has_gfxcapture():
        events.emit(
            "error",
            why="unsupported",
            message="This ffmpeg cannot record one window (no gfxcapture)",
        )
        return EXIT_UNSUPPORTED
    hwnd = int(args.window) if str(args.window).isdigit() else 0
    exe, title = getattr(args, "window_exe", ""), getattr(args, "window_title", "")
    windows = list_windows()
    window = choose(
        windows,
        hwnd=hwnd,
        exe=exe,
        title=title,
        any_window=getattr(args, "any_window", False),
    )
    if window is None:
        if hwnd:
            events.emit("error", why="window_closed", message="The chosen window is not open")
        elif exe:
            events.emit("error", why="not_remembered", message=f"No window of {exe} is open")
        else:
            events.emit("error", why="unsupported", message="No window to record")
        return EXIT_UNSUPPORTED
    w, h = window_frame(window, max_width)
    source = gfxcapture_source(window.hwnd, w, h, fps, args.cursor)
    extra = {
        "label": window.title[:120] or window.exe or "A window",
        "window": {"exe": window.exe, "title": window.title},
        "restore_token": "",
    }
    return source, w, h, extra


def _record_windows(args, events: Events, max_width: int, fps: int):
    """(source command, width, height, started extra) for Windows, or an exit code."""
    if args.kind == "window":
        return _record_window_windows(args, events, max_width, fps)
    screens = windows_screens()
    wanted = {int(d) for d in args.display if str(d).isdigit()}
    chosen = [s for s in screens if not wanted or s.index in wanted] or (screens if wanted else [])
    if args.kind == "monitor":
        chosen = chosen[:1]
    if not chosen:
        events.emit(
            "error",
            why="unsupported",
            message="No display to record (Desktop Duplication is not available here)",
        )
        return EXIT_UNSUPPORTED
    w, h = windows_frame(chosen, max_width)
    source = windows_source([s.index for s in chosen], w, h, fps, args.cursor)
    extra = {
        "label": chosen[0].name if len(chosen) == 1 else f"{len(chosen)} monitors",
        "displays": [s.index for s in chosen],
        "restore_token": "",
    }
    return source, w, h, extra


def cmd_record(args) -> int:
    events = Events(args.log)
    # Stopped while the portal dialog is still open: a cancel, not a crash. Once frames flow
    # the same stop request ends the recording cleanly instead (`on_stop` below).
    on_stop: list = [lambda: os._exit(EXIT_CANCELLED)]
    procs.on_stop(lambda: on_stop[0]())
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fps = max(1, min(60, args.fps))
    max_width = args.max_width or DEFAULT_WIDTH.get(args.kind, 1920)
    if not ffmpeg_encoders():
        events.emit("error", why="unsupported", message="ffmpeg is not installed")
        return EXIT_UNSUPPORTED
    fd = None
    portal = None
    extra: dict = {}
    if args.fake:
        w, h = even(min(max_width, 640)), even(min(max_width, 640) * 9 / 16)
        source = fake_source(w, h, fps)
        extra = {"label": "Test picture", "restore_token": ""}
    elif sys.platform == "win32":
        chosen = _record_windows(args, events, max_width, fps)
        if isinstance(chosen, int):
            return chosen
        source, w, h, extra = chosen
    elif sys.platform == "darwin":
        if args.kind == "window":
            events.emit(
                "error", why="unsupported", message="Recording one window is not available on a Mac"
            )
            return EXIT_UNSUPPORTED
        screens = mac_screens()
        wanted = [int(d) for d in args.display] if args.display else []
        indexes = [i for i, _ in screens if not wanted or i in wanted]
        if args.kind == "monitor":
            indexes = indexes[:1]
        if not indexes:
            events.emit(
                "error",
                why="permission",
                message="No screen to record: allow Screen Recording for Mnemosyne",
            )
            return EXIT_UNSUPPORTED
        size = probe_size(["-f", "avfoundation", "-i", f"{indexes[0]}:none"]) or (1920, 1080)
        cw, ch = size
        if len(indexes) > 1:
            cw = int(size[0] * 1080 / size[1]) * len(indexes)  # side by side at 1080 high
            ch = 1080
        scale = min(1.0, max_width / cw)
        w, h = even(cw * scale), even(ch * scale)
        source = mac_source(indexes, w, h, fps, args.cursor)
        names = dict(screens)
        extra = {
            "label": names.get(indexes[0], "Screen")
            if len(indexes) == 1
            else f"{len(indexes)} monitors",
            "displays": indexes,
            "restore_token": "",
        }
    else:
        from .portal import Portal, PortalError

        try:
            portal = Portal()
        except PortalError as e:
            if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                portal = None  # a bare X11 window manager: the whole screen
            else:
                events.emit("error", why="unsupported", message=str(e))
                return EXIT_UNSUPPORTED
        if portal is None:
            if args.kind == "window":
                events.emit(
                    "error", why="unsupported", message="Recording one window needs the portal"
                )
                return EXIT_UNSUPPORTED
            from .media import probe_size as _probe

            size = _probe(["-f", "x11grab", "-i", os.environ.get("DISPLAY", ":0")]) or (1920, 1080)
            scale = min(1.0, max_width / size[0])
            w, h = even(size[0] * scale), even(size[1] * scale)
            source = x11_source(w, h, fps, args.cursor)
            extra = {"label": "Screen", "restore_token": ""}
        else:
            try:
                streams, token = _portal_streams(args, portal)
                fd = portal.open_remote()
            except PortalError as e:
                portal.close()
                why = "cancelled" if e.cancelled else "portal"
                events.emit("error", why=why, message=str(e))
                return EXIT_CANCELLED if e.cancelled else EXIT_UNSUPPORTED
            if args.kind != "all":
                streams = streams[:1]
            w, h, boxes = layout(streams, max_width)
            source = gst_source(fd, w, h, boxes)
            extra = {
                "label": _label(args.kind, streams),
                "restore_token": token,
                "streams": [s.as_json() for s in streams],
            }
    recorder = Recorder(
        source,
        w,
        h,
        fps,
        out,
        args.encoder,
        args.quality,
        events,
        args.kind,
        pass_fds=(fd,) if fd is not None else (),
        extra_started=extra,
    )
    on_stop[0] = recorder.stop.set
    watcher = None
    if portal is not None:

        def watch() -> None:
            if portal.wait_closed(recorder.stop.is_set):
                recorder.source_gone("portal_closed")

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
    try:
        return recorder.run()
    finally:
        recorder.stop.set()
        if watcher is not None:
            watcher.join(2)
        close_fd(fd)
        if portal is not None:
            portal.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mnemosyne-screen")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--kind", choices=["window", "monitor", "all"], default="monitor")
        p.add_argument("--restore", default="")
        p.add_argument("--cursor", action=argparse.BooleanOptionalAction, default=True)

    pick = sub.add_parser("pick")
    common(pick)
    pick.add_argument("--list", action="store_true")
    rec = sub.add_parser("record")
    common(rec)
    rec.add_argument("--display", action="append", default=[])
    rec.add_argument("--window", default="")  # Windows: the HWND from `pick --list`
    rec.add_argument("--window-exe", default="")  # Windows: a remembered window's executable
    rec.add_argument("--window-title", default="")  # ... and its title then
    rec.add_argument("--any-window", action="store_true")  # ... or any window when it is gone
    rec.add_argument("--fps", type=int, default=10)
    rec.add_argument("--max-width", type=int, default=0)
    rec.add_argument(
        "--encoder",
        default="auto",
        choices=["auto", "nvenc", "qsv", "amf", "vaapi", "software", "videotoolbox"],
    )
    rec.add_argument("--quality", default="balanced", choices=["small", "balanced", "sharp"])
    rec.add_argument("--log", default=None)
    rec.add_argument("--fake", default="", choices=["", "bars"])
    rec.add_argument("out")
    sub.add_parser("doctor")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        _print(doctor())
        return EXIT_OK
    if args.command == "pick":
        return cmd_pick(args)
    try:
        return cmd_record(args)
    except KeyboardInterrupt:
        return EXIT_OK
    except Exception as e:  # never a traceback for the backend to parse
        Events(args.log).emit("error", why="crash", message=str(e))
        return EXIT_LOST


if __name__ == "__main__":
    sys.exit(main())
