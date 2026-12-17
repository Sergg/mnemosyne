"""Screen video beside a recording's audio (docs/plans/2026-12-14-video-recording.md).

The recorder is a process of its own (mnemosyne/screen, `python -m mnemosyne.screen record`),
like pw-record: it writes a growing fragmented MP4 `<rec>_video_<n>.mp4` next to the WAVs, which
survives a crash up to its last 2 s fragment. A `VideoProcess` is one such recorder, a segment
of video: a new source during a recording starts a new one. They hang off the RecordingSession
(`video`, the current one, and `video_segments`, all of them), start after the audio in
`begin_recording`, stop with it in `stop_capture`, and the `finish` job remuxes each into
`video-<part>-<seg>.mp4` (faststart, no re-encoding) and stores a VideoSegment.

Video never gets in the way of the audio: a recorder that does not start, is refused or loses
its source only changes the video's state (`video_state` events, the meeting's history).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import procs
from ..models.base import ApiModel

if TYPE_CHECKING:
    from .capture import RecordingSession

logger = logging.getLogger(__name__)

ApiKind = Literal["off", "window", "monitor", "all_monitors"]
RECORDER_KIND = {"window": "window", "monitor": "monitor", "all_monitors": "all"}
VideoStateName = Literal["starting", "recording", "lost", "failed", "stopped"]

START_WAIT = 3.0  # seconds a start answers within; a choice dialog takes longer (`starting`)
STOP_WAIT = 25.0  # seconds a recorder gets to close its file once asked (its own worst: 18)
SNAP_WAIT = 15.0
MIN_FREE = 1 << 30  # under 1 GB free: no video (the audio matters more)
# Bytes an hour of video takes (balanced, one 1080p monitor at 10 fps), for the space warning.
HOUR_BYTES = {"small": 300 << 20, "balanced": 600 << 20, "sharp": 1500 << 20}


class VideoRequest(ApiModel):
    """What to record besides the audio. `kind` "off" = no video. `remember`: keep the chosen
    source for next time (None = the setting). `auto`: an automatic recording, which records
    video only from a remembered source (no dialog). `source_id`: a Mac display id."""

    kind: ApiKind = "off"
    remember: bool | None = None
    source_id: str | None = None
    auto: bool = False


class VideoState(ApiModel):
    state: VideoStateName
    reason: str = ""  # why it failed or was lost, in plain words
    # "cancelled" | "unsupported" | "permission" | "not_remembered" | "disk" | "team" |
    # "window_closed" | "monitor_removed" | "portal_closed" | "encoder" | "" (machine readable)
    code: str = ""
    label: str = ""
    kind: str = ""
    warning: str = ""  # e.g. little disk space left


@dataclass
class VideoProcess:
    seg: int
    kind: str  # the API kind: window | monitor | all_monitors
    path: Path
    process: Any = None  # asyncio.subprocess.Process
    state: str = "starting"
    reason: str = ""
    code: str = ""
    label: str = ""
    warning: str = ""
    t_first_frame: float | None = None  # unix seconds of the video's first frame
    width: int = 0
    height: int = 0
    fps: float = 0.0
    encoder: str = ""
    restore_token: str = ""
    frames: int = 0
    dropped: int = 0
    started: asyncio.Event = field(default_factory=asyncio.Event)
    snaps: dict[str, asyncio.Future] = field(default_factory=dict)
    reader: asyncio.Task | None = None
    stopping: bool = False  # we asked it to stop: however it exits, that is not a lost source

    def as_state(self) -> VideoState:
        return VideoState(
            state=self.state,  # type: ignore[arg-type]
            reason=self.reason,
            code=self.code,
            label=self.label,
            kind=self.kind,
            warning=self.warning,
        )


# ---- remembered sources ------------------------------------------------------------------


class Remembered:
    """<data_dir>/video_sources.json: per kind the portal's restore token (single use: each
    start gives the next one), or a Mac's or Windows' displays, or a Windows window (`window`:
    its executable and title, found again by them: an HWND does not outlive its window), and
    what it was called."""

    def __init__(self, path: Path):
        self.path = path

    def all(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, kind: str) -> dict | None:
        return self.all().get(kind)

    def put(self, kind: str, entry: dict) -> None:
        data = self.all()
        data[kind] = {**entry, "at": datetime.now().isoformat(timespec="seconds")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)

    def forget(self, kind: str | None = None) -> None:
        if kind is None:
            self.path.unlink(missing_ok=True)
            return
        data = self.all()
        if data.pop(kind, None) is not None:
            self.path.write_text(json.dumps(data, indent=1))


def has_source(entry: dict | None) -> bool:
    return bool(entry) and bool(
        entry.get("restore_token")
        or entry.get("displays")
        or (entry.get("window") or {}).get("exe")
    )


# ---- the recorder process ----------------------------------------------------------------


def fake_wanted() -> bool:
    """Demo mode and tests record a test picture, never the screen."""
    from .. import demo

    return demo.enabled() or os.environ.get("MNEMOSYNE_SCREEN_FAKE", "") not in ("", "0")


def recorder_base() -> list[str]:
    return [sys.executable, "-m", "mnemosyne.screen"]


def recorder_command(
    kind: str,
    out: Path,
    settings,
    restore_token: str = "",
    displays: list[str] | None = None,
    log: Path | None = None,
    window: dict | None = None,
) -> list[str]:
    """`window` (Windows, kind window): `hwnd` (a choice from the list), else `exe` + `title`
    (a remembered window) and `any` (record the topmost window when that one is not open)."""
    cmd = [
        *recorder_base(),
        "record",
        "--kind",
        RECORDER_KIND.get(kind, "monitor"),
        "--fps",
        str(settings.video_fps if settings.video_fps in (5, 10, 15, 30) else 10),
        "--max-width",
        str(max(0, settings.video_max_width)),
        "--encoder",
        settings.video_encoder,
        "--quality",
        settings.video_quality,
        "--cursor" if settings.video_cursor else "--no-cursor",
    ]
    if restore_token:
        cmd += ["--restore", restore_token]
    for d in displays or []:
        cmd += ["--display", str(d)]
    if window:
        if str(window.get("hwnd", "")).isdigit():
            cmd += ["--window", str(window["hwnd"])]
        elif window.get("exe"):
            cmd += ["--window-exe", str(window["exe"])]
            if window.get("title"):
                cmd += ["--window-title", str(window["title"])]
        if window.get("any"):
            cmd.append("--any-window")
    if log is not None:
        cmd += ["--log", str(log)]
    if fake_wanted():
        cmd += ["--fake", "bars"]
    return [*cmd, str(out)]


def video_path(recording: RecordingSession, seg: int) -> Path:
    return recording.output_dir / f"{recording.session_id}_video_{seg}.mp4"


REASONS = {
    "cancelled": "The choice of what to record was cancelled",
    "not_remembered": "Video is not recorded: choose a source",
    "window_closed": "The recorded window was closed",
    "monitor_removed": "The recorded monitor went away",
    "portal_closed": "Screen sharing was stopped from the desktop",
    "permission": "Mnemosyne may not record the screen: allow Screen Recording in System Settings",
    "encoder": "The video encoder stopped",
    "disk": "Less than 1 GB of disk space is free: recording without video",
    "team": "A team server does not record video",
}


async def _read_events(ctx, session_id: str, recording: RecordingSession, vp: VideoProcess):
    """Follow one recorder's events until it exits; keep its state and tell the UI."""
    from ..services import history

    proc = vp.process
    try:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("ev")
            if kind == "started":
                vp.state = "recording"
                vp.t_first_frame = ev.get("t_first_frame", time.time_ns()) / 1e9
                vp.width, vp.height = int(ev.get("w", 0)), int(ev.get("h", 0))
                vp.fps = float(ev.get("fps", 0))
                vp.encoder = ev.get("encoder", "")
                vp.label = ev.get("label") or vp.label
                vp.restore_token = ev.get("restore_token", "") or ""
                _remember(ctx, recording, vp, ev)
                _write_manifest_video(recording)
                history.log(
                    ctx,
                    session_id,
                    "video_started",
                    recording.part,
                    source_kind=vp.kind,
                    source=vp.label,
                    encoder=vp.encoder,
                    size=f"{vp.width}x{vp.height}",
                )
                vp.started.set()
                _publish(ctx, session_id, vp)
            elif kind == "snap":
                fut = vp.snaps.pop(ev.get("path", ""), None)
                if fut is not None and not fut.done():
                    if ev.get("error"):
                        fut.set_exception(RuntimeError(ev["error"]))
                    else:
                        fut.set_result(ev.get("t", time.time_ns()) / 1e9)
            elif kind == "source_lost":
                vp.state, vp.code = "lost", ev.get("why", "")
                vp.reason = REASONS.get(vp.code, "The video source went away")
                history.log(ctx, session_id, "video_source_lost", recording.part, why=vp.code)
                _publish(ctx, session_id, vp)
            elif kind == "error":
                vp.code = ev.get("why", "") or vp.code
                vp.reason = REASONS.get(vp.code) or ev.get("message", "") or vp.reason
            elif kind == "stopped":
                vp.frames, vp.dropped = int(ev.get("frames", 0)), int(ev.get("dropped", 0))
        code = await proc.wait()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Video recorder of %s: events lost", session_id, exc_info=True)
        code = proc.returncode
    for fut in vp.snaps.values():
        if not fut.done():
            fut.set_exception(RuntimeError("The video recorder stopped"))
    vp.snaps.clear()
    if vp.state == "starting" and vp.stopping:
        vp.state = "stopped"  # stopped while the person was still choosing: nothing to report
        vp.started.set()
        _publish(ctx, session_id, vp)
    elif vp.state == "starting":
        vp.state = "failed"
        if code == 3:
            vp.code = "cancelled"
        elif code == 2 and vp.code not in ("permission",):
            vp.code = vp.code if vp.code in REASONS else "unsupported"
        vp.reason = vp.reason or REASONS.get(vp.code, "Video could not be recorded")
        history.log(ctx, session_id, "video_failed", recording.part, why=vp.code, reason=vp.reason)
        vp.started.set()
        _publish(ctx, session_id, vp)
    elif vp.state == "recording":
        vp.state = "stopped"
        if (
            recording.video is vp
            and recording.is_recording
            and not vp.stopping
            and code not in (0, None)
        ):
            vp.state, vp.code = "lost", vp.code or "encoder"
            vp.reason = vp.reason or REASONS.get(vp.code, "The video stopped")
            history.log(ctx, session_id, "video_source_lost", recording.part, why=vp.code)
        _publish(ctx, session_id, vp)
    if vp.frames or vp.dropped:
        history.log(
            ctx,
            session_id,
            "video_stopped",
            recording.part,
            frames=vp.frames,
            dropped=vp.dropped,
        )


