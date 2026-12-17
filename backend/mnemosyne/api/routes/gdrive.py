"""Google Drive: connect an account, and send a meeting's video, sound and transcript into its
client's folder (services/gdrive.py). The owner's own Drive: owner channel only."""

import asyncio
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from ...models.base import ApiModel
from ...models.session import SessionStatus
from ...services import gdrive
from ...services.origin import require_local_audio
from ..auth import require_owner_channel
from ..context import AppContext, get_ctx

router = APIRouter(tags=["gdrive"])
OWNER = [Depends(require_owner_channel)]


class DriveStatus(ApiModel):
    configured: bool  # the OAuth client ID and secret are set
    connected: bool
    email: str
    root: str
    viewers: list[str]


class DriveConnect(ApiModel):
    url: str  # open it in a browser on this computer


class DriveFile(ApiModel):
    name: str
    kind: str  # video | audio | transcript


class DrivePlan(ApiModel):
    client: str  # the folder under the root the files go into (the meeting's client)
    files: list[DriveFile]
    viewers: list[str]  # given read access to the client folder
    reason: str = ""  # why nothing can be sent, else ""
    configured: bool  # the OAuth client is set (else the Export tab shows no Drive section)


class DriveUpload(ApiModel):
    client: str = ""  # "" = the suggested client folder


class DriveJob(ApiModel):
    job_id: str


def _fail(e: gdrive.DriveError):
    raise HTTPException(status_code=e.status, detail=str(e)) from e


@router.get("/api/gdrive/status", response_model=DriveStatus, dependencies=OWNER)
async def drive_status(ctx: AppContext = Depends(get_ctx)):
    return gdrive.status(ctx)


@router.post("/api/gdrive/connect", response_model=DriveConnect, dependencies=OWNER)
async def drive_connect(request: Request, ctx: AppContext = Depends(get_ctx)):
    """Start the Google sign-in; Google sends the browser back to /api/gdrive/callback here."""
    try:
        return DriveConnect(url=gdrive.start(ctx, callback_url(request, "/api/gdrive/callback")))
    except gdrive.DriveError as e:
        _fail(e)


def callback_url(request: Request, path: str) -> str:
    """Where Google sends the browser back: this backend's loopback address. The socket's own
    port (not the Host header, which a proxy may have changed); the team listener is HTTPS on
    another port, so the main port is used for it."""
    server = request.scope.get("server") or ("127.0.0.1", 8008)
    port = 8008 if request.scope.get("state", {}).get("on_team_port") else server[1]
    return f"http://127.0.0.1:{port}{path}"


@router.get("/api/gdrive/callback", response_class=HTMLResponse, include_in_schema=False)
async def drive_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    ctx: AppContext = Depends(get_ctx),
):
    """Where Google's sign-in lands (this computer only: auth.py LOCAL_PATHS)."""
    if error or not code:
        return page("Google Drive was not connected", error or "No answer from Google", ok=False)
    try:
        email = await asyncio.to_thread(gdrive.finish, ctx, code, state)
    except gdrive.DriveError as e:
        return page("Google Drive was not connected", str(e), ok=False)
    ctx.bus.publish({"type": "gdrive", "connected": True})
    return page("Google Drive connected", f"Signed in as {email}. You can close this tab.")


def page(title: str, text: str, ok: bool = True) -> HTMLResponse:
    """The page the browser shows after Google's sign-in."""
    color = "#34d399" if ok else "#f87171"
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><title>{escape(title)}</title>"
        f"<body style='font:16px system-ui;background:#0b0f19;color:#ddd;display:grid;"
        f"place-items:center;height:100vh;margin:0'><div><h2 style='color:{color}'>"
        f"{escape(title)}</h2><p>{escape(text)}</p></div>",
        status_code=200 if ok else 400,
    )


@router.delete("/api/gdrive", dependencies=OWNER)
async def drive_disconnect(ctx: AppContext = Depends(get_ctx)):
    await asyncio.to_thread(gdrive.disconnect, ctx)
    return {"connected": False}


def _busy(ctx: AppContext, session) -> str:
    """Why the meeting's files are not final yet ("" = they are): a recording, or the saving
    after Stop (a `finish` job mixes the audio and puts the video in), would send a part only."""
    if session.id in ctx.active_recordings or session.status == SessionStatus.RECORDING:
        return "Stop the recording first"
    if session.status == SessionStatus.ENCODING:
        return "The recording is still being saved"
    return ""


def _session(ctx: AppContext, session_id: str):
    session = ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


@router.get("/api/sessions/{session_id}/gdrive", response_model=DrivePlan, dependencies=OWNER)
async def drive_plan(session_id: str, ctx: AppContext = Depends(get_ctx)):
    session = _session(ctx, session_id)
    files = gdrive.plan(ctx, session)
    reason = ""
    if session.shared_from:
        reason = "This meeting was shared with you"
    elif _busy(ctx, session):
        reason = _busy(ctx, session)
    elif not files:
        reason = "This meeting has no video, audio or transcript yet"
    elif not gdrive.status(ctx)["connected"]:
        reason = "Connect Google Drive in Settings → Notes first"
    return DrivePlan(
        client=gdrive.client_name(ctx, session),
        files=[DriveFile(**f) for f in files],
        viewers=gdrive.viewers(ctx),
        reason=reason,
        configured=gdrive.configured(ctx),
    )


@router.post("/api/sessions/{session_id}/gdrive", response_model=DriveJob, dependencies=OWNER)
async def drive_upload(session_id: str, body: DriveUpload, ctx: AppContext = Depends(get_ctx)):
    """Send the meeting's video, audio and transcript to `<root>/<client>/` (the `gdrive_upload`
    job; its result has the folder's link)."""
    session = _session(ctx, session_id)
    if session.shared_from:
        raise HTTPException(status_code=403, detail="This meeting was shared with you")
    require_local_audio(ctx, session)
    if not gdrive.status(ctx)["connected"]:
        raise HTTPException(
            status_code=409, detail="Connect Google Drive in Settings → Notes first"
        )
    if busy := _busy(ctx, session):
        raise HTTPException(status_code=409, detail=busy)
    if not gdrive.plan(ctx, session):
        raise HTTPException(status_code=400, detail="Nothing to send yet")
    job = ctx.jobs.submit(
        "gdrive_upload", gdrive.upload_runner(ctx, session_id, body.client.strip()), session_id
    )
    return DriveJob(job_id=job.id)
