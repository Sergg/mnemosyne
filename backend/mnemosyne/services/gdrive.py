"""A meeting's video, sound and transcript put in Google Drive, in a folder per client.

Sign-in is services/google_oauth.py (the app's one "Desktop app" client, `gdrive_client_id` /
`gdrive_client_secret`, PKCE, the browser sent back to `/api/gdrive/callback`, open to this
computer only). The scope is the whole Drive: the root folder and the client folders may be ones
the person made by hand, which a narrower scope could not see. The refresh token is kept in
`<data_dir>/gdrive.json` (owner read/write only), never in the settings; Google Calendar signs in
on its own (google_calendar.py).

An upload (`gdrive_upload` job): `<root>/<client>/` is found or made, each viewer in
`gdrive_viewers` is given read access to it once (no e-mail sent: a service account has no
mailbox), then the files go in, resumable and in pieces, replacing a file of the same name from an
earlier upload of the same meeting. The client is the meeting's organization
(services/organizations.py), else its meeting type, else "Meetings"; the person can change it.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from ..fsutil import safe_filename
from . import google_oauth

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive"
API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024  # a multiple of 256 KiB, as resumable uploads ask
DEFAULT_CLIENT = "Meetings"


class DriveError(google_oauth.GoogleError):
    pass


ACCOUNT = google_oauth.Account(
    name="Google Drive",
    scope=SCOPE,
    file="gdrive.json",
    not_connected="Google Drive is not connected (Settings → Notes)",
    expired="Google Drive sign-in expired: connect it again (Settings → Notes)",
    error=DriveError,
)
_token = google_oauth._token  # the access-token cache (shared with the calendar's sign-in)
_why = google_oauth.why


def http() -> httpx.Client:
    """The HTTP client for Google (tests replace it with a mock transport)."""
    return httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))


# ---- sign-in (services/google_oauth.py) --------------------------------------------------------


def configured(app: AppContext) -> bool:
    return google_oauth.configured(app.settings)


def status(app: AppContext) -> dict:
    return {
        **google_oauth.status(ACCOUNT, app.settings),
        "root": app.settings.gdrive_root,
        "viewers": viewers(app),
    }


def viewers(app: AppContext) -> list[str]:
    return [v.strip() for v in re.split(r"[,\s;]+", app.settings.gdrive_viewers) if "@" in v]


def start(app: AppContext, redirect_uri: str) -> str:
    """The Google sign-in address to open in a browser."""
    return google_oauth.start(ACCOUNT, app.settings, redirect_uri)


def finish(app: AppContext, code: str, state: str) -> str:
    """Trade the code from Google's redirect for tokens; returns the account's e-mail."""
    return google_oauth.finish(ACCOUNT, app.settings, code, state, http)


def disconnect(app: AppContext) -> None:
    google_oauth.disconnect(ACCOUNT, app.settings, http)


def access_token(app: AppContext) -> str:
    return google_oauth.access_token(ACCOUNT, app.settings, http)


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
                google_oauth.forget_token(ACCOUNT, self.app.settings)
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
