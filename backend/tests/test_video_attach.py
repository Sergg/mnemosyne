"""A video file put beside a meeting (services/video_attach.py): placed by its sound, moved by
hand, and an imported video file keeping its picture. Synthetic sound with a rhythm nobody
could confuse; skipped without ffmpeg."""

import shutil
import subprocess
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from mnemosyne.services import video_attach

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg"
)
RATE = 16000


def _rhythm(seconds: float, seed: int = 3) -> np.ndarray:
    """Noise bursts of random lengths: a loudness pattern that matches in one place only."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * RATE), dtype=np.float32)
    t = 0
    while t < len(out):
        n = int(rng.uniform(0.2, 1.5) * RATE)
        if rng.random() < 0.55:
            out[t : t + n] = rng.normal(0, 0.3, len(out[t : t + n]))
        t += n
    return out


def _wav(path: Path, samples: np.ndarray) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32000).astype("<i2").tobytes())
    return path


def _video(path: Path, sound: Path | None, seconds: float, codec: str = "libx264") -> Path:
    audio = ["-i", str(sound), "-c:a", "aac", "-shortest"] if sound else []
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
         f"testsrc2=size=320x240:rate=10:duration={seconds}", *audio, "-c:v", codec,
         *(["-pix_fmt", "yuv420p", "-g", "10"] if codec == "libx264" else []), str(path)],
        check=True,
    )  # fmt: skip
    return path


def _wait(client, job_id, timeout=120):
    deadline = time.monotonic() + timeout
    while (job := client.get(f"/api/jobs/{job_id}").json())["status"] not in (
        "completed",
        "failed",
        "cancelled",
    ):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return job


def _meeting(client, tmp_path, meeting_sound: np.ndarray) -> str:
    src = _wav(tmp_path / "call.wav", meeting_sound)
    with src.open("rb") as f:
        r = client.post(
            "/api/audio/import",
            files={"file": ("call.wav", f, "audio/wav")},
            data={"transcribe": "false"},
        )
    assert r.status_code == 200, r.text
    return r.json()["session"]["id"]


def _attach(client, sid, path: Path, **params):
    return client.put(
        f"/api/sessions/{sid}/video/attach",
        params={"name": path.name, **params},
        content=path.read_bytes(),
    )


def test_best_lag_finds_the_shift_and_refuses_noise():
    m = _rhythm(120)

    def loud(x):
        step = RATE // video_attach.RATE
        x = x[: len(x) // step * step].reshape(-1, step)
        return np.log10(np.mean(x * x, axis=1) * 1e9 + 1.0)

    lag, score, sure = video_attach.best_lag(loud(m[30 * RATE : 90 * RATE]), loud(m))
    assert abs(lag - 30) < 0.05 and score > 0.9 and sure
    lag, _, sure = video_attach.best_lag(
        loud(np.concatenate([_rhythm(10, 9), m[: 50 * RATE]])), loud(m)
    )
    assert abs(lag + 10) < 0.05 and sure  # it began 10 s before the meeting's audio
    for seed in range(10, 20):  # another sound: some peak, never a sure one
        assert not video_attach.best_lag(loud(_rhythm(60, seed)), loud(m))[2]
    assert video_attach.best_lag(loud(m[: 5 * RATE]), loud(m)) is None  # too short to say


@needs_ffmpeg
def test_a_video_is_placed_by_its_sound_moved_and_played(client, ctx, tmp_path):
    m = _rhythm(120)
    sid = _meeting(client, tmp_path, m)
    clip = _video(tmp_path / "zoom.mp4", _wav(tmp_path / "clip.wav", m[30 * RATE : 90 * RATE]), 60)
    r = _attach(client, sid, clip)
    assert r.status_code == 200, r.text
    job = _wait(client, r.json()["job_id"])
    assert job["status"] == "completed", job
    assert job["result"]["matched"] and abs(job["result"]["offset"] - 30) < 0.1

    s = client.get(f"/api/sessions/{sid}").json()
    (seg,) = s["video_segments"]
    assert seg["kind"] == "file" and seg["label"] == "zoom.mp4" and seg["codec"] == "h264"
    assert abs(seg["offset"] - 30) < 0.1 and abs(seg["duration"] - 60) < 0.5
    assert Path(seg["path"]).name == "video-0-0.mp4"
    assert not list(Path(seg["path"]).parent.glob(".attach-*"))  # the upload is gone
    played = client.get(f"/api/video/file/{sid}", params={"segment": seg["id"]})
    assert played.status_code == 200 and played.headers["content-type"] == "video/mp4"
    kinds = [e["kind"] for e in client.get(f"/api/sessions/{sid}/history").json()["events"]]
    assert "video_attached" in kinds

    moved = client.patch(f"/api/sessions/{sid}/video/{seg['id']}", json={"offset": 12.5})
    assert moved.status_code == 200 and moved.json()["offset"] == 12.5
    assert client.get(f"/api/sessions/{sid}").json()["video_segments"][0]["offset"] == 12.5

    # A second file the sound does not place goes where it is told, as a new file.
    other = _video(tmp_path / "slides.mp4", None, 5)
    r = _attach(client, sid, other, offset=70)
    result = _wait(client, r.json()["job_id"])["result"]
    assert result["offset"] == 70.0 and not result["matched"]
    names = sorted(
        Path(v["path"]).name for v in client.get(f"/api/sessions/{sid}").json()["video_segments"]
    )
    assert names == ["video-0-0.mp4", "video-0-1.mp4"]


@needs_ffmpeg
def test_other_codecs_are_converted_and_bad_uploads_refused(client, ctx, tmp_path):
    m = _rhythm(40)
    sid = _meeting(client, tmp_path, m)
    clip = _video(tmp_path / "old.avi", None, 3, codec="mpeg4")
    r = _attach(client, sid, clip, offset=1)
    job = _wait(client, r.json()["job_id"])
    assert job["status"] == "completed", job
    (seg,) = client.get(f"/api/sessions/{sid}").json()["video_segments"]
    assert seg["codec"] == "h264" and seg["offset"] == 1.0

    assert _attach(client, sid, tmp_path / "call.wav").status_code == 400  # not a video type
    sound_only = tmp_path / "sound.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp_path / "call.wav"), str(sound_only)],
        check=True,
    )
    assert _attach(client, sid, sound_only).status_code == 400  # no picture
    assert not list((ctx.settings.recordings_dir / sid).glob(".attach-*"))
    assert _attach(client, "nope", clip).status_code == 404


@needs_ffmpeg
def test_an_imported_video_keeps_its_picture_and_its_sound_once(client, ctx, tmp_path):
    m = _rhythm(20)
    clip = _video(tmp_path / "Weekly sync.mp4", _wav(tmp_path / "s.wav", m), 20)
    with clip.open("rb") as f:
        r = client.post(
            "/api/audio/import",
            files={"file": ("Weekly sync.mp4", f, "video/mp4")},
            data={"transcribe": "false"},
        )
    assert r.status_code == 200, r.text
    sid = r.json()["session"]["id"]
    jobs = [j for j in client.get("/api/jobs").json() if j["session_id"] == sid]
    assert [j["kind"] for j in jobs] == ["video_attach"]
    assert _wait(client, jobs[0]["id"])["status"] == "completed"
    s = client.get(f"/api/sessions/{sid}").json()
    (seg,) = s["video_segments"]
    assert seg["offset"] == 0.0 and seg["kind"] == "file" and seg["label"] == "Weekly sync.mp4"
    rec = Path(s["recordings"][0]["path"])
    assert rec.suffix == ".mka" and rec.is_file()  # the sound alone is the recording
    folder = ctx.settings.recordings_dir / sid
    assert not [
        p for p in folder.iterdir() if p.suffix == ".mp4" and not p.name.startswith("video-")
    ]
    assert not list(folder.glob(".*"))  # the original is gone
