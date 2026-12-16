"""A video file put beside a meeting's audio (a call's own recording: Zoom, Meet, OBS...).

The meeting's audio stays the timeline. The video becomes a `VideoSegment` of kind "file" like
the screen recorder's: H.264 is copied as it is, anything else is encoded to H.264 (what every
player of ours plays). Where it goes on the timeline: the offset given, else where its sound
matches the meeting's (`align`: cross-correlation of 100 Hz loudness envelopes), else the start.
An imported video file (POST /api/audio/import) keeps its video the same way, at its part.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from ..fsutil import replace_retry

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

RATE = 100  # envelope frames a second (10 ms)
SAMPLE_RATE = 8000
VIDEO_LISTEN = 15 * 60  # seconds of the video's sound matched against the meeting
MEETING_LISTEN = 8 * 3600  # at most this much of the meeting's audio is read
MIN_SCORE = 0.3  # correlation (about Pearson's r at the best lag) for an automatic place
MIN_Z = 6.0  # the peak over the other lags, in standard deviations (unrelated sound: ~3.7)
MIN_RATIO = 1.3  # the peak over the runner-up a second or more away (unrelated: <= 1.2)
MIN_SECONDS = 20  # shorter sound than this is not matched
EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".3gp"}


class AttachError(Exception):
    pass


def has_video(path: Path | str) -> bool:
    from ..audio.video import probe

    return probe(path).get("width", 0) > 0


def envelope(path: Path | str, seconds: float | None = None) -> np.ndarray:
    """Log loudness every 10 ms of the file's sound (empty without sound). Streams, so hours
    of audio stay a few MB."""
    limit = ["-t", f"{seconds:.0f}"] if seconds else []
    proc = subprocess.Popen(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            str(path),
            *limit,
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    step = SAMPLE_RATE // RATE
    out: list[np.ndarray] = []
    rest = b""
    assert proc.stdout is not None
    try:
        while True:
            chunk = proc.stdout.read(step * 2 * RATE * 10)  # 10 s
            if not chunk:
                break
            chunk = rest + chunk
            whole = len(chunk) // (step * 2) * step * 2
            rest = chunk[whole:]
            if not whole:
                continue
            x = np.frombuffer(chunk[:whole], dtype="<i2").astype(np.float32).reshape(-1, step)
            out.append(np.log10(np.mean(x * x, axis=1) + 1.0))
    finally:
        proc.stdout.close()
        proc.wait()
    return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)


def best_lag(video: np.ndarray, meeting: np.ndarray) -> tuple[float, float, bool] | None:
    """(seconds on the meeting's timeline where the video's t=0 is, score, sure), or None when
    the sound is too short to say. Negative: the video started before the meeting's audio.
    `sure`: the peak stands out (MIN_Z deviations above the other lags and MIN_RATIO times the
    runner-up away from it); unrelated sound always has some peak, never one like that."""
    if len(video) < MIN_SECONDS * RATE or len(meeting) < MIN_SECONDS * RATE:
        return None

    def norm(x: np.ndarray) -> np.ndarray:
        x = x - x.mean()
        sd = x.std()
        return x / sd if sd > 1e-6 else x

    v, m = norm(video.astype(np.float64)), norm(meeting.astype(np.float64))
    n = len(v) + len(m) - 1
    size = 1 << (n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(m, size) * np.conj(np.fft.rfft(v, size)), size)
    # corr[k] = sum_i v[i] m[i + k]; negative k wrap to the end of the array.
    lags = np.concatenate([np.arange(0, len(m)), np.arange(-(len(v) - 1), 0)])
    values = np.concatenate([corr[: len(m)], corr[size - (len(v) - 1) :]])
    # A score is a mean over the overlapping stretch, which must be half the clip (or all of
    # the meeting's audio): a few seconds at an edge match anything.
    overlap = np.minimum(len(v), np.minimum(len(m) - lags, len(v) + lags)).astype(np.float64)
    need = min(len(v), len(m), max(MIN_SECONDS * RATE, len(v) // 2))
    ok = overlap >= need
    if not ok.any():
        return None
    scores = np.where(ok, values / np.maximum(overlap, 1.0), np.nan)
    i = int(np.nanargmax(scores))
    peak = float(scores[i])
    rest = scores.copy()
    rest[max(0, i - RATE) : i + RATE] = np.nan  # the peak's own shoulders
    sure = False
    if np.isfinite(rest).sum() > 10:
        runner = float(np.nanmax(rest))
        z = (peak - float(np.nanmean(rest))) / max(float(np.nanstd(rest)), 1e-9)
        sure = z >= MIN_Z and peak >= MIN_RATIO * max(runner, 1e-9)
    else:  # (almost) the same length: one lag, nothing to compare it with
        sure = peak >= 0.6
    return round(float(lags[i]) / RATE, 2), round(peak, 3), sure


def align(
    video_file: Path | str, meeting_audio: Path | str, file_key
) -> tuple[float, float] | None:
    """Where the video's sound is in the meeting's audio: (offset, score) or None."""
    from ..storage.crypto import plaintext

    v = envelope(video_file, VIDEO_LISTEN)
    if len(v) < MIN_SECONDS * RATE:
        return None
    with plaintext(meeting_audio, file_key) as plain:
        m = envelope(plain, MEETING_LISTEN)
    found = best_lag(v, m)
    if found is None or found[1] < MIN_SCORE or not found[2]:
        logger.info("Video not placed by its sound (%s)", found)
        return None
    return found[0], found[1]


def make_video(src: Path, dest: Path, trim: float = 0.0) -> dict:
    """The file's first video stream into `dest` (MP4, index first, no sound): copied when it is
    H.264, else encoded to H.264. `trim` seconds cut from its start. Returns probe(dest) plus
    `trimmed`: what was really cut (a copy cuts at a keyframe, a little earlier)."""
    from ..audio.video import probe

    info = probe(src)
    if not info.get("width"):
        raise AttachError("This file has no video")
    copy = info.get("codec") == "h264"
    codec = (
        ["-c:v", "copy"]
        if copy
        else [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            "scale='min(1920,iw)':-2",
        ]
    )
    seek = ["-ss", f"{trim:.3f}"] if trim > 0.05 else []
    tmp = dest.with_name(dest.name + ".part.mp4")
    done = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            *seek,
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            *codec,
            "-movflags",
            "+faststart",
            str(tmp),
        ],
        capture_output=True,
        text=True,
        timeout=6 * 3600,
    )
    out = probe(tmp) if tmp.exists() else {}
    if done.returncode != 0 or not out.get("duration"):
        tmp.unlink(missing_ok=True)
        raise AttachError(f"The video could not be saved: {done.stderr[-300:]}")
    replace_retry(tmp, dest)
    trimmed = 0.0
    if seek:
        trimmed = max(0.0, info.get("duration", 0.0) - out["duration"]) if copy else trim
    return {**out, "trimmed": trimmed}


def free_name(folder: Path, part: int) -> Path:
    """recordings/<id>/video-<part>-<n>.mp4 with an n no file (sealed or not) uses yet."""
    taken = set()
    for p in folder.glob(f"video-{part}-*.mp4*"):
        m = re.match(rf"video-{part}-(\d+)\.mp4", p.name)
        if m:
            taken.add(int(m.group(1)))
    n = 0
    while n in taken:
        n += 1
    return folder / f"video-{part}-{n}.mp4"


def attach_runner(
    app: AppContext,
    session_id: str,
    src: Path,
    name: str,
    offset: float | None,
    *,
    match_sound: bool = True,
    remove_src: bool = True,
    part: int | None = None,
):
    """The `video_attach` job. `offset`: its place on the timeline (None: by its sound, else
    0). `part`: an imported part's own video (placed at that part's start)."""

    async def run(job) -> dict:
        from ..audio.video import probe
        from ..models.session import VideoSegment
        from . import history
        from .encryption import seal_session_media
        from .keyframe_suggest import submit as suggest_frames
        from .parts import offsets, part_of

        try:
            session = app.sessions.get_session(session_id)
            if session is None:
                raise AttachError("The meeting is gone")
            starts = offsets(session)
            place, score, matched = offset, None, False
            if part is not None:
                place = starts.get(part, 0.0)
            elif place is None and match_sound and session.audio_file:
                job.update("Matching the video's sound to the meeting", progress=0.1)
                found = await asyncio.to_thread(align, src, session.audio_file, app.file_key)
                if found is not None:
                    place, score = found
                    matched = True
            place = place or 0.0
            trim = max(0.0, -place)
            seg_part = part if part is not None else part_of(max(0.0, place), starts)
            folder = app.settings.recordings_dir / session_id
            folder.mkdir(parents=True, exist_ok=True)
            dest = free_name(folder, seg_part)
            info = probe(src)
            job.update(
                "Saving the video"
                if info.get("codec") == "h264"
                else "Converting the video to H.264 (this can take a while)",
                progress=0.3,
            )
            out = await asyncio.to_thread(make_video, src, dest, trim)
            at = max(0.0, place + out["trimmed"])
            seg = VideoSegment(
                part=seg_part,
                start=round(max(0.0, at - starts.get(seg_part, 0.0)), 3),
                offset=round(at, 3),
                duration=round(out.get("duration", 0.0), 3),
                kind="file",
                label=name[:120],
                width=out.get("width", 0),
                height=out.get("height", 0),
                fps=out.get("fps", 0.0),
                codec=out.get("codec", "h264"),
                path=str(dest),
                size=dest.stat().st_size,
            )
            if app.sessions.get_session(session_id) is None:  # deleted meanwhile
                dest.unlink(missing_ok=True)
                raise AttachError("The meeting is gone")
            app.repo.add_video_segments(session_id, [seg])
            await asyncio.to_thread(seal_session_media, app, session_id)
            history.log(
                app,
                session_id,
                "video_attached",
                seg_part,
                file=name,
                offset=seg.offset,
                seconds=seg.duration,
                matched=matched,
            )
            app.bus.publish(
                {"type": "session", "session_id": session_id, "status": "video_attached"}
            )
            suggest_frames(app, session_id, [seg.id])
            return {"segment": seg.id, "offset": seg.offset, "matched": matched, "score": score}
        finally:
            if remove_src:
                src.unlink(missing_ok=True)

    return run


def submit(app: AppContext, session_id: str, src: Path, name: str, offset=None, **kw) -> str:
    job = app.jobs.submit(
        "video_attach", attach_runner(app, session_id, src, name, offset, **kw), session_id
    )
    return job.id


def audio_only(src: Path) -> Path | None:
    """The file's sound alone beside it (`<name>.mka`, copied, not re-encoded): what an
    imported video keeps as its recording once its picture is a video segment. None when the
    copy fails (then the original stays the recording)."""
    dest = src.with_name(src.stem + ".audio.mka")
    done = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-c:a",
            "copy",
            str(dest),
        ],
        capture_output=True,
        timeout=3600,
    )
    if done.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        return None
    return dest


def team_refusal(settings) -> bool:
    from ..audio.video import team_refusal as refused

    return refused(settings)


def disk_ok(folder: Path, need: int) -> bool:
    try:
        return shutil.disk_usage(folder).free > need + 1_000_000_000
    except OSError:
        return True
