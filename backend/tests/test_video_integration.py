# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""The screen video and key frames with the rest of the app
(docs/plans/2026-12-14-video-recording.md 6.2, 6.3, 9, 10): library sync (segments without
paths, key frames and their images), combining meetings, backups, the Obsidian export, the
records export and its offline check, a team member's move. No screen is recorded and nothing
is played: the videos are tiny files made by ffmpeg's lavfi sources (or stand-in bytes where
nothing decodes them)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mnemosyne import access
from mnemosyne.api.app import create_app
from mnemosyne.export.note_parse import PLACEHOLDER, cut, parse
from mnemosyne.export.templates import KeyframeLine, render_meeting_note
from mnemosyne.models.session import (
    Keyframe,
    ScreenItem,
    Session,
    SessionStatus,
    SummaryData,
    VideoSegment,
)
from mnemosyne.models.sync_session import SyncSession
from mnemosyne.services import keyframes, records, records_check
from mnemosyne.services.sync_state import export_session
from tests.test_handoff_v2 import (  # noqa: F401  (fixtures)
    consent,
    fakes,
    finished,
    host,
    local_meeting,
    mctx,
    member_app,
    wire,
)
from tests.test_notes_media import webp
from tests.test_recovery import fake_encoding  # noqa: F401  (a fixture)
from tests.test_sync_service import meeting, nodes, pull, sidecar  # noqa: F401  (fixtures)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 200


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tiny_mp4(path: Path, seconds: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc=d={seconds}:s=64x48:r=5", "-c:v", "mpeg4", str(path)],
        check=True,
    )  # fmt: skip
    return path


def tiny_ogg(path: Path, seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=f=300:d={seconds}",
         "-c:a", "libopus", str(path)],
        check=True,
    )  # fmt: skip
    return path


