"""Screen video: what this computer can record, remembered sources, playback
(docs/plans/2026-12-14-video-recording.md 8). Recording itself starts with the audio
(POST /api/audio/start `video`) and is switched or stopped under /api/audio/video/."""

import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from ... import procs
from ...audio import video as video_mod
from ...models.base import ApiModel
from ...models.session import VideoSegment
from ...services import history
from ...services.origin import is_foreign
from ...storage.crypto import is_encrypted
from ..auth import require_owner_channel
from ..context import AppContext, get_ctx

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/video", tags=["video"])


class VideoDoctor(ApiModel):
    """What this computer can record and play (the recorder's `doctor`)."""

    platform: str = ""
    kinds: list[str] = []  # window | monitor | all_monitors
    encoders: list[str] = []  # best first: nvenc | vaapi | videotoolbox | software
    portal: bool = False
    restore: bool = False  # the portal remembers a choice (ScreenCast v4+)
    playback_h264: bool = True  # the window can play the H.264 it records
    missing: list[str] = []  # packages to install, by name
    error: str = ""
    team_server: bool = False  # a dedicated team server records no video


class VideoDisplay(ApiModel):
    id: str
    name: str


class VideoSources(ApiModel):
    portal: bool  # Linux: the system's dialog chooses
    displays: list[VideoDisplay] = []  # a Mac, Windows: the screens to choose from
    windows: list[VideoDisplay] = []  # Windows: the open windows (id = HWND), topmost first


class RememberedSource(ApiModel):
    kind: str
    label: str = ""
    at: str = ""


@router.get("/doctor", response_model=VideoDoctor)
async def doctor(ctx: AppContext = Depends(get_ctx)):
    data = await asyncio.to_thread(video_mod.doctor)
    fields = set(VideoDoctor.model_fields)
    out = VideoDoctor(**{k: v for k, v in data.items() if k in fields})
    out.team_server = video_mod.team_refusal(ctx.settings)
    if out.team_server:
        out.kinds = []
    return out


@router.get("/sources", response_model=VideoSources)
async def sources(ctx: AppContext = Depends(get_ctx)):
    if sys.platform not in ("darwin", "win32"):
        return VideoSources(portal=True)

    def listed(kind: str) -> list[VideoDisplay]:
        out = subprocess.run(
            [*video_mod.recorder_base(), "pick", "--list", *(["--kind", kind] if kind else [])],
            capture_output=True,
            text=True,
            timeout=30,
            **procs.no_window_kwargs(),
        )
        data = json.loads(out.stdout.strip().splitlines()[-1])
        return [
            VideoDisplay(
                id=str(s.get("display_id")),
                name=s.get("name", "") + (f" ({s['exe']})" if kind and s.get("exe") else ""),
            )
            for s in data.get("streams", [])
        ]

    try:
        displays = await asyncio.to_thread(listed, "")
    except Exception:
        return VideoSources(portal=False)
    windows: list[VideoDisplay] = []
    if sys.platform == "win32":
        try:
            windows = await asyncio.to_thread(listed, "window")
        except Exception:
            pass
    return VideoSources(portal=False, displays=displays, windows=windows)


@router.get(
    "/remembered",
    response_model=list[RememberedSource],
    dependencies=[Depends(require_owner_channel)],
)
async def remembered(ctx: AppContext = Depends(get_ctx)):
    """The sources video is recorded from without asking (never the portal's token)."""
    return [
        RememberedSource(kind=kind, label=entry.get("label", ""), at=entry.get("at", ""))
        for kind, entry in ctx.video_sources.all().items()
        if video_mod.has_source(entry)
    ]


@router.delete("/remembered", dependencies=[Depends(require_owner_channel)])
async def forget(kind: str | None = None, ctx: AppContext = Depends(get_ctx)):
    ctx.video_sources.forget(kind)
    return {"forgotten": kind or "all"}


async def _proxy_video(ctx: AppContext, session, request: Request, segment: str):
    """A meeting recorded on another computer: its video streams from there, like its audio."""
    from .audio import _proxy_audio

    return await _proxy_audio(
        ctx,
        session,
        request,
        None,
        path=f"/api/video/file/{session.id}",
        params={"segment": segment},
    )