def _publish(ctx, session_id: str, vp: VideoProcess) -> None:
    try:
        ctx.bus.publish(
            {"type": "video_state", "session_id": session_id, **vp.as_state().model_dump()}
        )
    except Exception:
        logger.debug("video_state not published", exc_info=True)


def _remember(ctx, recording: RecordingSession, vp: VideoProcess, ev: dict) -> None:
    want = recording.video_remember
    if want is None:
        want = ctx.settings.video_remember_source
    entry = {"label": vp.label}
    if ev.get("restore_token"):
        entry["restore_token"] = ev["restore_token"]
    if ev.get("displays"):
        entry["displays"] = [str(d) for d in ev["displays"]]
    if isinstance(ev.get("window"), dict) and ev["window"].get("exe"):
        entry["window"] = {
            "exe": str(ev["window"]["exe"]),
            "title": str(ev["window"].get("title", "")),
        }
    recording.video_token = ev.get("restore_token", "") or recording.video_token
    if want and has_source(entry):
        try:
            ctx.video_sources.put(vp.kind, entry)
        except OSError:
            logger.warning("Could not remember the video source", exc_info=True)


def _write_manifest_video(recording: RecordingSession) -> None:
    """The recording's manifest (services/recovery.py) lists its video files, so a recovery
    can save them too."""
    from ..services.recovery import manifest_path

    path = manifest_path(recording)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    data["started_at"] = recording.started_at
    data["video"] = [
        {
            "seg": v.seg,
            "file": v.path.name,
            "kind": v.kind,
            "label": v.label,
            "t_first_frame": v.t_first_frame,
            "fps": v.fps,
        }
        for v in recording.video_segments
        if v.t_first_frame is not None
    ]
    try:
        path.write_text(json.dumps(data))
    except OSError:
        logger.warning("Could not update the recording manifest", exc_info=True)


