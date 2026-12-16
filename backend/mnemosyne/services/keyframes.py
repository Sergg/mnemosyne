"""Key frames: moments of a meeting's screen video kept as images
(docs/plans/2026-12-14-video-recording.md 7).

A key frame is taken from the recorder while video records (`snap`: its newest frame, full
quality, no decoding) or cut from a saved video segment (ffmpeg through `plaintext()`). The
image is a WebP in `<data_dir>/keyframes/<session>/<sha256>.webp` (sealed `.enc` with encryption
at rest), kept when the meeting's audio and video are deleted, like the images in the notes.
`Session.keyframes` holds the metadata (repository `add_keyframe` & co., each a new version of
the meeting). Reading them (OCR, a vision model's description) is the `keyframes` job in
services/keyframe_recognition.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..fsutil import replace_retry
from ..models.session import Keyframe, Session, VideoSegment, keyframe_sha
from .notes_media import SHA, _checked, dimensions, sniff

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

MAX_BYTES = 8_000_000  # a key frame as stored (2560 px WebP of a busy screen stays far below)


class KeyframeError(ValueError):
    status = 400


class NoVideo(KeyframeError):
    status = 409


def folder(app: AppContext, session_id: str) -> Path:
    return _checked(app.settings.keyframes_dir, session_id)


def image_path(app: AppContext, session_id: str, sha: str) -> Path | None:
    """The image's file (plain or `.enc`), None when it is not here."""
    if not SHA.match(sha or ""):
        return None
    base = folder(app, session_id)
    for ext in ("webp", "jpeg"):
        for name in (f"{sha}.{ext}.enc", f"{sha}.{ext}"):
            if (base / name).is_file():
                return base / name
    return None


def read_image(app: AppContext, session_id: str, sha: str) -> tuple[bytes, str]:
    """(bytes, "webp" | "jpeg"): checked against their sha and their magic number.
    FileNotFoundError when they are not here, PermissionError when locked."""
    from ..storage.crypto import plaintext

    file = image_path(app, session_id, sha)
    if file is None:
        raise FileNotFoundError(sha)
    with plaintext(file, app.file_key) as plain:
        data = plain.read_bytes()
    kind = sniff(data)
    if kind is None or hashlib.sha256(data).hexdigest() != sha:
        raise FileNotFoundError(sha)  # not what it claims to be: never served
    return data, kind


def store_image(app: AppContext, session_id: str, data: bytes) -> str:
    """Keep an image (WebP or JPEG by magic number) as one of the meeting's key frames. Returns
    the Keyframe.image value `<sha>.<ext>@<w>x<h>`."""
    from ..storage.crypto import encrypt_file

    kind = sniff(data)
    if kind is None:
        raise KeyframeError("A key frame must be a WebP or JPEG image")
    if len(data) > MAX_BYTES:
        raise KeyframeError("The key frame is too large")
    size = dimensions(data, kind) or (0, 0)
    sha = hashlib.sha256(data).hexdigest()
    base = folder(app, session_id)
    base.mkdir(parents=True, exist_ok=True)
    if image_path(app, session_id, sha) is None:
        part = base / f"{sha}.{kind}.part"
        part.write_bytes(data)
        final = base / f"{sha}.{kind}"
        replace_retry(part, final)
        if app.settings.encrypt_at_rest and app.file_key is not None:
            encrypt_file(final, app.file_key)
    return f"{sha}.{kind}@{size[0]}x{size[1]}"


def remove_image_if_unused(app: AppContext, session_id: str, sha: str) -> None:
    if any(keyframe_sha(k) == sha for k in app.repo.keyframes(session_id)):
        return
    file = image_path(app, session_id, sha)
    if file is not None:
        file.unlink(missing_ok=True)


def segment_at(session: Session, at: float) -> VideoSegment | None:
    """The video segment that shows the moment `at` of the meeting's timeline."""
    best = None
    for seg in session.video_segments:
        if seg.offset - 0.05 <= at < seg.offset + max(seg.duration, 0.0) + 0.05:
            best = seg  # a later segment (a new source) wins over an overlapping earlier one
    return best


