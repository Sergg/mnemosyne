"""The screen video and key frames of a meeting in the Obsidian vault
(docs/plans/2026-12-14-video-recording.md 10).

`keyframe_files` copies the key frames' images (decrypted, checked against their sha) into the
note's attachments/ folder, as the images of the notes are (`<stem>-kf-<sha8>.<ext>`), and gives
the note's "## Key frames" lines. `video_files` copies each video segment as
`<stem>-video-<n>.mp4` WITH the meeting's audio of that stretch muxed in (the video is copied,
the audio encoded to AAC; the copy inside Mnemosyne stays video only), once: a copy whose size
and mtime are what the last export recorded (repository meta `vault_video:<path>`), made from
the same segment, is not made again. A segment whose file is not on this computer (recorded
elsewhere) keeps an earlier copy if there is one, else it is left out. Removing video in the app
never removes a copy in the vault.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..fsutil import replace_retry
from ..models.session import Session, VideoSegment, keyframe_sha
from .templates import KeyframeLine

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

_CHARS = re.compile(r"[\\/:*?\"<>|#^\[\]]")
META = "vault_video:"


def safe_stem(stem: str) -> str:
    return _CHARS.sub("_", stem)


def _tag(sha: str) -> str:
    """8 hex digits of `sha` that are not all digits (redact_exports would rewrite those)."""
    return next((sha[i : i + 8] for i in range(0, 64, 8) if not sha[i : i + 8].isdigit()), sha[:8])


def keyframe_files(
    ctx: AppContext, session: Session, folder: Path, stem: str
) -> tuple[Callable[[str], str | None], list[KeyframeLine]]:
    """The key frames' images written to `folder` (attachments/) when missing or of another
    size: (key frame id -> file name or None, the "## Key frames" entries). Suggested frames
    nobody accepted stay out."""
    from ..services import keyframes

    stem = safe_stem(stem)
    files: dict[str, str] = {}  # key frame id -> file name
    by_sha: dict[str, str | None] = {}
    shown = [kf for kf in session.keyframes if kf.origin != "suggested"]
    for kf in shown:
        sha = keyframe_sha(kf)
        if not sha:
            continue
        if sha not in by_sha:
            by_sha[sha] = None
            try:
                data, kind = keyframes.read_image(ctx, session.id, sha)
                name = f"{stem}-kf-{_tag(sha)}.{kind}"
                target = folder / name
                if not (target.is_file() and target.stat().st_size == len(data)):
                    folder.mkdir(parents=True, exist_ok=True)
                    part = target.with_name(target.name + ".part")
                    part.write_bytes(data)
                    replace_retry(part, target)
                by_sha[sha] = name
            except FileNotFoundError:
                logger.debug("Key frame %s of %s is not on this computer", sha[:12], session.id)
            except Exception:
                logger.warning("Could not copy key frame %s to the vault", sha[:12], exc_info=True)
        if by_sha[sha]:
            files[kf.id] = by_sha[sha]  # type: ignore[assignment]
    lines = [
        KeyframeLine(
            at=kf.at,
            file=files.get(kf.id),
            note=kf.note,
            description=kf.description or "",
            ocr_text=kf.ocr_text or "",
        )
        for kf in shown
    ]
    return files.get, lines


def _clock(seconds: float) -> str:
    seconds = max(0, round(seconds))
    h, rest = divmod(seconds, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def caption(seg: VideoSegment) -> str:
    """ "Part N, source, duration"."""
    source = seg.label or {"window": "a window", "all_monitors": "all monitors"}.get(
        seg.kind, "a monitor"
    )
    return f"Part {seg.part + 1}, {source}, {_clock(seg.duration)}"


def video_files(
    ctx: AppContext, session: Session, folder: Path, stem: str
) -> list[tuple[str, str]]:
    """Each video segment copied to `folder` (attachments/) with its audio: [(file, caption)]."""
    stem = safe_stem(stem)
    out: list[tuple[str, str]] = []
    for n, seg in enumerate(sorted(session.video_segments, key=lambda v: v.offset), 1):
        name = f"{stem}-video-{n}.mp4"
        target = folder / name
        source = Path(seg.path) if seg.path else None
        if source is None or not source.is_file():
            if target.is_file():  # an earlier copy: the video is elsewhere now
                out.append((name, caption(seg)))
            continue
        key = f"{seg.id}:{source.stat().st_size}"
        if _unchanged(ctx, target, key):
            out.append((name, caption(seg)))
            continue
        try:
            folder.mkdir(parents=True, exist_ok=True)
            _write_copy(ctx, session, seg, source, target)
            st = target.stat()
            ctx.repo.set_meta(
                META + str(target),
                json.dumps({"size": st.st_size, "mtime_ns": st.st_mtime_ns, "source": key}),
            )
            out.append((name, caption(seg)))
        except Exception:
            logger.warning("Could not copy video %s of %s to the vault", seg.id, session.id,
                           exc_info=True)  # fmt: skip
            if target.is_file():
                out.append((name, caption(seg)))
    return out


def _unchanged(ctx: AppContext, target: Path, key: str) -> bool:
    if not target.is_file():
        return False
    try:
        was = json.loads(ctx.repo.get_meta(META + str(target)) or "{}")
    except ValueError:
        return False
    st = target.stat()
    return (
        was.get("source") == key
        and was.get("size") == st.st_size
        and was.get("mtime_ns") == st.st_mtime_ns
    )


def _write_copy(
    ctx: AppContext, session: Session, seg: VideoSegment, source: Path, target: Path
) -> None:
    """The segment with the meeting's audio from `seg.offset` for its duration muxed in; the
    video alone when there is no audio here (or ffmpeg cannot add it)."""
    from ..storage.crypto import plaintext

    part = target.with_name(f".{target.name}.part")
    audio = Path(session.audio_file) if session.audio_file else None
    try:
        with plaintext(source, ctx.file_key) as video:
            done = None
            if audio is not None and audio.is_file():
                with plaintext(audio, ctx.file_key) as sound:
                    cmd = [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-i", str(video),
                        "-ss", f"{max(0.0, seg.offset):.3f}", "-t", f"{max(0.1, seg.duration):.3f}",
                        "-i", str(sound),
                        "-map", "0:v:0", "-map", "1:a:0?",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                        "-movflags", "+faststart", "-f", "mp4", str(part),
                    ]  # fmt: skip
                    done = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
                    if done.returncode != 0:
                        logger.warning(
                            "Video %s: the audio could not be added (%s); copying the video only",
                            seg.id, done.stderr[-300:],
                        )  # fmt: skip
            if done is None or done.returncode != 0:
                shutil.copyfile(video, part)
        replace_retry(part, target)
    finally:
        part.unlink(missing_ok=True)