def team_refusal(settings) -> bool:
    from ..config import dedicated_team_server

    return dedicated_team_server(settings)


async def start_video(
    ctx, session_id: str, recording: RecordingSession, request: VideoRequest, *, fresh=False
) -> VideoState | None:
    """Start a video segment for a running recording (after its audio). Returns its state
    within START_WAIT (`starting` while the person still chooses), None for no video. Never
    raises: a failure is a `failed` state. `fresh`: ask for the source again (switching)."""
    from ..services import history

    if request.kind == "off":
        return None
    recording.video_request = request
    if request.remember is not None:
        recording.video_remember = request.remember
    seg = len(recording.video_segments)
    vp = VideoProcess(seg=seg, kind=request.kind, path=video_path(recording, seg))

    def fail(code: str, reason: str = "") -> VideoState:
        vp.state, vp.code, vp.reason = "failed", code, reason or REASONS.get(code, "")
        history.log(ctx, session_id, "video_failed", recording.part, why=code, reason=vp.reason)
        _publish(ctx, session_id, vp)
        return vp.as_state()

    if team_refusal(ctx.settings):
        return fail("team")
    try:
        free = shutil.disk_usage(recording.output_dir).free
    except OSError:
        free = MIN_FREE * 10
    if free < MIN_FREE:
        return fail("disk")
    if free < 2 * HOUR_BYTES.get(ctx.settings.video_quality, HOUR_BYTES["balanced"]):
        vp.warning = "Little disk space is left for video"
    remembered = ctx.video_sources.get(request.kind) if not fresh else None
    token = "" if fresh else (recording.video_token or "")
    displays: list[str] = []
    # Windows records one window by its HWND (`source_id` from the list) or finds a remembered
    # one again by executable and title; a person's own start falls back to the topmost window
    # when that one is not open, an automatic start does not (as without a remembered source).
    window: dict | None = None
    one_window = sys.platform == "win32" and request.kind == "window"
    if request.source_id:
        if one_window:
            window = {"hwnd": request.source_id}
        else:
            displays = [request.source_id]
    elif remembered and (request.auto or recording.video_remember is not False):
        use = recording.video_remember
        if use is None:
            use = ctx.settings.video_remember_source
        if use or request.auto:
            token = token or remembered.get("restore_token", "")
            displays = remembered.get("displays", []) or []
            vp.label = remembered.get("label", "")
            if one_window and (remembered.get("window") or {}).get("exe"):
                window = {**remembered["window"], "any": not request.auto}
    if request.auto and not fake_wanted() and not (token or displays or window):
        if sys.platform in ("darwin", "win32") and request.kind != "window":
            pass  # a Mac and Windows record the main display without asking
        else:
            return fail("not_remembered")
    log = recording.output_dir / f"{recording.session_id}_video_{seg}.log"
    cmd = recorder_command(request.kind, vp.path, ctx.settings, token, displays, log, window)
    try:
        vp.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_clean_env(),
            **procs.no_window_kwargs(),
        )
    except OSError as e:
        return fail("unsupported", f"The screen recorder did not start: {e}")
    recording.video = vp
    recording.video_segments.append(vp)
    vp.reader = asyncio.create_task(_read_events(ctx, session_id, recording, vp))
    _publish(ctx, session_id, vp)
    try:
        await asyncio.wait_for(vp.started.wait(), START_WAIT)
    except TimeoutError:
        pass
    return vp.as_state()


