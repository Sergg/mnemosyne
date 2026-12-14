"""Suggested key frames (services/keyframe_suggest.py, plan 7.2): scene changes of a saved video
become `suggested` frames, near-duplicates dropped, at most MAX_SUGGESTIONS a meeting. The video
is a tiny lavfi clip that changes colour; skipped without ffmpeg."""

import asyncio
import shutil
import subprocess
from datetime import datetime

import pytest

from mnemosyne.models.session import Keyframe, Session, VideoSegment
from mnemosyne.services import keyframe_suggest as ks
from mnemosyne.services.keyframe_recognition import counted

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


SOURCES = ("smptebars", "rgbtestsrc", "smptebars", "testsrc")


def _colours(path, sources=SOURCES, seconds=3):
    """A video of test pictures, `seconds` each: bars, colour bands, the same bars again, a test
    card. The two bar stretches hash the same; every change is a scene change."""
    inputs, labels = [], []
    for i, src in enumerate(sources):
        inputs += ["-f", "lavfi", "-i", f"{src}=s=160x96:r=10:d={seconds}"]
        labels.append(f"[{i}:v]")
    chain = "".join(labels) + f"concat=n={len(sources)}:v=1:a=0[v]"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", *inputs,
            "-filter_complex", chain, "-map", "[v]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return path


class _Job:
    def update(self, *args, **kwargs):
        pass


def _run(ctx, sid):
    return asyncio.run(ks.suggest_runner(ctx, sid, None)(_Job()))


def test_dhash_and_pick_drop_the_same_picture_and_frames_already_there():
    flat = bytes(range(72))
    other = bytes(reversed(range(72)))
    a, b = ks.dhash(flat), ks.dhash(other)
    assert ks.distance(a, a) == 0 and ks.distance(a, b) > ks.SAME_PICTURE
    changes = [(0.0, a), (3.0, b), (6.0, a), (9.0, b ^ 1)]
    assert ks.pick(changes, taken=[], room=10) == [0.0, 3.0]
    assert ks.pick(changes, taken=[3.5], room=10) == [0.0]  # 3.0 is next to a frame
    assert ks.pick(changes, taken=[], room=1) == [0.0]


def _meeting_with_video(ctx, tmp_path, offset=60.0):
    sid = ctx.repo.save(Session(name="Slides", created_at=datetime(2026, 12, 14, 10))).id
    path = _colours(tmp_path / "video-0-0.mp4")
    seg = VideoSegment(
        id="seg1",
        part=0,
        start=0.0,
        offset=offset,
        duration=12.0,
        kind="monitor",
        width=160,
        height=96,
        fps=10,
        codec="h264",
        path=str(path),
        size=path.stat().st_size,
    )
    ctx.repo.set_video_segments(sid, [seg])
    return sid


@needs_ffmpeg
def test_scene_changes_of_a_video(tmp_path):
    changes = ks.scene_changes(_colours(tmp_path / "v.mp4"))
    times = [round(t) for t, _ in changes]
    assert times[0] == 0 and {3, 6, 9} <= set(times)
    bars, again = changes[0][1], next(h for t, h in changes if round(t) == 6)
    assert ks.distance(bars, again) <= ks.SAME_PICTURE


@needs_ffmpeg
def test_the_job_stores_suggestions_that_stay_out_of_the_summary(ctx, tmp_path):
    sid = _meeting_with_video(ctx, tmp_path)
    assert _run(ctx, sid) == {"suggested": 3}
    frames = ctx.repo.keyframes(sid)
    # Bars, bands, card: the second stretch of bars is the same picture as the first.
    assert [round(k.at) for k in frames] == [60, 63, 69]
    assert all(k.origin == "suggested" and k.segment_id == "seg1" and k.image for k in frames)
    assert not any(counted(k) for k in frames)
    # Again: nothing new next to the frames already there.
    assert _run(ctx, sid) == {"suggested": 0}


@needs_ffmpeg
def test_off_by_default_and_capped(ctx, tmp_path, monkeypatch):
    sid = _meeting_with_video(ctx, tmp_path)
    assert ctx.settings.keyframe_auto_suggest is False
    assert ks.submit(ctx, sid) is None
    monkeypatch.setattr(ks, "MAX_SUGGESTIONS", 2)
    ctx.repo.add_keyframe(sid, Keyframe(at=500.0, origin="suggested"))
    assert _run(ctx, sid) == {"suggested": 1}
    assert sum(1 for k in ctx.repo.keyframes(sid) if k.origin == "suggested") == 2