def streams(path: Path) -> list[str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0",
         str(path)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return sorted(x.strip() for x in out.stdout.splitlines() if x.strip())


def add_frame(ctx, sid: str, at: float, pad: bytes, **fields) -> Keyframe:
    image = keyframes.store_image(ctx, sid, webp(pad=pad))
    kf = Keyframe(at=at, image=image, **fields)
    ctx.repo.add_keyframe(sid, kf)
    return kf


def video_file(ctx, sid: str, name: str = "video-0-0.mp4", data: bytes = MP4) -> Path:
    path = ctx.settings.recordings_dir / sid / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---- library sync -------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_segments_travel_without_their_path_and_key_frames_with_their_images(nodes):  # noqa: F811
    a, b = nodes
    sid = meeting(a)
    path = video_file(a.ctx, sid)
    a.repo.set_video_segments(
        sid, [VideoSegment(id="v1", duration=12.0, label="DP-1", path=str(path), size=len(MP4))]
    )
    kf = add_frame(a.ctx, sid, 4.0, b"slide one", note="The plan", ocr_text="Q3 plan")

    doc = export_session(a.repo, sid, a.id)
    assert [v.path for v in doc.video_segments] == [""]  # never where it lies on the origin
    await pull(b, a)

    got = b.repo.get(sid)
    assert [(v.id, v.path, v.label, v.duration) for v in got.video_segments] == [
        ("v1", "", "DP-1", 12.0)
    ]
    assert [(k.id, k.note, k.ocr_text, k.image) for k in got.keyframes] == [
        (kf.id, "The plan", "Q3 plan", kf.image)
    ]
    data, kind = keyframes.read_image(b.ctx, sid, kf.image.split(".")[0])
    assert kind == "webp" and data == webp(pad=b"slide one")
    assert b.repo.sync_state(sid)[1] == a.repo.sync_state(sid)[1]  # arrival is not a new version

    # B edits the note; A takes it and keeps its own video path.
    b.repo.update_keyframe(sid, kf.id, note="The plan (final)")
    await pull(a, b)
    mine = a.repo.get(sid)
    assert [k.note for k in mine.keyframes] == ["The plan (final)"]
    assert [v.path for v in mine.video_segments] == [str(path)]


@pytest.mark.anyio
async def test_concurrent_key_frame_edits_merge_by_id(nodes, sidecar):  # noqa: F811
    a, b = nodes
    sid = meeting(a)
    kf = add_frame(a.ctx, sid, 4.0, b"slide")
    await pull(b, a)
    a.repo.update_keyframe(sid, kf.id, description="A chart of sales")
    add_frame(b.ctx, sid, 9.0, b"another", note="Added on B")
    await pull(b, a)  # concurrent: merged on B
    frames = {k.at: k for k in b.repo.get(sid).keyframes}
    assert frames[4.0].description == "A chart of sales"
    assert frames[9.0].note == "Added on B"
    await pull(a, b)
    assert {k.at for k in a.repo.get(sid).keyframes} == {4.0, 9.0}
    assert len(list((a.ctx.settings.keyframes_dir / sid).iterdir())) == 2  # B's image came


@pytest.mark.anyio
async def test_an_older_peer_without_the_fields_wipes_nothing(nodes):  # noqa: F811
    a, b = nodes
    sid = meeting(a)
    a.repo.set_video_segments(sid, [VideoSegment(id="v1", duration=3.0)])
    kf = add_frame(a.ctx, sid, 1.0, b"x")
    await pull(b, a)
    a.repo.update_fields(sid, name="Renamed on A")
    doc = export_session(a.repo, sid, a.id).model_dump(mode="json")
    doc.pop("video_segments")
    doc.pop("keyframes")
    old = SyncSession.model_validate(doc)
    assert old.keyframes is None and old.video_segments is None
    out = await asyncio.to_thread(b.sync.take, b.peer(a), old)
    assert out.kind in ("updated", "merged")
    got = b.repo.get(sid)
    assert got.name == "Renamed on A"
    assert [k.id for k in got.keyframes] == [kf.id]
    assert [v.id for v in got.video_segments] == ["v1"]


@pytest.mark.anyio
async def test_a_key_frame_that_does_not_match_its_sha_is_not_kept(nodes, monkeypatch):  # noqa: F811
    a, b = nodes
    sid = meeting(a)
    kf = add_frame(a.ctx, sid, 1.0, b"real")
    real = keyframes.read_image

    def forged(app, session_id, digest):
        data, kind = real(app, session_id, digest)
        return data + b"tampered", kind

    monkeypatch.setattr(keyframes, "read_image", forged)
    await pull(b, a)
    monkeypatch.setattr(keyframes, "read_image", real)
    assert keyframes.image_path(b.ctx, sid, kf.image.split(".")[0]) is None
    assert [k.id for k in b.repo.get(sid).keyframes] == [kf.id]  # the metadata is there


# ---- combining meetings -------------------------------------------------------------------------


def _wait(client, job_id, timeout=30):
    import time

    deadline = time.monotonic() + timeout
    while (job := client.get(f"/api/jobs/{job_id}").json())["status"] not in (
        "completed",
        "failed",
        "cancelled",
    ):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return job


def _recorded(ctx, name: str, seconds: float, at: datetime) -> str:
    from mnemosyne.models.session import Recording
    from mnemosyne.models.transcript import TranscriptSegment

    s = ctx.sessions.create_session(name)
    folder = ctx.settings.recordings_dir / s.id
    audio = tiny_ogg(folder / "rec_mixed.ogg", seconds)
    mic = tiny_ogg(folder / "rec_device_1.ogg", seconds)
    rec = Recording(source="mic", device_id=1, device_name="Mic", path=str(mic), created_at=at)
    ctx.sessions.set_audio(s.id, str(audio), [rec])
    ctx.sessions.set_transcript(
        s.id, [TranscriptSegment(text="hi", speaker="Ana", start=0.2, end=0.6)]
    )
    return s.id


@needs_ffmpeg
def test_combining_moves_the_video_and_key_frames_onto_one_timeline(client, ctx):
    t0 = datetime(2026, 12, 14, 10, 0)
    kept = _recorded(ctx, "Kept", 3.0, t0 + timedelta(minutes=10))
    other = _recorded(ctx, "Other", 2.0, t0)  # recorded first: part 0 of the combined meeting
    mine = video_file(ctx, kept, data=MP4 + b"kept")
    theirs = video_file(ctx, other, data=MP4 + b"other")
    ctx.repo.set_video_segments(
        kept, [VideoSegment(id="vk", part=0, start=0.5, offset=0.5, duration=2.0, path=str(mine))]
    )
    ctx.repo.set_video_segments(
        other,
        [VideoSegment(id="vo", part=0, start=0.0, offset=0.0, duration=1.5, path=str(theirs))],
    )
    fk = add_frame(ctx, kept, 1.0, b"kept frame")
    fo = add_frame(ctx, other, 1.2, b"other frame")

    job = client.post(f"/api/sessions/{kept}/combine", json={"other_id": other}).json()
    done = _wait(client, job["id"])
    assert done["status"] == "completed", done["error"]

    s = ctx.repo.get(kept)
    segs = {v.id: v for v in s.video_segments}
    assert (segs["vo"].part, segs["vo"].offset) == (0, 0.0)
    assert (segs["vk"].part, segs["vk"].offset) == (1, pytest.approx(2.5, abs=0.15))
    assert Path(segs["vk"].path) == mine  # this meeting's own file keeps its name
    moved = Path(segs["vo"].path)
    assert moved.parent.name == kept and moved.name == "video-0-1.mp4"  # video-0-0 was taken
    assert moved.read_bytes() == MP4 + b"other" and mine.read_bytes() == MP4 + b"kept"
    frames = {k.id: k.at for k in s.keyframes}
    assert frames[fo.id] == pytest.approx(1.2)
    assert frames[fk.id] == pytest.approx(3.0, abs=0.15)
    for kf in (fk, fo):
        assert keyframes.read_image(ctx, kept, kf.image.split(".")[0])[1] == "webp"
    assert not (ctx.settings.keyframes_dir / other).exists()
    assert records.verify(ctx, kept).ok


# ---- backups ------------------------------------------------------------------------------------


def _backed_up(client) -> list[str]:
    job = client.post("/api/backup").json()
    done = _wait(client, job["id"])
    assert done["status"] == "completed", done["error"]
    return done["result"]["name"]


def test_backups_take_key_frames_always_and_video_only_when_asked(settings, keystore):
    app = create_app(settings, keystore=keystore)
    ctx = app.state.ctx
    sid = ctx.sessions.create_session("Demo").id
    audio = video_file(ctx, sid, "a_mixed.ogg", b"OggS" + os.urandom(500))
    ctx.sessions.set_audio(sid, str(audio), [])
    saved = video_file(ctx, sid)
    video_file(ctx, sid, "rec1_video_0.mp4")  # still being recorded: never
    ctx.repo.set_video_segments(sid, [VideoSegment(id="v1", duration=1.0, path=str(saved))])
    kf = add_frame(ctx, sid, 0.5, b"frame")
    digest = kf.image.split(".")[0]
    with TestClient(app) as client:
        name = _backed_up(client)
        backup = settings.data_dir.parent / "backups" / name
        with tarfile.open(backup) as tar:
            names = tar.getnames()
        assert f"keyframes/{sid}/{digest}.webp" in names
        assert f"recordings/{sid}/a_mixed.ogg" in names
        assert not any("video" in n for n in names)

        ctx.settings.backup_include_video = True
        time_apart = _backed_up(client)
        with tarfile.open(settings.data_dir.parent / "backups" / time_apart) as tar:
            with_video = tar.getnames()
        assert f"recordings/{sid}/video-0-0.mp4" in with_video
        assert not any(n.endswith("_video_0.mp4") for n in with_video)

        # Restore the backup WITHOUT the video: the key frames come back from it, the video
        # files of the data set aside are linked back in.
        ctx.settings.backup_include_video = False
        assert client.post("/api/backup/restore", json={"name": name}).status_code == 200

    restarted = create_app(settings, keystore=keystore)
    with TestClient(restarted) as client:
        rctx = restarted.state.ctx
        assert keyframes.read_image(rctx, sid, digest)[0] == webp(pad=b"frame")
        assert saved.read_bytes() == MP4
        assert [v.path for v in rctx.repo.get(sid).video_segments] == [str(saved)]
        assert client.get("/api/backup").json()["last_restore"]["error"] is None


# ---- Obsidian -----------------------------------------------------------------------------------


def _vault(ctx, tmp_path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    ctx.settings.obsidian_vault_path = str(vault)
    ctx.settings.obsidian_subfolder = "notes"
    return vault / "notes"


def _export(client, sid) -> str:
    resp = client.post(f"/api/sessions/{sid}/export/obsidian")
    assert resp.status_code == 200, resp.text
    return Path(resp.json()["path"]).read_text(encoding="utf-8")


def test_the_note_has_key_frames_and_screens_with_their_images(client, ctx, tmp_path):
    folder = _vault(ctx, tmp_path)
    s = ctx.repo.save(Session(name="Review", created_at=datetime(2026, 12, 14, 9, 0)))
    kf = add_frame(
        ctx, s.id, 75.0, b"chart", note="Sales chart", description="A rising line",
        ocr_text="Q3 sales\n+12%",
    )  # fmt: skip
    add_frame(ctx, s.id, 80.0, b"maybe", origin="suggested")  # nobody accepted it: left out
    ctx.repo.update_fields(
        s.id,
        summary_data=SummaryData(
            screens=[ScreenItem(keyframe_id=kf.id, title="Sales", takeaway="Sales grew 12%")]
        ),
    )
    note = _export(client, s.id)
    files = sorted(p.name for p in (folder / "attachments").iterdir())
    assert len(files) == 1 and files[0].startswith("2026-12-14-Review-kf-")
    assert (folder / "attachments" / files[0]).read_bytes() == webp(pad=b"chart")
    assert "## Key frames" in note and "### [01:15] Sales chart" in note
    assert f"![[{files[0]}]]" in note and "A rising line" in note
    assert "> [!note]- Text on screen\n> Q3 sales\n> +12%" in note
    assert "## Screens" in note and "### Sales" in note and "Sales grew 12%" in note
    assert note.count(f"![[{files[0]}]]") == 2  # beside the screen too
    assert "[01:20]" not in note

    ctx.settings.obsidian_export_keyframes = False
    assert "## Key frames" not in _export(client, s.id)


@needs_ffmpeg
def test_the_video_goes_to_the_vault_with_its_audio_once(client, ctx, tmp_path):
    folder = _vault(ctx, tmp_path)
    ctx.settings.obsidian_export_video = True
    s = ctx.repo.save(Session(name="Demo", created_at=datetime(2026, 12, 14, 9, 0)))
    audio = tiny_ogg(ctx.settings.recordings_dir / s.id / "mixed.ogg", 4.0)
    ctx.sessions.set_audio(s.id, str(audio), [])
    video = tiny_mp4(ctx.settings.recordings_dir / s.id / "video-0-0.mp4", 2.0)
    ctx.repo.set_video_segments(
        s.id,
        [VideoSegment(id="v1", part=0, start=1.0, offset=1.0, duration=2.0, label="DP-1",
                      path=str(video), size=video.stat().st_size)],
    )  # fmt: skip
    note = _export(client, s.id)
    copy = folder / "attachments" / "2026-12-14-Demo-video-1.mp4"
    assert copy.is_file()
    assert streams(copy) == ["audio", "video"]  # the part's audio muxed in
    assert streams(video) == ["video"]  # the meeting's own copy stays video only
    assert "## Video" in note and "![[2026-12-14-Demo-video-1.mp4]]" in note
    assert "Part 1, DP-1, 0:02" in note

    os.utime(copy, ns=(1_000_000_000, 1_000_000_000))
    ctx.repo.set_meta(  # what the last export recorded, as if it had made it then
        f"vault_video:{copy}",
        json.dumps({"size": copy.stat().st_size, "mtime_ns": 1_000_000_000,
                    "source": f"v1:{video.stat().st_size}"}),
    )  # fmt: skip
    _export(client, s.id)
    assert copy.stat().st_mtime_ns == 1_000_000_000  # not copied again


def test_the_generated_sections_stay_out_of_the_merge_and_the_read_back():
    note = render_meeting_note(
        title="T",
        date=datetime(2026, 12, 14),
        participants=[],
        transcript_segments=[],
        summary="Body",
        notes="My notes",
        summary_data=SummaryData(screens=[ScreenItem(keyframe_id="k", title="S")]),
        keyframes=[KeyframeLine(at=3, file="f.webp", note="n", ocr_text="t")],
        videos=[("v.mp4", "Part 1, DP-1, 0:02")],
    )
    rest, sections = cut(note)
    assert {"screens", "keyframes", "video", "summary"} <= set(sections)
    for name in ("screens", "keyframes", "video"):
        assert PLACEHOLDER.format(name) in rest
    assert "My notes" in rest and "f.webp" not in rest and "v.mp4" not in rest
    parsed = parse(note)
    assert parsed.body == "Body" and set(parsed.sections) == set()


# ---- records ------------------------------------------------------------------------------------


def test_the_records_export_carries_key_frames_and_still_verifies(ctx, tmp_path):
    from mnemosyne.models.session import Recording, TranscriptSegment

    audio = tmp_path / "a.ogg"
    audio.write_bytes(b"OggS" + b"x" * 500)
    s = Session(
        name="Weekly",
        audio_file=str(audio),
        recordings=[Recording(source="mic", device_id=0, device_name="Mic", path=str(audio))],
        transcript=[TranscriptSegment(text="We ship.", speaker="Ana", start=0, end=2)],
        summary="Ship.",
    )
    ctx.repo.save(s)
    video = video_file(ctx, s.id)
    ctx.repo.set_video_segments(s.id, [VideoSegment(id="v1", duration=2.0, path=str(video))])
    kf = add_frame(ctx, s.id, 1.0, b"slide", note="Slide", ocr_text="Agenda")
    digest = kf.image.split(".")[0]
    assert records.seal(ctx, s.id, "transcribed") is not None

    dest = tmp_path / "export.zip"
    records.export_zip(ctx, records.ExportRequest(session_ids=[s.id]), dest)
    with zipfile.ZipFile(dest) as z:
        names = z.namelist()
        folder = names[0].split("/")[0]
        frames = json.loads(z.read(f"{folder}/keyframes.json"))
        assert [f["note"] for f in frames] == ["Slide"]
        assert z.read(f"{folder}/keyframes/{digest}.webp") == webp(pad=b"slide")
        meta = json.loads(z.read(f"{folder}/meeting.json"))
        assert meta["keyframes"][0]["ocr_text"] == "Agenda"
        assert "path" not in meta["video_segments"][0]
        record = json.loads(z.read(f"{folder}/record.json"))
        assert record["left_out"] == ["video-0-0.mp4"]
        assert not any(n.endswith(".mp4") for n in names)  # the video is not asked for
    result = records_check.check_export(dest)
    assert result.ok, [m.problems for m in result.meetings]
    assert any("video-0-0.mp4" in n for m in result.meetings for n in m.notes)

    with_video = tmp_path / "with-video.zip"
    records.export_zip(
        ctx, records.ExportRequest(session_ids=[s.id], include_video=True), with_video
    )
    with zipfile.ZipFile(with_video) as z:
        assert z.read(f"{folder}/video/video-0-0.mp4") == MP4
    assert records_check.check_export(with_video).ok

    # A changed key frame after the seal is a problem for the offline check.
    with zipfile.ZipFile(dest) as zin, zipfile.ZipFile(tmp_path / "bad.zip", "w") as zout:
        for n in zin.namelist():
            data = zin.read(n)
            if n.endswith("meeting.json"):
                m = json.loads(data)
                m["keyframes"][0]["note"] = "Forged"
                new = json.dumps(m).encode()
                old_sum, new_sum = sha(data), sha(new)
                data = new
            zout.writestr(n, data)
    with zipfile.ZipFile(tmp_path / "bad.zip") as z:
        sums = z.read("SHA256SUMS").decode().replace(old_sum, new_sum)
    bad = tmp_path / "bad2.zip"
    with zipfile.ZipFile(tmp_path / "bad.zip") as zin, zipfile.ZipFile(bad, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, sums.encode() if n == "SHA256SUMS" else zin.read(n))
    problems = [p for m in records_check.check_export(bad).meetings for p in m.problems]
    assert any("meta" in p for p in problems), problems


# ---- a team member's move -----------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_moved_meeting_brings_its_video_and_key_frames(ctx, mctx, host, wire, fakes):  # noqa: F811
    sid = local_meeting(mctx)
    consent(mctx, sid)
    path = video_file(mctx, sid, data=MP4 + b"screen")
    mctx.repo.set_video_segments(
        sid, [VideoSegment(id="v1", duration=3.0, label="DP-1", path=str(path))]
    )
    kf = add_frame(mctx, sid, 1.0, b"moved frame", note="Board")
    mctx.team_moves.queue(sid)
    host_id = await mctx.team_moves.attempt(sid)
    assert host_id
    await finished(ctx, host_id)
    with access.internally():
        got = ctx.sessions.get_session(host_id)
    assert [k.note for k in got.keyframes] == ["Board"]
    assert keyframes.read_image(ctx, host_id, kf.image.split(".")[0])[0] == webp(pad=b"moved frame")
    (seg,) = got.video_segments
    assert seg.label == "DP-1" and Path(seg.path).parent.name == host_id
    assert Path(seg.path).read_bytes() == MP4 + b"screen"
    assert mctx.repo.get(sid) is None  # moved: gone here


@pytest.mark.anyio
async def test_a_team_that_takes_no_video_refuses_the_move_and_it_stays(
    ctx,
    mctx,
    host,
    wire,
    fakes,  # noqa: F811
):
    ctx.settings.allow_video = False
    sid = local_meeting(mctx)
    consent(mctx, sid)
    path = video_file(mctx, sid)
    mctx.repo.set_video_segments(sid, [VideoSegment(id="v1", duration=3.0, path=str(path))])
    mctx.team_moves.queue(sid)
    assert await mctx.team_moves.attempt(sid) is None
    assert mctx.repo.get(sid) is not None and path.is_file()
    with access.internally():
        assert not [s for s in ctx.sessions.list_sessions() if s.status == SessionStatus.COMPLETED]