def _clean_env() -> dict[str, str]:
    """The recorder runs system GStreamer: never an AppImage's libraries or plugin paths."""
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("GST_") or name in ("LD_LIBRARY_PATH", "LD_PRELOAD"):
            env.pop(name, None)
    return env


async def stop_video(vp: VideoProcess | None) -> None:
    """End one recorder: a stop request (SIGTERM; its stop event on Windows, procs.py) closes
    its file cleanly (the encoder writes its last fragment); after STOP_WAIT it is killed with
    its ffmpeg children. Idempotent."""
    if vp is None or vp.process is None:
        return
    proc = vp.process
    vp.stopping = True
    if proc.returncode is None:
        await procs.stop(proc, grace=STOP_WAIT, group=True)
    if vp.reader is not None:
        try:
            await asyncio.wait_for(asyncio.shield(vp.reader), 2.0)
        except (TimeoutError, asyncio.CancelledError, Exception):
            pass


async def stop_all(recording: RecordingSession) -> None:
    await asyncio.gather(*(stop_video(v) for v in recording.video_segments))
    recording.video = None


async def snap(recording: RecordingSession, path: Path) -> float:
    """The current frame of the recording's video as a WebP at `path`. Returns when it was taken
    (unix seconds). Raises RuntimeError without a video recording now."""
    vp = recording.video
    if vp is None or vp.state != "recording" or vp.process is None:
        raise RuntimeError("No video is being recorded")
    if vp.process.stdin is None or vp.process.returncode is not None:
        raise RuntimeError("The video recorder stopped")
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    vp.snaps[str(path)] = fut
    vp.process.stdin.write(f"snap {path}\n".encode())
    await vp.process.stdin.drain()
    try:
        return await asyncio.wait_for(fut, SNAP_WAIT)
    finally:
        vp.snaps.pop(str(path), None)