@router.get("/file/{session_id}")
async def get_video(
    session_id: str, request: Request, segment: str, ctx: AppContext = Depends(get_ctx)
):
    """Stream one video segment of a meeting (Range requests: the player seeks)."""
    from .audio import encrypted_response

    session = ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    seg = next((v for v in session.video_segments if v.id == segment), None)
    if seg is None:
        raise HTTPException(status_code=404, detail="Video segment not found")
    if is_foreign(session):
        return await _proxy_video(ctx, session, request, segment)
    path = seg.path
    if not path or not Path(path).is_file():
        raise HTTPException(status_code=404, detail="The video is not on this computer")
    history.log_access(ctx, session_id, "played")
    if is_encrypted(path):
        name = Path(path).name[: -len(".enc")]
        return await asyncio.to_thread(encrypted_response, request, Path(path), ctx.file_key, name)
    return FileResponse(path, media_type="video/mp4", filename=Path(path).name)


# ---- a video file put beside a meeting (services/video_attach.py) ---------------------------

session_router = APIRouter(prefix="/api/sessions/{session_id}/video", tags=["video"])

ATTACH_MAX = 20 * 1024**3  # bytes: a long call's recording, not a disk filler


class VideoAttachResult(ApiModel):
    job_id: str
    message: str


class VideoSegmentMove(ApiModel):
    offset: float  # seconds on the meeting's timeline where the video starts


def _attachable(ctx: AppContext, session_id: str):
    from ...services.origin import require_local_audio

    session = ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    ctx.repo._check_write(session_id)
    if session.shared_from:
        raise HTTPException(status_code=403, detail="This meeting was shared with you")
    require_local_audio(ctx, session)
    if session_id in ctx.busy_sessions():
        raise HTTPException(status_code=409, detail="The meeting is busy; try again soon")
    return session


@session_router.put("/attach", response_model=VideoAttachResult)
async def attach_video(
    session_id: str,
    request: Request,
    name: str = "video.mp4",
    offset: float | None = None,
    ctx: AppContext = Depends(get_ctx),
):
    """A video of this meeting (the call's own recording) as the request body, streamed to
    disk (never a multipart form: that spools to /tmp, RAM here). `offset`: where it starts on
    the meeting's timeline; left out, the `video_attach` job places it by its sound."""
    from ...services import video_attach

    _attachable(ctx, session_id)
    if video_attach.team_refusal(ctx.settings):
        raise HTTPException(status_code=403, detail="This server keeps no video")
    suffix = Path(name).suffix.lower()
    if suffix not in video_attach.EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported video type {suffix!r}")
    folder = ctx.settings.recordings_dir / session_id
    folder.mkdir(parents=True, exist_ok=True)
    length = int(request.headers.get("content-length") or 0)
    if length > ATTACH_MAX:
        raise HTTPException(status_code=413, detail="The video is larger than 20 GB")
    if not video_attach.disk_ok(folder, length):
        raise HTTPException(status_code=507, detail="Not enough free disk space for the video")
    src = folder / f".attach-{uuid4().hex[:8]}{suffix}"
    size = 0
    try:
        with src.open("wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > ATTACH_MAX:
                    raise HTTPException(status_code=413, detail="The video is larger than 20 GB")
                await asyncio.to_thread(f.write, chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="The file is empty")
        if not await asyncio.to_thread(video_attach.has_video, src):
            raise HTTPException(status_code=400, detail="This file has no video")
        _attachable(ctx, session_id)  # still free after the upload
    except BaseException:
        src.unlink(missing_ok=True)
        raise
    job_id = video_attach.submit(ctx, session_id, src, Path(name).name, offset)
    return VideoAttachResult(job_id=job_id, message=f"Attaching {Path(name).name}")


@session_router.patch("/{segment_id}", response_model=VideoSegment)
async def move_video(
    session_id: str, segment_id: str, request: VideoSegmentMove, ctx: AppContext = Depends(get_ctx)
):
    """Move a video on the meeting's timeline (an attached file placed a little off)."""
    from ...services.parts import offsets, part_of

    session = _attachable(ctx, session_id)
    seg = next((v for v in session.video_segments if v.id == segment_id), None)
    if seg is None:
        raise HTTPException(status_code=404, detail="Video segment not found")
    at = max(0.0, round(request.offset, 3))
    starts = offsets(session)
    part = part_of(at, starts)
    moved = seg.model_copy(
        update={"offset": at, "part": part, "start": round(at - starts.get(part, 0.0), 3)}
    )
    ctx.repo.add_video_segments(session_id, [moved])
    history.log(ctx, session_id, "video_moved", part, offset=at, previous=seg.offset)
    ctx.bus.publish({"type": "session", "session_id": session_id, "status": "video_attached"})
    return moved
