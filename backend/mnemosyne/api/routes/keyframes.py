"""Key frames of a meeting's screen video (services/keyframes.py): taken while recording or
from the saved video, read and described for the summary (services/keyframe_recognition.py)."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from ... import access
from ...models.base import ApiModel
from ...models.session import Keyframe, keyframe_sha
from ...services import keyframes as kf_service
from ..context import AppContext, get_ctx

router = APIRouter(prefix="/api/sessions/{session_id}/keyframes", tags=["keyframes"])


class KeyframeCreate(ApiModel):
    # Seconds on the meeting's timeline; leave it out while recording to take the frame now
    # (`mnemosyne --keyframe`, the tray, the Frame button).
    at: float | None = None
    note: str = ""


class KeyframeUpdate(ApiModel):
    note: str | None = None
    at: float | None = None  # moved: the picture is taken again at the new time
    accept: bool | None = None  # a suggested frame accepted (into the summary)


def _session(ctx: AppContext, session_id: str):
    session = ctx.sessions.get_session(session_id)  # the read rule: 404 when not visible
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _writable(ctx: AppContext, session_id: str):
    session = _session(ctx, session_id)
    ctx.repo._check_write(session_id)
    if session.shared_from:
        raise HTTPException(status_code=403, detail="This meeting was shared with you")
    return session


def _recognize_later(ctx: AppContext, session_id: str, ids: list[str] | None = None) -> None:
    """Read the new or changed frames now, unless the meeting is recording (the copilot asks
    for those itself) and its recognition is off."""
    from ...services.keyframe_recognition import submit

    submit(ctx, session_id, ids)


@router.get("", response_model=list[Keyframe])
async def list_keyframes(session_id: str, ctx: AppContext = Depends(get_ctx)):
    return _session(ctx, session_id).keyframes


@router.post("", response_model=Keyframe)
async def create(session_id: str, request: KeyframeCreate, ctx: AppContext = Depends(get_ctx)):
    _writable(ctx, session_id)
    who = access.principal()
    try:
        kf = await kf_service.create(
            ctx, session_id, request.at, request.note, by=who.name if who else ""
        )
    except kf_service.KeyframeError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail="Session not found") from e
    _recognize_later(ctx, session_id, [kf.id])
    return kf


@router.patch("/{keyframe_id}", response_model=Keyframe)
async def update(
    session_id: str,
    keyframe_id: str,
    request: KeyframeUpdate,
    ctx: AppContext = Depends(get_ctx),
):
    session = _writable(ctx, session_id)
    found = next((k for k in session.keyframes if k.id == keyframe_id), None)
    if found is None:
        raise HTTPException(status_code=404, detail="Key frame not found")
    fields: dict = {}
    if request.note is not None:
        fields["note"] = request.note.strip()[:500]
    reread = False
    if request.accept and found.origin == "suggested":
        fields["origin"] = "accepted"
        reread = not found.recognized_with  # suggestions are never read until accepted
    if request.at is not None and abs(request.at - found.at) > 0.01:
        seg = kf_service.segment_at(session, request.at)
        if seg is None:
            raise HTTPException(status_code=409, detail="There is no video at this moment")
        try:
            data = await asyncio.to_thread(
                kf_service.extract_frame, ctx, seg, request.at - seg.offset
            )
            image = await asyncio.to_thread(kf_service.store_image, ctx, session_id, data)
        except kf_service.KeyframeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        fields.update(
            at=round(request.at, 2),
            segment_id=seg.id,
            image=image,
            ocr_text=None,
            description=None,
            recognized_with=None,
        )
        reread = True
    changed = ctx.repo.update_keyframe(session_id, keyframe_id, **fields) if fields else found
    if changed is None:
        raise HTTPException(status_code=404, detail="Key frame not found")
    if reread:
        if changed.image != found.image:
            kf_service.remove_image_if_unused(ctx, session_id, keyframe_sha(found))
        _recognize_later(ctx, session_id, [keyframe_id])
    kf_service.publish(ctx, session_id)
    return changed


@router.delete("/{keyframe_id}")
async def delete(session_id: str, keyframe_id: str, ctx: AppContext = Depends(get_ctx)):
    session = _writable(ctx, session_id)
    found = next((k for k in session.keyframes if k.id == keyframe_id), None)
    if found is None or not ctx.repo.delete_keyframe(session_id, keyframe_id):
        raise HTTPException(status_code=404, detail="Key frame not found")
    kf_service.remove_image_if_unused(ctx, session_id, keyframe_sha(found))
    kf_service.publish(ctx, session_id)
    return {"deleted": True}


@router.get("/{keyframe_id}/image")
async def image(session_id: str, keyframe_id: str, ctx: AppContext = Depends(get_ctx)):
    session = _session(ctx, session_id)
    found = next((k for k in session.keyframes if k.id == keyframe_id), None)
    if found is None:
        raise HTTPException(status_code=404, detail="Key frame not found")
    try:
        data, kind = await asyncio.to_thread(
            kf_service.read_image, ctx, session_id, keyframe_sha(found)
        )
    except PermissionError as e:
        raise HTTPException(status_code=423, detail="Meetings are encrypted and locked") from e
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(status_code=404, detail="The picture is not on this computer") from e
    return Response(
        data,
        media_type=f"image/{kind}",
        headers={"cache-control": "private, max-age=86400"},
    )


class RecognizeResponse(ApiModel):
    job_id: str | None


@router.post("/recognize", response_model=RecognizeResponse)
async def recognize(session_id: str, ctx: AppContext = Depends(get_ctx)):
    """Read and describe the meeting's key frames again (all of them)."""
    from ...services.keyframe_recognition import submit

    session = _writable(ctx, session_id)
    if not session.keyframes:
        raise HTTPException(status_code=404, detail="This meeting has no key frames")
    job_id = submit(ctx, session_id, None, force=True)
    return RecognizeResponse(job_id=job_id)