def state_of(recording: RecordingSession | None) -> VideoState | None:
    if recording is None or not recording.video_segments:
        return None
    current = recording.video or recording.video_segments[-1]
    return current.as_state()


# ---- after the recording: remux, measure ---------------------------------------------------


def probe(path: Path | str) -> dict:
    """duration, width, height, fps and codec of a video file ({} when unreadable)."""
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,codec_name,avg_frame_rate:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            **procs.no_window_kwargs(),
        )
        data = json.loads(out.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        num, _, den = (stream.get("avg_frame_rate") or "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0.0
        return {
            "duration": float((data.get("format") or {}).get("duration") or 0.0),
            "width": int(stream.get("width") or 0),
            "height": int(stream.get("height") or 0),
            "codec": stream.get("codec_name") or "h264",
            "fps": round(fps, 2),
        }
    except Exception:
        return {}


def remux(src: Path, dest: Path, seconds: float | None = None) -> dict:
    """A recorder's fragmented MP4 to a plain one with the index first (faststart), the video
    copied as it is. A file cut short by a crash is read up to its last whole fragment.
    `seconds` keeps only that much of its start. Returns probe(dest); raises RuntimeError."""
    if seconds is not None and seconds <= 0.05:
        raise RuntimeError("Nothing of the video is kept")
    limit = ["-t", f"{seconds:.3f}"] if seconds is not None else []
    tmp = dest.with_name(dest.name + ".part.mp4")
    out = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-err_detect",
            "ignore_err",
            "-i",
            str(src),
            *limit,
            "-map",
            "0:v:0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(tmp),
        ],
        capture_output=True,
        text=True,
        timeout=3600,
        **procs.no_window_kwargs(),
    )
    info = probe(tmp) if tmp.exists() else {}
    if not info.get("duration"):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"The video could not be saved: {out.stderr[-300:]}")
    os.replace(tmp, dest)
    return info


