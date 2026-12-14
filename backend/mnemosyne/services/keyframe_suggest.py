"""Suggested key frames (docs/plans/2026-12-14-video-recording.md 7.2, `keyframe_auto_suggest`).

After a recording's video is saved, the `keyframe_suggest` job looks for scene changes in each new
segment (ffmpeg's `select='gt(scene,0.3)'` on one frame a second, plus the first frame), drops
pictures that look like one already kept (a 64-bit difference hash of a 9x8 grey thumbnail, from
the same ffmpeg pass) and stores the rest as key frames with origin "suggested". Suggestions wait
in the UI to be accepted or hidden and never reach the summary until accepted
(keyframe_recognition.counted). Never more than `MAX_SUGGESTIONS` per meeting.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from ..models.session import Keyframe, VideoSegment

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

MAX_SUGGESTIONS = 30  # per meeting
SCENE = 0.3  # ffmpeg's scene score a change must pass
SAME_PICTURE = 10  # at most this many of the 64 hash bits differ: the same picture
NEAR_SECONDS = 2.0  # a suggestion this close to a frame already there is left out
_THUMB = 9 * 8  # bytes of one grey 9x8 thumbnail
_PTS = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def dhash(thumb: bytes) -> int:
    """The difference hash of a grey 9x8 thumbnail: one bit per neighbouring pair in a row."""
    bits = 0
    for row in range(8):
        line = thumb[row * 9 : row * 9 + 9]
        for col in range(8):
            bits = (bits << 1) | (line[col] > line[col + 1])
    return bits


def distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def scene_changes(path: Path, threshold: float = SCENE) -> list[tuple[float, int]]:
    """(seconds into the video, picture hash) of its first frame and of each scene change, in
    order, sampled at one frame a second. [] when ffmpeg is missing or cannot read the file."""
    if shutil.which("ffmpeg") is None:
        return []
    chain = (
        f"fps=1,select='eq(n\\,0)+gt(scene\\,{threshold})',showinfo,"
        "scale=9:8:flags=area,format=gray"
    )
    done = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "info",
            "-i",
            str(path),
            "-an",
            "-vf",
            chain,
            "-fps_mode",
            "passthrough",  # one thumbnail per picked frame, never duplicates to fill the gaps
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        timeout=1800,
    )
    if done.returncode != 0:
        logger.info("Scene detection failed for %s: %s", path.name, done.stderr[-300:])
        return []
    times = [float(m) for m in _PTS.findall(done.stderr.decode("utf-8", "replace"))]
    thumbs = [done.stdout[i : i + _THUMB] for i in range(0, len(done.stdout), _THUMB)]
    return [(t, dhash(th)) for t, th in zip(times, thumbs, strict=False) if len(th) == _THUMB]


def pick(changes: list[tuple[float, int]], taken: list[float], room: int) -> list[float]:
    """The moments worth suggesting: not the same picture as one picked before, not within
    NEAR_SECONDS of a frame already there (`taken`, segment seconds), at most `room`."""
    out: list[float] = []
    hashes: list[int] = []
    for t, h in changes:
        if len(out) >= room:
            break
        if any(distance(h, k) <= SAME_PICTURE for k in hashes):
            continue
        hashes.append(h)
        if any(abs(t - x) < NEAR_SECONDS for x in taken):
            continue
        out.append(t)
    return out


def _suggest_segment(app: AppContext, session_id: str, seg: VideoSegment, room: int) -> int:
    """Blocking: suggestions for one saved segment. Returns how many were stored."""
    from ..storage.crypto import plaintext
    from . import keyframes

    def current() -> VideoSegment | None:
        """The segment as stored now: encryption may have moved its file meanwhile."""
        return next((v for v in app.repo.video_segments(session_id) if v.id == seg.id), None)

    seg = current() or seg
    if room <= 0 or not seg.path or not Path(seg.path).is_file():
        return 0
    with plaintext(seg.path, app.file_key) as plain:
        changes = scene_changes(Path(plain))
    if not changes:
        return 0
    have = app.repo.keyframes(session_id)
    taken = [k.at - seg.offset for k in have]
    stored = 0
    for t in pick(changes, taken, room):
        now = current()
        if now is None:  # the video was deleted meanwhile
            break
        seg = now
        try:
            data = keyframes.extract_frame(app, seg, t)
            image = keyframes.store_image(app, session_id, data)
        except keyframes.KeyframeError as e:
            logger.info("Suggested frame at %.1f s of %s not kept: %s", t, seg.id, e)
            continue
        app.repo.add_keyframe(
            session_id,
            Keyframe(
                at=round(seg.offset + t, 2), segment_id=seg.id, origin="suggested", image=image
            ),
        )
        stored += 1
    return stored


def suggest_runner(app: AppContext, session_id: str, segment_ids: list[str] | None):
    async def run(job) -> dict:
        from . import keyframes

        session = app.sessions.get_session(session_id)
        if session is None or session.shared_from:
            return {"suggested": 0}
        segments = [s for s in session.video_segments if segment_ids is None or s.id in segment_ids]
        suggested = 0
        for i, seg in enumerate(segments):
            job.update(
                f"Looking for slide changes ({i + 1} of {len(segments)})",
                progress=i / max(len(segments), 1),
            )
            already = sum(1 for k in app.repo.keyframes(session_id) if k.origin == "suggested")
            try:
                suggested += await asyncio.to_thread(
                    _suggest_segment, app, session_id, seg, MAX_SUGGESTIONS - already
                )
            except PermissionError:
                break  # locked
            except (OSError, subprocess.SubprocessError) as e:
                logger.warning("No suggestions for segment %s of %s: %s", seg.id, session_id, e)
        if suggested:
            keyframes.publish(app, session_id)
        return {"suggested": suggested}

    return run


def submit(app: AppContext, session_id: str, segment_ids: list[str] | None = None) -> str | None:
    """Queue the `keyframe_suggest` job when `keyframe_auto_suggest` is on. Returns its id."""
    if not app.settings.keyframe_auto_suggest:
        return None
    job = app.jobs.submit(
        "keyframe_suggest", suggest_runner(app, session_id, segment_ids), session_id
    )
    return job.id