def extract_frame(app: AppContext, seg: VideoSegment, seconds: float) -> bytes:
    """One frame of a saved segment, `seconds` into it, as a lossless WebP (long side at most
    2560): the frame exactly as the video has it."""
    from ..screen.media import webp_args
    from ..storage.crypto import plaintext

    if not seg.path or not Path(seg.path).is_file():
        raise NoVideo("The video of this moment is not on this computer")
    seconds = max(0.0, min(seconds, max(0.0, seg.duration - 0.05)))
    with (
        plaintext(seg.path, app.file_key) as plain,
        tempfile.TemporaryDirectory(dir=app.settings.data_dir) as tmp,
    ):
        out = Path(tmp) / "frame.webp"
        done = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{seconds:.3f}",
                "-i",
                str(plain),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(2560,iw)':-2",
                *webp_args(100),
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if done.returncode != 0 or not out.exists():
            raise KeyframeError(f"The frame could not be read: {done.stderr[-200:]}")
        return out.read_bytes()


async def snap_now(app: AppContext, session_id: str) -> tuple[bytes, float, str | None]:
    """The current frame of the recording in progress: (WebP bytes, timeline seconds, segment
    id None: the segment is saved later). Raises NoVideo without video recording now."""
    from ..audio.video import snap

    recording = app.active_recordings.get(session_id)
    if recording is None or not recording.is_recording:
        raise NoVideo("Not recording: give the time of the frame")
    base = folder(app, session_id)
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / f".snap-{os.getpid()}-{time.monotonic_ns()}.webp"
    try:
        taken = await snap(recording, tmp)
    except RuntimeError as e:
        raise NoVideo(str(e)) from e
    try:
        data = tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)
    _, part_offset = recording.clock_start or (recording.part, 0.0)
    return data, round(part_offset + max(0.0, taken - recording.started_at), 2), None


async def create(
    app: AppContext,
    session_id: str,
    at: float | None,
    note: str = "",
    origin: str = "manual",
    by: str = "",
) -> Keyframe:
    """A new key frame: now from the recorder (`at` None) or from the saved video at `at`."""
    session = app.sessions.get_session(session_id)
    if session is None:
        raise KeyError(session_id)
    segment_id = None
    if at is None:
        data, at, segment_id = await snap_now(app, session_id)
    else:
        seg = segment_at(session, at)
        if seg is None:
            raise NoVideo("There is no video at this moment")
        data = await asyncio.to_thread(extract_frame, app, seg, at - seg.offset)
        segment_id = seg.id
    image = await asyncio.to_thread(store_image, app, session_id, data)
    kf = Keyframe(
        at=round(at, 2),
        segment_id=segment_id,
        note=note.strip()[:500],
        origin=origin,  # type: ignore[arg-type]
        image=image,
        created_by=by,
    )
    app.repo.add_keyframe(session_id, kf)
    publish(app, session_id)
    return kf


def link_segments(app: AppContext, session_id: str, segments: list[VideoSegment]) -> None:
    """After a recording's video was saved: key frames taken from the recorder learn their
    segment."""
    if not segments:
        return
    frames = app.repo.keyframes(session_id)
    changed = False
    out = []
    for kf in frames:
        if kf.segment_id is None and kf.origin in ("manual", "bookmark"):
            seg = next(
                (s for s in segments if s.offset - 0.5 <= kf.at <= s.offset + s.duration + 0.5),
                None,
            )
            if seg is not None:
                kf = kf.model_copy(update={"segment_id": seg.id})
                changed = True
        out.append(kf)
    if changed:
        app.repo.set_keyframes(session_id, out)


def publish(app: AppContext, session_id: str) -> None:
    app.bus.publish({"type": "keyframes", "session_id": session_id})


def remove_session(app: AppContext, session_id: str) -> None:
    import shutil

    try:
        shutil.rmtree(folder(app, session_id), ignore_errors=True)
    except ValueError:
        pass


def move_session(app: AppContext, src: str, dst: str) -> int:
    """Combining meetings: `src`'s key frame images become `dst`'s. Returns files moved."""
    if src == dst:
        return 0
    source, target = folder(app, src), folder(app, dst)
    if not source.is_dir():
        return 0
    target.mkdir(parents=True, exist_ok=True)
    moved = 0
    for file in source.iterdir():
        if file.is_file() and not file.name.endswith(".part"):
            dest = target / file.name
            if not dest.exists():
                replace_retry(file, dest)
                moved += 1
    remove_session(app, src)
    return moved


def total_bytes(app: AppContext, session_id: str) -> int:
    try:
        base = folder(app, session_id)
    except ValueError:
        return 0
    return sum(f.stat().st_size for f in base.iterdir() if f.is_file()) if base.is_dir() else 0