def segment_from(
    src: Path,
    part: int,
    part_offset: float,
    seg: int,
    start: float,
    kind: str,
    label: str,
    keep_seconds: float | None,
):
    """Remux one recorded video file into the meeting's `video-<part>-<seg>.mp4` and describe
    it; the recorded file is removed once saved. `start`: seconds from the part's start (by its
    audio). None when nothing of it is left."""
    from ..models.session import VideoSegment

    if not src.exists() or src.stat().st_size == 0:
        return None
    keep = None if keep_seconds is None else keep_seconds - max(0.0, start)
    if keep is not None and keep <= 0.05:
        src.unlink(missing_ok=True)
        return None
    dest = src.with_name(f"video-{part}-{seg}.mp4")
    info = remux(src, dest, keep)
    src.unlink(missing_ok=True)
    return VideoSegment(
        part=part,
        start=round(max(0.0, start), 3),
        offset=round(part_offset + max(0.0, start), 3),
        duration=round(info.get("duration", 0.0), 3),
        kind=kind if kind in ("window", "monitor", "all_monitors") else "monitor",
        label=label[:120],
        width=info.get("width", 0),
        height=info.get("height", 0),
        fps=info.get("fps", 0.0),
        codec=info.get("codec", "h264"),
        path=str(dest),
        size=dest.stat().st_size,
    )


async def save_segments(
    ctx, session_id: str, recording: RecordingSession, part: int, part_offset: float
) -> list:
    """The `finish` job's video step: every segment of the recording remuxed and stored.
    Failures are logged in the history and never fail the save of the audio."""
    from ..services import history

    saved = []
    for vp in recording.video_segments:
        if vp.t_first_frame is None:
            vp.path.unlink(missing_ok=True)
            continue
        start = vp.t_first_frame - recording.started_at
        try:
            seg = await asyncio.to_thread(
                segment_from,
                vp.path,
                part,
                part_offset,
                vp.seg,
                start,
                vp.kind,
                vp.label,
                recording.keep_seconds,
            )
        except Exception as e:
            logger.warning("Video of %s not saved", session_id, exc_info=True)
            history.log(ctx, session_id, "video_save_failed", part, error=str(e)[:300])
            continue
        if seg is not None:
            saved.append(seg)
    for vp in recording.video_segments:
        log = vp.path.with_suffix(".log")
        log.unlink(missing_ok=True)
    if saved:
        ctx.repo.add_video_segments(session_id, saved)
        history.log(
            ctx,
            session_id,
            "video_saved",
            part,
            segments=len(saved),
            seconds=round(sum(s.duration for s in saved), 1),
            bytes=sum(s.size for s in saved),
        )
    return saved


async def recover_segments(
    ctx, session_id: str, folder: Path, manifest: dict, part: int, part_offset: float
) -> list:
    """Recovery: the video files a crashed recording left (its manifest's `video`), saved as
    `finish` would have; the recorders still running are stopped first."""
    from ..services import history
    from ..services.recovery import stop_orphan_recorders

    entries = manifest.get("video") or []
    started_at = manifest.get("started_at")
    files = [folder / e.get("file", "") for e in entries if e.get("file")]
    if files:
        await asyncio.to_thread(stop_orphan_recorders, [f for f in files if f.exists()])
    saved = []
    for e in entries:
        src = folder / e.get("file", "")
        t_first = e.get("t_first_frame")
        if not src.exists() or t_first is None or started_at is None:
            continue
        try:
            seg = await asyncio.to_thread(
                segment_from,
                src,
                part,
                part_offset,
                int(e.get("seg", 0)),
                float(t_first) - float(started_at),
                e.get("kind", "monitor"),
                e.get("label", ""),
                None,
            )
        except Exception as err:
            history.log(ctx, session_id, "video_save_failed", part, error=str(err)[:300])
            continue
        if seg is not None:
            saved.append(seg)
    if saved:
        ctx.repo.add_video_segments(session_id, saved)
        history.log(ctx, session_id, "video_recovered", part, segments=len(saved))
    return saved


def doctor() -> dict:
    """The recorder's own report (portal, encoders, decoder, kinds, what is missing)."""
    try:
        out = subprocess.run(
            [*recorder_base(), "doctor"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_clean_env(),
            **procs.no_window_kwargs(),
        )
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {"kinds": [], "missing": [], "error": str(e)}
    if fake_wanted():
        data["kinds"] = ["window", "monitor", "all_monitors"]
    return data
