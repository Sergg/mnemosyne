"""Calendar status, upcoming meetings, and the meeting happening now; the desktop's calendars
and Google Calendar's sign-in and calendars (services/google_calendar.py, the owner's own)."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from ... import access
from ...models.base import ApiModel
from ...models.session import Session
from ...services import google_calendar
from ...services.calendar_service import GOOGLE, CalendarEvent, desktop_supported
from ...services.desktop_calendar import DesktopCalendar, list_calendars
from ...services.google_calendar import GoogleCalendar
from ..auth import require_owner_channel
from ..context import AppContext, get_ctx
from .gdrive import callback_url, page

router = APIRouter(prefix="/api", tags=["calendar"])


class CalendarResponse(ApiModel):
    configured: bool
    error: str | None
    current: CalendarEvent | None
    upcoming: list[CalendarEvent]


@router.get("/calendar", response_model=CalendarResponse)
async def calendar(hours: float = 12, refresh: bool = False, ctx: AppContext = Depends(get_ctx)):
    cal = ctx.calendar_for(access.user_id())  # yours on a team server
    if not cal.configured:
        return CalendarResponse(configured=False, error=None, current=None, upcoming=[])
    upcoming = await cal.upcoming(hours=hours) if not refresh else []
    if refresh:
        from datetime import datetime, timedelta

        now = datetime.now().astimezone()
        await cal.events(now, now + timedelta(minutes=1), force=True)
        upcoming = await cal.upcoming(hours=hours)
    return CalendarResponse(
        configured=True,
        error=cal.last_error,
        current=await cal.current(),
        upcoming=upcoming,
    )


@router.get("/calendar/desktop", response_model=list[DesktopCalendar])
async def desktop_calendars():
    """The calendars GNOME Online Accounts and evolution-data-server know about (empty when
    the desktop has none)."""
    if not desktop_supported():
        return []
    try:
        return await asyncio.to_thread(list_calendars)
    except Exception:
        return []


class GoogleCalendarStatus(ApiModel):
    configured: bool  # the app's Google OAuth client (the Drive settings' ID and secret) is set
    connected: bool
    email: str


class GoogleCalendarConnect(ApiModel):
    url: str  # open it in a browser on this computer


OWNER = [Depends(require_owner_channel)]


def _google_changed(ctx: AppContext) -> None:
    """The sign-in changed: the calendar reads again (and says so) instead of a cached error."""
    if ctx.calendar.source.startswith(GOOGLE):
        ctx.calendar.invalidate()


@router.get("/gcal/status", response_model=GoogleCalendarStatus, dependencies=OWNER)
async def google_status(ctx: AppContext = Depends(get_ctx)):
    return google_calendar.status(ctx.settings)


@router.post("/gcal/connect", response_model=GoogleCalendarConnect, dependencies=OWNER)
async def google_connect(request: Request, ctx: AppContext = Depends(get_ctx)):
    """Start the Google sign-in (calendar.readonly); Google sends the browser back to
    /api/gcal/callback here."""
    try:
        url = google_calendar.start(ctx.settings, callback_url(request, "/api/gcal/callback"))
    except google_calendar.CalendarError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return GoogleCalendarConnect(url=url)


@router.get("/gcal/callback", response_class=HTMLResponse, include_in_schema=False)
async def google_callback(
    code: str = "", state: str = "", error: str = "", ctx: AppContext = Depends(get_ctx)
):
    """Where Google's sign-in lands (this computer only: auth.py LOCAL_PATHS)."""
    title = "Google Calendar was not connected"
    if error or not code:
        return page(title, error or "No answer from Google", ok=False)
    try:
        email = await asyncio.to_thread(google_calendar.finish, ctx.settings, code, state)
    except google_calendar.CalendarError as e:
        return page(title, str(e), ok=False)
    _google_changed(ctx)
    return page("Google Calendar connected", f"Signed in as {email}. You can close this tab.")


@router.delete("/gcal", response_model=GoogleCalendarStatus, dependencies=OWNER)
async def google_disconnect(ctx: AppContext = Depends(get_ctx)):
    await asyncio.to_thread(google_calendar.disconnect, ctx.settings)
    _google_changed(ctx)
    return google_calendar.status(ctx.settings)


@router.get("/calendar/google", response_model=list[GoogleCalendar], dependencies=OWNER)
async def google_calendars(ctx: AppContext = Depends(get_ctx)):
    """The signed-in Google account's calendars (409 with what to do when it cannot be read)."""
    try:
        return await asyncio.to_thread(google_calendar.list_calendars, ctx.settings)
    except google_calendar.CalendarError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


class AttendeesRequest(ApiModel):
    attendees: list[str]


@router.put("/sessions/{session_id}/attendees", response_model=Session)
async def set_attendees(
    session_id: str, request: AttendeesRequest, ctx: AppContext = Depends(get_ctx)
):
    names = list(dict.fromkeys(a.strip() for a in request.attendees if a.strip()))
    session = ctx.repo.update_fields(session_id, attendees=names)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session
