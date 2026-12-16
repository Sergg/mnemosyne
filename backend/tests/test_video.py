"""Screen video with a recording (audio/video.py, mnemosyne/screen) and key frames
(services/keyframes.py). The recorder records its test picture (`--fake bars`), never the
screen; skipped without ffmpeg."""

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mnemosyne.audio import video
from mnemosyne.screen.media import layout
from mnemosyne.screen.portal import Stream

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg"
)


@pytest.fixture(autouse=True)
def fake_screen(monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_SCREEN_FAKE", "1")


def _wait(client, job_id, timeout=60):
    deadline = time.monotonic() + timeout
    while (job := client.get(f"/api/jobs/{job_id}").json())["status"] not in (
        "completed",
        "failed",
        "cancelled",
    ):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return job


def _until(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.1)


def test_layout_places_monitors_by_their_geometry():
    w, h, boxes = layout([Stream(1, 0, 0, 2560, 1440), Stream(2, 2560, 200, 1920, 1080)], 3840)
    assert w == 3840 and w % 2 == 0 and h % 2 == 0
    assert boxes[0].x == 0 and boxes[0].y == 0
    assert boxes[1].x > boxes[0].x + boxes[0].w - 4 and boxes[1].y > 0
    one = layout([Stream(7, 100, 100, 1280, 720)], 1920)
    assert one[:2] == (1280, 720) and one[2][0].x == 0  # never scaled up, placed at 0


def test_remembered_sources_never_show_the_token(client, ctx):
    ctx.video_sources.put("window", {"restore_token": "secret", "label": "Firefox"})
    listed = client.get("/api/video/remembered").json()
    assert listed == [{"kind": "window", "label": "Firefox", "at": listed[0]["at"]}]
    assert "secret" not in json.dumps(listed)
    client.delete("/api/video/remembered", params={"kind": "window"})
    assert client.get("/api/video/remembered").json() == []


def test_an_automatic_recording_needs_a_remembered_source(client, ctx, fake_pipewire, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_SCREEN_FAKE")
    started = client.post(
        "/api/audio/start",
        json={"device_ids": [1], "video": {"kind": "window", "auto": True}},
    ).json()
    assert started["video"]["state"] == "failed" and started["video"]["code"] == "not_remembered"
    assert ctx.active_recordings[started["session_id"]].is_recording  # the audio goes on
    client.post(f"/api/audio/stop/{started['session_id']}", json={"transcribe": False})


def test_no_video_on_a_dedicated_team_server(client, ctx, fake_pipewire, monkeypatch):
    monkeypatch.setattr(video, "team_refusal", lambda settings: True)
    started = client.post(
        "/api/audio/start", json={"device_ids": [1], "video": {"kind": "monitor"}}
    ).json()
    assert started["video"]["code"] == "team"
    client.post(f"/api/audio/stop/{started['session_id']}", json={"transcribe": False})


@needs_ffmpeg
def test_record_snap_stop_play_and_delete_the_video(client, ctx, fake_pipewire):
    started = client.post(
        "/api/audio/start", json={"device_ids": [1], "video": {"kind": "monitor"}}
    ).json()
    sid = started["session_id"]
    assert started["video"]["state"] in ("starting", "recording")
    recording = ctx.active_recordings[sid]
    _until(lambda: recording.video is not None and recording.video.state == "recording")
    # In step with the audio: the first frame is shortly after the audio started.
    assert 0 <= recording.video.t_first_frame - recording.started_at < 5
    active = client.get("/api/audio/active").json()[0]
    assert active["video"]["state"] == "recording" and active["video"]["label"] == "Test picture"
    time.sleep(1.0)
    frame = client.post(f"/api/sessions/{sid}/keyframes", json={"note": "the roadmap"})
    assert frame.status_code == 200, frame.text
    kf = frame.json()
    assert kf["image"].split("@")[0].endswith(".webp") and kf["note"] == "the roadmap"
    image = client.get(f"/api/sessions/{sid}/keyframes/{kf['id']}/image")
    assert image.status_code == 200 and image.content[8:12] == b"WEBP"
    time.sleep(1.5)
    stop = client.post(f"/api/audio/stop/{sid}", json={"transcribe": False}).json()
    assert _wait(client, stop["job_id"])["status"] == "completed"
    session = client.get(f"/api/sessions/{sid}").json()
    [seg] = session["video_segments"]
    assert seg["part"] == 0 and seg["kind"] == "monitor" and seg["codec"] == "h264"
    assert seg["duration"] > 1.5 and seg["width"] > 0 and Path(seg["path"]).name == "video-0-0.mp4"
    assert abs(seg["offset"] - seg["start"]) < 1e-6
    # The frame taken while recording learnt its segment.
    assert session["keyframes"][0]["segment_id"] == seg["id"]
    # No recorder files are left behind.
    folder = ctx.settings.recordings_dir / sid
    assert not list(folder.glob("*_video_*"))
    # Played with ranges.
    part = client.get(
        f"/api/video/file/{sid}", params={"segment": seg["id"]}, headers={"Range": "bytes=0-99"}
    )
    assert part.status_code == 206 and len(part.content) == 100
    assert part.headers["content-type"] == "video/mp4"
    # A frame from the saved video, then moved.
    later = client.post(f"/api/sessions/{sid}/keyframes", json={"at": seg["offset"] + 1.0}).json()
    assert later["segment_id"] == seg["id"]
    moved = client.patch(
        f"/api/sessions/{sid}/keyframes/{later['id']}", json={"at": seg["offset"] + 0.5}
    ).json()
    assert moved["at"] == round(seg["offset"] + 0.5, 2)
    assert client.post(f"/api/sessions/{sid}/keyframes", json={"at": 9999}).status_code == 409
    history = [e["kind"] for e in ctx.repo.events(sid)]
    assert "video_started" in history and "video_saved" in history
    # Only the video goes; the audio and the frames stay (once the frames were read).
    _until(lambda: not ctx.jobs.list(session_id=sid, active_only=True), 60)
    gone = client.delete(f"/api/sessions/{sid}/video")
    assert gone.status_code == 200, gone.text
    after = gone.json()
    assert after["video_segments"] == [] and after["audio_file"] and len(after["keyframes"]) == 2
    assert not Path(seg["path"]).exists()
    assert client.get(f"/api/sessions/{sid}/keyframes/{kf['id']}/image").status_code == 200
    assert client.delete(f"/api/sessions/{sid}/keyframes/{kf['id']}").status_code == 200
    assert len(client.get(f"/api/sessions/{sid}/keyframes").json()) == 1


@needs_ffmpeg
def test_switching_the_source_starts_a_new_segment(client, ctx, fake_pipewire):
    sid = client.post(
        "/api/audio/start", json={"device_ids": [1], "video": {"kind": "monitor"}}
    ).json()["session_id"]
    recording = ctx.active_recordings[sid]
    _until(lambda: recording.video is not None and recording.video.state == "recording")
    time.sleep(1.0)
    state = client.post(f"/api/audio/video/{sid}/switch", json={"kind": "window"}).json()
    assert state["kind"] == "window"
    _until(lambda: recording.video.seg == 1 and recording.video.state == "recording")
    time.sleep(1.0)
    stop = client.post(f"/api/audio/stop/{sid}", json={"transcribe": False}).json()
    assert _wait(client, stop["job_id"])["status"] == "completed"
    segs = client.get(f"/api/sessions/{sid}").json()["video_segments"]
    assert [s["kind"] for s in segs] == ["monitor", "window"]
    assert segs[1]["offset"] >= segs[0]["offset"] + segs[0]["duration"] - 0.5


@needs_ffmpeg
def test_the_screen_can_be_added_to_a_recording_started_with_audio_only(client, ctx, fake_pipewire):
    sid = client.post("/api/audio/start", json={"device_ids": [1]}).json()["session_id"]
    recording = ctx.active_recordings[sid]
    assert recording.video is None
    time.sleep(1.0)
    state = client.post(f"/api/audio/video/{sid}/switch", json={"kind": "monitor"}).json()
    assert state["kind"] == "monitor"
    _until(lambda: recording.video is not None and recording.video.state == "recording")
    time.sleep(1.0)
    stop = client.post(f"/api/audio/stop/{sid}", json={"transcribe": False}).json()
    assert _wait(client, stop["job_id"])["status"] == "completed"
    segs = client.get(f"/api/sessions/{sid}").json()["video_segments"]
    assert [s["kind"] for s in segs] == ["monitor"] and segs[0]["offset"] > 0.5


@needs_ffmpeg
def test_a_recording_cut_short_by_a_crash_is_still_saved(tmp_path):
    """SIGKILL of the recorder: the encoder still closes the file; a torn tail is read up to its
    last whole fragment."""
    out = tmp_path / "rec_video_0.mp4"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mnemosyne.screen", "record", "--fake", "bars", str(out)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    first = json.loads(proc.stdout.readline())
    assert first["ev"] == "started" and first["t_first_frame"] > 0
    time.sleep(4.5)
    proc.kill()
    proc.wait()
    _until(lambda: out.exists() and out.stat().st_size > 0, 10)
    time.sleep(1.0)
    with out.open("r+b") as f:  # a torn last fragment
        f.truncate(out.stat().st_size - 300)
    seg = video.segment_from(out, 1, 100.0, 0, 0.5, "monitor", "Test", None)
    assert seg is not None and seg.duration >= 1.5 and seg.offset == 100.5
    assert Path(seg.path).name == "video-1-0.mp4" and not out.exists()


@needs_ffmpeg
def test_silence_stop_cuts_the_video_too(tmp_path):
    out = tmp_path / "r_video_0.mp4"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mnemosyne.screen", "record", "--fake", "bars", str(out)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    proc.stdout.readline()
    time.sleep(4.0)
    proc.terminate()
    assert proc.wait(15) == 0
    seg = video.segment_from(out, 0, 0.0, 0, 1.0, "monitor", "T", keep_seconds=3.0)
    assert seg is not None and seg.duration <= 2.3  # 3 s of audio kept, the video starts at 1 s


@needs_ffmpeg
def test_recovery_saves_the_video_of_a_crashed_recording(app, ctx, monkeypatch):
    """The backend died while recording: the next start saves the audio and the video it
    left (the manifest's `video`), the recorder that still ran stopped first."""
    from fastapi.testclient import TestClient

    from mnemosyne.models.session import SessionStatus
    from mnemosyne.services import recovery
    from tests.test_recovery import fake_encoding, wait_for, write_wav  # noqa: F401

    async def convert_to_opus(wav):
        ogg = wav.with_suffix(".ogg")
        wav.rename(ogg)
        return ogg

    def mix_audio_files(inputs, output):
        output = Path(output).with_suffix(".ogg")
        output.write_bytes(b"mixed")
        return output

    monkeypatch.setattr(recovery, "convert_to_opus", convert_to_opus)
    monkeypatch.setattr(recovery, "mix_audio_files", mix_audio_files)
    ctx.settings.auto_transcribe = False
    sid = ctx.sessions.create_session("Crash").id
    ctx.sessions.set_status(sid, SessionStatus.RECORDING)
    folder = ctx.settings.recordings_dir / sid
    write_wav(folder / "rec1_device_1.wav", 2.0)
    out = folder / "rec1_video_0.mp4"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mnemosyne.screen", "record", "--fake", "bars", str(out)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    first = json.loads(proc.stdout.readline())
    started_at = first["t_first_frame"] / 1e9 - 0.4
    (folder / "recording-rec1.json").write_text(
        json.dumps(
            {
                "recording_id": "rec1",
                "part": 0,
                "started_at": started_at,
                "tracks": [
                    {
                        "device_id": 1,
                        "device_name": "Mic",
                        "source": "mic",
                        "wav": "rec1_device_1.wav",
                    }
                ],
                "video": [
                    {
                        "seg": 0,
                        "file": out.name,
                        "kind": "window",
                        "label": "Slides",
                        "t_first_frame": first["t_first_frame"] / 1e9,
                    }
                ],
            }
        )
    )
    time.sleep(3.0)
    try:
        with TestClient(app) as client:  # startup recovery; the orphan recorder is stopped
            (job,) = wait_for(ctx, "recover", timeout=60)
            assert job.status == "completed", job.error
            session = client.get(f"/api/sessions/{sid}").json()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(10)
    [seg] = session["video_segments"]
    assert seg["kind"] == "window" and seg["label"] == "Slides"
    assert seg["duration"] > 1.0 and abs(seg["start"] - 0.4) < 0.05
    assert not out.exists() and Path(seg["path"]).exists()


def test_a_stop_is_not_a_failed_capture_while_the_video_finishes(monkeypatch, tmp_path):
    """The audio recorders exit at once, the video takes seconds: the level watcher must not
    read their exit as "stopped recording" in that time (red notices at every stop)."""
    import asyncio

    from mnemosyne.audio import capture

    rec = capture.RecordingSession(session_id="s", output_dir=tmp_path, is_recording=True)
    seen = []

    async def slow_video(recording):
        seen.append(recording.is_recording)

    monkeypatch.setattr(video, "stop_all", slow_video)
    asyncio.run(capture.stop_capture(rec))
    assert seen == [False] and rec.is_recording is False


@needs_ffmpeg
def test_key_frames_are_lossless(tmp_path):
    """Lossy WebP halved the colour resolution and smeared small screen text: snaps are
    lossless (VP8L), exactly the pixels of the frame."""
    from mnemosyne.screen.media import snap_command

    w, h = 64, 36
    frame = bytes(range(256)) * (w * h // 256) + bytes(w * h // 2)
    out = tmp_path / "f.webp"
    done = subprocess.run(snap_command(w, h, str(out)), input=frame, capture_output=True)
    assert done.returncode == 0, done.stderr
    data = out.read_bytes()
    assert data[:4] == b"RIFF" and data[12:16] == b"VP8L"
