"""Google Drive (services/gdrive.py, api/routes/gdrive.py) against a fake Google: sign-in with
PKCE, the client folder made once and shared read-only with the viewers once, resumable uploads
in pieces, and a second upload replacing the files instead of copying them. Never the network."""

import base64
import json
import sys
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mnemosyne.models.transcript import TranscriptSegment
from mnemosyne.services import gdrive
from tests.test_video_attach import _rhythm, _video, _wait, _wav, needs_ffmpeg

SA = "am-copilot-sa@example.iam.gserviceaccount.com"


class FakeGoogle:
    def __init__(self):
        self.items: dict[str, dict] = {
            "ROOTF": {"name": "Clients", "mime": gdrive.FOLDER, "parent": None}
        }
        self.perms: dict[str, list[dict]] = {}
        self.sessions: dict[str, dict] = {}
        self.uploads: list[tuple[str, int]] = []  # (name, bytes) of finished uploads
        self.puts = 0
        self.token_calls: list[dict] = []
        self.n = 0

    def _id(self) -> str:
        self.n += 1
        return f"id{self.n}"

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = req.url
        if url.host == "oauth2.googleapis.com" and url.path == "/token":
            form = parse_qs(req.content.decode())
            self.token_calls.append(form)
            claims = base64.urlsafe_b64encode(
                json.dumps({"email": "me@vrp.test"}).encode()
            ).decode()
            return httpx.Response(
                200,
                json={
                    "access_token": "AT",
                    "expires_in": 3600,
                    "refresh_token": "RT",
                    "id_token": f"h.{claims}.s",
                },
            )
        if url.host == "oauth2.googleapis.com":
            return httpx.Response(200)
        assert req.headers.get("authorization") == "Bearer AT" or url.host == "upload.example"
        p = url.path
        if p == "/drive/v3/files" and req.method == "GET":
            q = url.params["q"]
            name = q.split("name = '")[1].split("'")[0]
            parent = q.split("and '")[1].split("'")[0]
            folder = "mimeType = " in q
            hits = [
                {"id": k}
                for k, v in self.items.items()
                if v["name"] == name
                and v["parent"] == parent
                and (v["mime"] == gdrive.FOLDER) == folder
            ]
            return httpx.Response(200, json={"files": hits})
        if p.startswith("/drive/v3/files/") and p.endswith("/permissions"):
            fid = p.split("/")[4]
            if req.method == "GET":
                return httpx.Response(200, json={"permissions": self.perms.get(fid, [])})
            assert url.params["sendNotificationEmail"] == "false"
            body = json.loads(req.content)
            assert body["role"] == "reader" and body["type"] == "user"
            self.perms.setdefault(fid, []).append(
                {"emailAddress": body["emailAddress"], "role": "reader"}
            )
            return httpx.Response(200, json={})
        if p.startswith("/drive/v3/files/") and req.method == "GET":
            fid = p.split("/")[4]
            if fid not in self.items:
                return httpx.Response(404, json={"error": {"message": "File not found"}})
            return httpx.Response(200, json={"id": fid, "mimeType": self.items[fid]["mime"]})
        if p == "/drive/v3/files" and req.method == "POST":
            body = json.loads(req.content)
            fid = self._id()
            self.items[fid] = {
                "name": body["name"],
                "mime": body["mimeType"],
                "parent": body["parents"][0],
            }
            return httpx.Response(200, json={"id": fid})
        if p.startswith("/upload/drive/v3/files"):
            sid = self._id()
            existing = p.split("/")[-1] if req.method == "PATCH" else None
            meta = json.loads(req.content or b"{}")
            self.sessions[sid] = {
                "size": int(req.headers["x-upload-content-length"]),
                "got": 0,
                "existing": existing,
                "meta": meta,
            }
            return httpx.Response(200, headers={"location": f"https://upload.example/s/{sid}"})
        if url.host == "upload.example":
            s = self.sessions[p.split("/")[-1]]
            self.puts += 1
            s["got"] += len(req.content)
            if s["got"] < s["size"]:
                return httpx.Response(308, headers={"range": f"bytes=0-{s['got'] - 1}"})
            if s["existing"]:
                fid = s["existing"]
                name = self.items[fid]["name"]
            else:
                fid = self._id()
                name = s["meta"]["name"]
                self.items[fid] = {"name": name, "mime": "file", "parent": s["meta"]["parents"][0]}
            self.uploads.append((name, s["got"]))
            return httpx.Response(200, json={"id": fid})
        raise AssertionError(f"unexpected {req.method} {url}")  # fmt: skip


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(
        gdrive, "http", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler))
    )
    monkeypatch.setattr(gdrive, "CHUNK", 256 * 1024)  # several pieces for small files
    gdrive._token.clear()
    return fake


