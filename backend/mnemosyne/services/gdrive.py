"""A meeting's video, sound and transcript put in Google Drive, in a folder per client.

Sign-in is Google's OAuth for installed apps: a client of type "Desktop app" from Google Cloud
(settings `gdrive_client_id` / `gdrive_client_secret`), PKCE, and the browser sent back to this
backend's own loopback address (`/api/gdrive/callback`, open to this computer only). The scope is
the whole Drive: the root folder and the client folders may be ones the person made by hand,
which a narrower scope could not see. The refresh token is kept in `<data_dir>/gdrive.json`
(owner read/write only), never in the settings.

An upload (`gdrive_upload` job): `<root>/<client>/` is found or made, each viewer in
`gdrive_viewers` is given read access to it once (no e-mail sent: a service account has no
mailbox), then the files go in, resumable and in pieces, replacing a file of the same name from an
earlier upload of the same meeting. The client is the meeting's organization
(services/organizations.py), else its meeting type, else "Meetings"; the person can change it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

from ..fsutil import replace_retry, safe_filename

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024  # a multiple of 256 KiB, as resumable uploads ask
PENDING_SECONDS = 600  # a sign-in started and not finished is forgotten after this
DEFAULT_CLIENT = "Meetings"

_lock = threading.Lock()
_pending: dict[str, tuple[str, str, float]] = {}  # state -> (verifier, redirect uri, when)
_token: dict[str, tuple[str, float]] = {}  # data dir -> (access token, expires at)


class DriveError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def http() -> httpx.Client:
    """The HTTP client for Google (tests replace it with a mock transport)."""
    return httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))


# ---- sign-in -----------------------------------------------------------------------------------


def _state_file(app: AppContext) -> Path:
    return app.settings.data_dir / "gdrive.json"


def _load(app: AppContext) -> dict:
    try:
        return json.loads(_state_file(app).read_text())
    except (OSError, ValueError):
        return {}


def _save(app: AppContext, data: dict) -> None:
    path = _state_file(app)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    replace_retry(tmp, path)


def configured(app: AppContext) -> bool:
    st = app.settings
    return bool(st.gdrive_client_id.strip() and st.gdrive_client_secret.strip())


def status(app: AppContext) -> dict:
    data = _load(app)
    return {
        "configured": configured(app),
        "connected": bool(data.get("refresh_token")) and configured(app),
        "email": data.get("email", ""),
        "root": app.settings.gdrive_root,
        "viewers": viewers(app),
    }


def viewers(app: AppContext) -> list[str]:
    return [v.strip() for v in re.split(r"[,\s;]+", app.settings.gdrive_viewers) if "@" in v]


def start(app: AppContext, redirect_uri: str) -> str:
    """The Google sign-in address to open in a browser."""
    if not configured(app):
        raise DriveError("Set the Google OAuth client ID and secret first", 409)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _lock:
        for k in [k for k, v in _pending.items() if now - v[2] > PENDING_SECONDS]:
            del _pending[k]
        _pending[state] = (verifier, redirect_uri, now)
    query = {
        "client_id": app.settings.gdrive_client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": f"{SCOPE} openid email",
        "access_type": "offline",
        "prompt": "consent",  # a refresh token every time, also when signing in again
        "code_challenge": challenge.decode().rstrip("="),
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def finish(app: AppContext, code: str, state: str) -> str:
    """Trade the code from Google's redirect for tokens; returns the account's e-mail."""
    with _lock:
        pending = _pending.pop(state, None)
    if pending is None:
        raise DriveError("This sign-in expired or was not started here; try again")
    verifier, redirect_uri, _ = pending
    st = app.settings
    with http() as c:
        r = c.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": st.gdrive_client_id.strip(),
                "client_secret": st.gdrive_client_secret.strip(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            },
        )
    if r.status_code != 200:
        raise DriveError(f"Google refused the sign-in: {_why(r)}")
    tokens = r.json()
    if not tokens.get("refresh_token"):
        raise DriveError("Google gave no refresh token; sign in again")
    email = _email_of(tokens.get("id_token", ""))
    _save(app, {"refresh_token": tokens["refresh_token"], "email": email})
    with _lock:
        _token[str(st.data_dir)] = (
            tokens["access_token"],
            time.time() + tokens.get("expires_in", 3600),
        )
    return email


def disconnect(app: AppContext) -> None:
    data = _load(app)
    if data.get("refresh_token"):
        try:
            with http() as c:
                c.post(REVOKE_URL, data={"token": data["refresh_token"]})
        except httpx.HTTPError:
            logger.info("Google Drive token not revoked (offline); forgotten here anyway")
    _state_file(app).unlink(missing_ok=True)
    with _lock:
        _token.pop(str(app.settings.data_dir), None)


def _email_of(id_token: str) -> str:
    """The e-mail in the id token Google just sent over TLS (no signature check needed)."""
    try:
        body = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return str(claims.get("email", ""))
    except (IndexError, ValueError):
        return ""


def access_token(app: AppContext) -> str:
    key = str(app.settings.data_dir)
    with _lock:
        cached = _token.get(key)
    if cached and cached[1] - 60 > time.time():
        return cached[0]
    data = _load(app)
    if not data.get("refresh_token") or not configured(app):
        raise DriveError("Google Drive is not connected (Settings → Notes)", 409)
    st = app.settings
    with http() as c:
        r = c.post(
            TOKEN_URL,
            data={
                "refresh_token": data["refresh_token"],
                "client_id": st.gdrive_client_id.strip(),
                "client_secret": st.gdrive_client_secret.strip(),
                "grant_type": "refresh_token",
            },
        )
    if r.status_code != 200:
        if r.status_code in (400, 401):
            raise DriveError(
                "Google Drive sign-in expired: connect it again (Settings → Notes)", 409
            )
        raise DriveError(f"Google did not answer: {_why(r)}", 502)
    tok = r.json()
    with _lock:
        _token[key] = (tok["access_token"], time.time() + tok.get("expires_in", 3600))
    return tok["access_token"]


def _why(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        return str(body.get("error_description") or err or r.text[:200])
    except ValueError:
        return f"HTTP {r.status_code}"


# ---- Drive -------------------------------------------------------------------------------------


def folder_id(text: str) -> str:
    """A folder id from what the person pasted: an id or a drive.google.com URL ("" = My Drive)."""
    text = text.strip()
    if not text:
        return "root"
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", text) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", text):
        return text
    raise DriveError("The Google Drive folder should be its link or its id")


def _q(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


class Drive:
    """Drive API calls with one access token (refreshed once when it runs out)."""

    ALL = {"supportsAllDrives": "true"}

    def __init__(self, app: AppContext, client: httpx.Client):
        self.app = app
        self.c = client
        self.token = access_token(app)

    def _call(self, method: str, url: str, **kw) -> httpx.Response:
        for attempt in (1, 2):
            headers = {**kw.pop("headers", {}), "Authorization": f"Bearer {self.token}"}
            r = self.c.request(method, url, headers=headers, **kw)
            if r.status_code == 401 and attempt == 1:
                with _lock:
                    _token.pop(str(self.app.settings.data_dir), None)
                self.token = access_token(self.app)
                continue
            return r
        return r

    def _ok(self, r: httpx.Response, what: str) -> dict:
        if r.status_code >= 300:
            if r.status_code == 404:
                raise DriveError(f"{what}: not found in Google Drive (check the folder link)", 404)
            raise DriveError(f"{what}: {_why(r)}", 502)
        return r.json() if r.content else {}

    def find(self, parent: str, name: str, *, folder: bool) -> str | None:
        kind = f"mimeType = '{FOLDER}'" if folder else f"mimeType != '{FOLDER}'"
        q = f"name = '{_q(name)}' and '{_q(parent)}' in parents and {kind} and trashed = false"
        r = self._call(
            "GET",
            f"{API}/files",
            params={**self.ALL, "q": q, "fields": "files(id)", "includeItemsFromAllDrives": "true",
                    "corpora": "allDrives", "pageSize": "5"},
        )  # fmt: skip
        files = self._ok(r, "Looking for " + name).get("files") or []
        return files[0]["id"] if files else None

    def check_folder(self, fid: str) -> None:
        r = self._call("GET", f"{API}/files/{fid}", params={**self.ALL, "fields": "id,mimeType"})
        if self._ok(r, "The Google Drive folder").get("mimeType") not in (FOLDER, None):
            raise DriveError("The Google Drive link is not a folder")

    def folder(self, parent: str, name: str) -> str:
        found = self.find(parent, name, folder=True)
        if found:
            return found
        r = self._call(
            "POST",
            f"{API}/files",
            params={**self.ALL, "fields": "id"},
            json={"name": name, "mimeType": FOLDER, "parents": [parent]},
        )
        return self._ok(r, "Making the folder " + name)["id"]

    def share_read(self, fid: str, email: str) -> bool:
        """Read access for `email` on `fid`, once. True when it was added now."""
        r = self._call(
            "GET",
            f"{API}/files/{fid}/permissions",
            params={**self.ALL, "fields": "permissions(emailAddress,role)"},
        )
        have = self._ok(r, "Reading who the folder is shared with").get("permissions") or []
        if any((p.get("emailAddress") or "").lower() == email.lower() for p in have):
            return False
        r = self._call(
            "POST",
            f"{API}/files/{fid}/permissions",
            params={**self.ALL, "sendNotificationEmail": "false"},
            json=dict(type="user", role="reader", emailAddress=email),  # a Drive permission
        )
        self._ok(r, f"Sharing the folder with {email}")
        return True

    def upload(
        self,
        path: Path,
        parent: str,
        name: str,
        mime: str,
        progress: Callable[[int], None] | None = None,
    ) -> str:
        """A resumable upload in CHUNK pieces; a file of that name in `parent` is replaced (a new
        version of it), so sending a meeting again does not make copies. Returns the file id."""
        size = path.stat().st_size
        existing = self.find(parent, name, folder=False)
        if existing:
            r = self._call(
                "PATCH",
                f"{UPLOAD}/{existing}",
                params={**self.ALL, "uploadType": "resumable"},
                headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)},
                json={},
            )
        else:
            r = self._call(
                "POST",
                UPLOAD,
                params={**self.ALL, "uploadType": "resumable"},
                headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)},
                json={"name": name, "parents": [parent]},
            )
        if r.status_code >= 300:
            self._ok(r, "Uploading " + name)
        session = r.headers.get("location")
        if not session:
            raise DriveError(f"Uploading {name}: Google gave no upload address", 502)
        sent = 0
        with path.open("rb") as f:
            while True:
                chunk = f.read(CHUNK)
                end = sent + len(chunk) - 1
                rng = f"bytes {sent}-{end}/{size}" if chunk else f"bytes */{size}"
                r = self.c.put(session, content=chunk, headers={"Content-Range": rng})
                if r.status_code in (200, 201):
                    if progress:
                        progress(size)
                    return r.json().get("id", existing or "")
                if r.status_code != 308:
                    raise DriveError(f"Uploading {name}: {_why(r)}", 502)
                got = r.headers.get("range")  # "bytes=0-<last>"
                sent = int(got.rsplit("-", 1)[1]) + 1 if got else sent + len(chunk)
                f.seek(sent)
                if progress:
                    progress(sent)
                if not chunk:
                    raise DriveError(f"Uploading {name}: Google did not take the end of it", 502)


# ---- what goes up ------------------------------------------------------------------------------


def client_name(app: AppContext, session) -> str:
    """The client folder's name for a meeting: its project's, else its organization, else its
    type, else Meetings."""
    from . import organizations, projects

    if folder := projects.drive_folder(app.settings, session):
        return folder

    try:
        org = organizations.for_meeting(
            app, session.name, list(dict.fromkeys([*session.attendees, *session.participants]))
        )
    except Exception:
        org = None
    if org and org.name.strip():
        return org.name.strip()
    if session.meeting_type and session.meeting_type != "none":
        return session.meeting_type
    return DEFAULT_CLIENT


def safe_name(text: str) -> str:
    """A Drive folder or file name: what Windows forbids becomes "_" (readable), the rest as
    fsutil.safe_filename (the same name whichever computer uploads)."""
    return safe_filename(re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", text), fallback=DEFAULT_CLIENT)


def plan(app: AppContext, session) -> list[dict]:
    """The files an upload of this meeting makes: [{name, kind}] (video, audio, transcript)."""
    from ..export.obsidian import note_stem

    stem = safe_name(note_stem(session))
    files: list[dict] = []
    segs = [v for v in sorted(session.video_segments, key=lambda v: v.offset) if v.path]
    for n, _seg in enumerate(segs, 1):
        suffix = f"-{n}" if len(segs) > 1 else ""
        files.append({"name": f"{stem} - video{suffix}.mp4", "kind": "video"})
    if session.audio_file:
        ext = Path(session.audio_file).name.removesuffix(".enc").rsplit(".", 1)[-1]
        files.append({"name": f"{stem} - audio.{ext}", "kind": "audio"})
    if session.transcript:
        files.append({"name": f"{stem} - transcript.md", "kind": "transcript"})
    return files


MIME = {
    "video": "video/mp4",
    "transcript": "text/markdown",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
}


def upload_runner(app: AppContext, session_id: str, client: str):
    """The `gdrive_upload` job."""

    async def run(job) -> dict:
        import asyncio

        return await asyncio.to_thread(_upload, app, session_id, client, job)

    return run


def _upload(app: AppContext, session_id: str, client: str, job) -> dict:
    from ..api.routes.export import TranscriptOptions, _render_one
    from ..export.video import _write_copy
    from ..storage.crypto import plaintext
    from . import history

    session = app.sessions.get_session(session_id)
    if session is None:
        raise DriveError("The meeting is gone", 404)
    files = plan(app, session)
    if not files:
        raise DriveError("This meeting has no video, audio or transcript to send")
    client = safe_name(client or client_name(app, session))
    work = Path(tempfile.mkdtemp(dir=_work_dir(app)))
    try:
        # The files on disk first (decrypted, the video with its sound), then the upload.
        job.update("Preparing the files", progress=0.02)
        local: list[tuple[dict, Path]] = []
        segs = [v for v in sorted(session.video_segments, key=lambda v: v.offset) if v.path]
        videos = iter(segs)
        for f in files:
            if f["kind"] == "video":
                seg = next(videos)
                if not Path(seg.path).is_file():
                    continue
                target = work / f["name"]
                _write_copy(app, session, seg, Path(seg.path), target)
                local.append((f, target))
            elif f["kind"] == "audio":
                target = work / f["name"]
                with plaintext(session.audio_file, app.file_key) as plain:
                    shutil.copyfile(plain, target)
                local.append((f, target))
            else:
                made = _render_one(
                    app, session, ["properties", "participants", "transcript"], False,
                    TranscriptOptions(),
                )  # fmt: skip
                target = work / f["name"]
                target.write_text(made.markdown)
                local.append((f, target))
        total = sum(p.stat().st_size for _, p in local) or 1
        with http() as c:
            drive = Drive(app, c)
            root = folder_id(app.settings.gdrive_root)
            if root != "root":
                drive.check_folder(root)
            job.update(f"Folder {client}", progress=0.05)
            folder = drive.folder(root, client)
            shared = [v for v in viewers(app) if drive.share_read(folder, v)]
            done = 0
            for f, path in local:
                base = done

                def step(n: int, base=base, name=f["name"]) -> None:
                    job.update(f"Uploading {name}", progress=0.05 + 0.95 * (base + n) / total)

                drive.upload(path, folder, f["name"], _mime(f), step)
                done += path.stat().st_size
        url = f"https://drive.google.com/drive/folders/{folder}"
        history.log(
            app, session_id, "gdrive_uploaded", None,
            folder=client, files=[f["name"] for f, _ in local], shared=shared,
        )  # fmt: skip
        return {"folder": client, "url": url, "files": len(local), "shared": shared}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _mime(f: dict) -> str:
    if f["kind"] == "audio":
        return MIME.get(f["name"].rsplit(".", 1)[-1], "application/octet-stream")
    return MIME[f["kind"]]


def _work_dir(app: AppContext) -> Path:
    folder = app.settings.data_dir / ".exports"  # on disk: video does not fit the RAM scratch
    folder.mkdir(parents=True, exist_ok=True)
    return folder
