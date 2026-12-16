"""A markdown download with the meeting's key frames and video (api/routes/export.py
`_media_sections`, `render_zip`): words only in the .md, the files too in the zip."""

import io
import zipfile

from tests.test_video_attach import _rhythm, _video, _wait, _wav, needs_ffmpeg

RATE = 16000


def _meeting_with_video(client, tmp_path) -> str:
    clip = _video(tmp_path / "Demo call.mp4", _wav(tmp_path / "s.wav", _rhythm(12)), 12)
    with clip.open("rb") as f:
        r = client.post(
            "/api/audio/import",
            files={"file": ("Demo call.mp4", f, "video/mp4")},
            data={"transcribe": "false"},
        )
    sid = r.json()["session"]["id"]
    for j in client.get("/api/jobs").json():
        if j["session_id"] == sid:
            _wait(client, j["id"])
    kf = client.post(f"/api/sessions/{sid}/keyframes", json={"at": 3.0, "note": "Roadmap slide"})
    assert kf.status_code == 200, kf.text
    return sid


@needs_ffmpeg
def test_markdown_names_frames_and_video_and_the_zip_carries_them(client, ctx, tmp_path):
    sid = _meeting_with_video(client, tmp_path)
    parts = {"parts": ["keyframes", "video"], "obsidian": False}

    md = client.post(f"/api/sessions/{sid}/export/markdown", json=parts).json()["markdown"]
    assert "## Key frames" in md and "Roadmap slide" in md and "## Video" in md
    assert "attachments/" not in md and "![[" not in md  # no files behind a plain download

    r = client.post(f"/api/sessions/{sid}/export/markdown/zip", json=parts)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = z.namelist()
    note = next(n for n in names if n.endswith(".md"))
    files = [n for n in names if n.startswith("attachments/")]
    assert any(n.endswith(".webp") for n in files) and any(n.endswith(".mp4") for n in files)
    text = z.read(note).decode()
    for f in files:
        assert "](attachments/" in text and f.split("/", 1)[1].split(".")[-1] in text
    assert not list((ctx.settings.data_dir / ".exports").iterdir())  # nothing left behind

    # Obsidian style keeps the vault's embeds.
    r = client.post(f"/api/sessions/{sid}/export/markdown/zip", json={**parts, "obsidian": True})
    obs = zipfile.ZipFile(io.BytesIO(r.content))
    assert "![[" in obs.read(next(n for n in obs.namelist() if n.endswith(".md"))).decode()


def test_parts_without_media_are_left_out(client, ctx, tmp_path):
    r = client.post(
        "/api/audio/import",
        files={"file": ("x.wav", _wav(tmp_path / "x.wav", _rhythm(2)).read_bytes(), "audio/wav")},
        data={"transcribe": "false"},
    )
    sid = r.json()["session"]["id"]
    md = client.post(
        f"/api/sessions/{sid}/export/markdown",
        json={"parts": ["screens", "keyframes", "video"]},
    ).json()["markdown"]
    assert "## Key frames" not in md and "## Video" not in md and "## Screens" not in md