def _connect(client, ctx):
    ctx.settings.gdrive_client_id = "cid.apps.googleusercontent.com"
    ctx.settings.gdrive_client_secret = "secret"
    ctx.settings.gdrive_viewers = SA
    ctx.settings.gdrive_root = "https://drive.google.com/drive/folders/ROOTF?usp=sharing"
    url = client.post("/api/gdrive/connect").json()["url"]
    q = parse_qs(urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"] and "drive" in q["scope"][0]
    assert q["redirect_uri"][0].endswith("/api/gdrive/callback")
    r = client.get("/api/gdrive/callback", params={"code": "C", "state": q["state"][0]})
    assert r.status_code == 200 and "me@vrp.test" in r.text
    return q


def test_folder_ids_and_client_names():
    assert gdrive.folder_id("") == "root"
    assert gdrive.folder_id("https://drive.google.com/drive/folders/1AbC_d-EF?usp=x") == "1AbC_d-EF"
    assert gdrive.folder_id("1AbCdEfGhIjK") == "1AbCdEfGhIjK"
    with pytest.raises(gdrive.DriveError):
        gdrive.folder_id("not a folder")
    assert gdrive.safe_name("A/B: c") == "A_B_ c"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes (Windows has no 0o600)")
def test_sign_in_needs_the_client_and_a_live_state(client, ctx, google):
    assert client.post("/api/gdrive/connect").status_code == 409  # no OAuth client yet
    q = _connect(client, ctx)
    assert client.get("/api/gdrive/status").json()["connected"] is True
    assert google.token_calls[0]["code_verifier"][0]  # PKCE
    # The same state twice (a replay) is refused.
    r = client.get("/api/gdrive/callback", params={"code": "C", "state": q["state"][0]})
    assert r.status_code == 400
    assert (ctx.settings.data_dir / "gdrive.json").stat().st_mode & 0o077 == 0
    assert "RT" not in json.dumps(client.get("/api/settings").json())
    client.delete("/api/gdrive")
    assert client.get("/api/gdrive/status").json()["connected"] is False


@needs_ffmpeg
def test_a_meeting_goes_to_its_client_folder_shared_once(client, ctx, google, tmp_path):
    clip = _video(tmp_path / "Kickoff.mp4", _wav(tmp_path / "s.wav", _rhythm(20)), 20)
    with clip.open("rb") as f:
        sid = client.post(
            "/api/audio/import",
            files={"file": ("Kickoff.mp4", f, "video/mp4")},
            data={"transcribe": "false"},
        ).json()["session"]["id"]
    for j in client.get("/api/jobs").json():
        if j["session_id"] == sid:
            _wait(client, j["id"])
    ctx.sessions.set_transcript(
        sid, [TranscriptSegment(start=0, end=2, text="Hello", speaker="Ann")]
    )

    plan = client.get(f"/api/sessions/{sid}/gdrive").json()
    assert plan["reason"].startswith("Connect") and plan["configured"] is False
    _connect(client, ctx)
    plan = client.get(f"/api/sessions/{sid}/gdrive").json()
    assert plan["reason"] == "" and plan["client"] == "Meetings"
    assert [f["kind"] for f in plan["files"]] == ["video", "audio", "transcript"]

    job = _wait(
        client, client.post(f"/api/sessions/{sid}/gdrive", json={"client": "Acme"}).json()["job_id"]
    )
    assert job["status"] == "completed", job
    folder = next(k for k, v in google.items.items() if v["name"] == "Acme")
    assert google.items[folder]["parent"] == "ROOTF"
    assert google.perms[folder] == [{"emailAddress": SA, "role": "reader"}]
    names = sorted(n for n, _ in google.uploads)
    assert len(names) == 3 and names[0].endswith("audio.ogg") and names[2].endswith("video.mp4")
    assert google.puts > 3  # in pieces
    assert job["result"]["url"].endswith(folder) and job["result"]["shared"] == [SA]

    # Again: same folder, not shared twice, files replaced (no new items).
    before = len(google.items)
    job = _wait(
        client, client.post(f"/api/sessions/{sid}/gdrive", json={"client": "Acme"}).json()["job_id"]
    )
    assert job["status"] == "completed" and job["result"]["shared"] == []
    assert len(google.items) == before and len(google.perms[folder]) == 1
    kinds = [e["kind"] for e in client.get(f"/api/sessions/{sid}/history").json()["events"]]
    assert kinds.count("gdrive_uploaded") == 2
    assert not list((ctx.settings.data_dir / ".exports").iterdir())


def test_not_while_the_recording_is_saved(client, ctx, google, tmp_path):
    from mnemosyne.models.session import SessionStatus

    _connect(client, ctx)
    sid = client.post(
        "/api/audio/import",
        files={"file": ("x.wav", _wav(tmp_path / "x.wav", _rhythm(2)).read_bytes(), "audio/wav")},
        data={"transcribe": "false"},
    ).json()["session"]["id"]
    ctx.sessions.set_status(sid, SessionStatus.ENCODING)
    assert client.get(f"/api/sessions/{sid}/gdrive").json()["reason"].startswith("The recording")
    assert client.post(f"/api/sessions/{sid}/gdrive", json={}).status_code == 409


def test_a_wrong_root_says_so(client, ctx, google, tmp_path):
    _connect(client, ctx)
    ctx.settings.gdrive_root = "https://drive.google.com/drive/folders/NOPE123456"
    sid = client.post(
        "/api/audio/import",
        files={"file": ("x.wav", _wav(tmp_path / "x.wav", _rhythm(2)).read_bytes(), "audio/wav")},
        data={"transcribe": "false"},
    ).json()["session"]["id"]
    job = _wait(client, client.post(f"/api/sessions/{sid}/gdrive", json={}).json()["job_id"])
    assert job["status"] == "failed" and "not found" in job["error"]
