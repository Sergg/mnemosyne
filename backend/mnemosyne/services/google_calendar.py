"""Google Calendar through its API, after a Google sign-in: for Google Workspace accounts whose
admin turned off the "secret address in iCal format", so the ICS source cannot be used.

Sign-in is services/google_oauth.py with the app's one Google client (the Drive settings'
client ID and secret; the Google Calendar API must be turned on in that Cloud project), scope
`calendar.readonly` only, its own refresh token in `<data_dir>/google_calendar.json`. The
calendars read are `calendar_google_calendars` (comma-separated ids, blank = the primary one).

Events are mapped the way calendar_service.parse_events maps an ICS feed: cancelled, all-day
and longer-than-8-hour events are skipped (and Google's non-meeting kinds: out of office, focus
time, working location, birthdays), rooms and resources are not attendees, the description is
plain text, and the uid is `<iCalUID>@<start>` so `series_of()` gives the same series an ICS feed
of that calendar gave. Every call blocks (httpx): calendar_service runs it in a thread.
"""

from __future__ import annotations

import logging
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..models.base import ApiModel
from . import google_oauth
from .calendar_service import MAX_MEETING, CalendarEvent, name_and_email, plain_text

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
API = "https://www.googleapis.com/calendar/v3"
PAGE = 250  # events per page (Google's default; at most 2500)
MAX_PAGES = 8  # per calendar and read: 2000 events in the window is already a runaway
WHERE = "Settings → Recording"
NOT_MEETINGS = {"outOfOffice", "focusTime", "workingLocation", "birthday"}
CALENDAR_HOSTS = ("calendar.google.com",)  # group and resource calendars, not people


class CalendarError(google_oauth.GoogleError):
    pass


ACCOUNT = google_oauth.Account(
    name="Google Calendar",
    scope=SCOPE,
    file="google_calendar.json",
    not_connected=f"Sign in to Google Calendar in {WHERE}",
    expired=f"Google Calendar sign-in expired: sign in again in {WHERE}",
    error=CalendarError,
)
API_OFF = "Turn on the Google Calendar API in your Google Cloud project (APIs & Services → Library)"


class GoogleCalendar(ApiModel):
    id: str
    name: str
    primary: bool
    access_role: str  # owner | writer | reader | freeBusyReader


def http() -> httpx.Client:
    """The HTTP client for Google (tests replace it with a mock transport)."""
    return httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))


# ---- sign-in -----------------------------------------------------------------------------------


def status(settings) -> dict:
    return google_oauth.status(ACCOUNT, settings)


def start(settings, redirect_uri: str) -> str:
    return google_oauth.start(ACCOUNT, settings, redirect_uri)


def finish(settings, code: str, state: str) -> str:
    return google_oauth.finish(ACCOUNT, settings, code, state, http)


def disconnect(settings) -> None:
    google_oauth.disconnect(ACCOUNT, settings, http)


# ---- the API -----------------------------------------------------------------------------------


class _Api:
    """GET calls with one access token (refreshed once when Google answers 401)."""

    def __init__(self, settings, client: httpx.Client):
        self.settings = settings
        self.c = client
        self.token = google_oauth.access_token(ACCOUNT, settings, http)

    def get(self, path: str, params: dict | None = None, what: str = "") -> dict:
        for attempt in (1, 2):
            try:
                r = self.c.get(
                    f"{API}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            except httpx.HTTPError as e:
                raise CalendarError(f"Google Calendar could not be reached ({e})", 502) from e
            if r.status_code == 401 and attempt == 1:
                google_oauth.forget_token(ACCOUNT, self.settings)
                self.token = google_oauth.access_token(ACCOUNT, self.settings, http)
                continue
            break
        if r.status_code >= 300:
            raise _error(r, what)
        try:
            return r.json()
        except ValueError as e:
            raise CalendarError("Google Calendar gave an unreadable answer", 502) from e


def _error(r: httpx.Response, what: str) -> CalendarError:
    """A plain message for a failed call."""
    try:
        err = r.json().get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    err = err if isinstance(err, dict) else {}
    reasons = {str(e.get("reason", "")) for e in err.get("errors") or [] if isinstance(e, dict)}
    reasons |= {str(d.get("reason", "")) for d in err.get("details") or [] if isinstance(d, dict)}
    message = str(err.get("message") or "")
    if (
        reasons & {"accessNotConfigured", "SERVICE_DISABLED"}
        or "has not been used in project" in message
        or "it is disabled" in message
    ):
        return CalendarError(API_OFF, 409)
    if r.status_code == 401:
        return CalendarError(ACCOUNT.expired, 409)
    scope_short = {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}
    if r.status_code == 403 and reasons & scope_short:
        return CalendarError(
            f"The Google sign-in did not allow reading calendars: sign in again in {WHERE}", 409
        )
    if r.status_code == 404 and what:
        return CalendarError(f"Google calendar {what} was not found: choose again in {WHERE}", 404)
    return CalendarError(f"Google Calendar did not answer: {google_oauth.why(r)}", 502)


def list_calendars(settings) -> list[GoogleCalendar]:
    """The calendars in the signed-in account's list, the primary one first."""
    out: list[GoogleCalendar] = []
    with http() as c:
        api = _Api(settings, c)
        token = None
        for _ in range(MAX_PAGES):
            params = {"maxResults": "250", "minAccessRole": "freeBusyReader"}
            if token:
                params["pageToken"] = token
            body = api.get("/users/me/calendarList", params)
            for item in body.get("items") or []:
                if not isinstance(item, dict) or not item.get("id") or item.get("deleted"):
                    continue
                out.append(
                    GoogleCalendar(
                        id=str(item["id"]),
                        name=str(item.get("summaryOverride") or item.get("summary") or item["id"]),
                        primary=bool(item.get("primary")),
                        access_role=str(item.get("accessRole") or ""),
                    )
                )
            token = body.get("nextPageToken")
            if not token:
                break
    return sorted(out, key=lambda c: (not c.primary, c.name.casefold()))


def calendar_ids(text: str) -> list[str]:
    """The chosen calendars from the setting ("" = the primary one)."""
    return [i.strip() for i in text.split(",") if i.strip()] or ["primary"]


def read_events(settings, ids: list[str], start: datetime, end: datetime) -> list[CalendarEvent]:
    """The meetings in these calendars (the primary one when `ids` is empty) between start and
    end, recurrences expanded by Google, mapped like an ICS feed."""
    events: dict[str, CalendarEvent] = {}
    with http() as c:
        api = _Api(settings, c)
        for cal in ids or ["primary"]:
            for raw, zone in _items(api, cal, start, end):
                try:
                    ev = event(raw, zone)
                except (KeyError, TypeError, ValueError) as e:
                    logger.debug("Skipping a Google Calendar event: %s", e)
                    continue
                if ev is not None:
                    events.setdefault(ev.uid, ev)  # the same meeting in two chosen calendars
    return sorted(events.values(), key=lambda ev: ev.start)


def _items(api: _Api, cal: str, start: datetime, end: datetime):
    token = None
    for _ in range(MAX_PAGES):
        params = {
            "singleEvents": "true",
            "orderBy": "startTime",
            "timeMin": start.astimezone().isoformat(),
            "timeMax": end.astimezone().isoformat(),
            "maxResults": str(PAGE),
            "showDeleted": "false",
        }
        if token:
            params["pageToken"] = token
        body = api.get(f"/calendars/{quote(cal, safe='@')}/events", params, what=cal)
        zone = str(body.get("timeZone") or "")
        for item in body.get("items") or []:
            if isinstance(item, dict):
                yield item, zone
        token = body.get("nextPageToken")
        if not token:
            return
    logger.warning("Google calendar %s: more than %d events in the window", cal, PAGE * MAX_PAGES)


def event(raw: dict, calendar_zone: str = "") -> CalendarEvent | None:
    """One events.list item as a CalendarEvent, or None when it is not a meeting."""
    if raw.get("status") == "cancelled" or raw.get("eventType") in NOT_MEETINGS:
        return None
    s_raw, e_raw = raw.get("start") or {}, raw.get("end") or {}
    if "dateTime" not in s_raw:
        return None  # all-day (`date`)
    s = _time(s_raw, calendar_zone)
    e = _time(e_raw, calendar_zone) if "dateTime" in e_raw else None
    if e is None or e <= s or e - s > MAX_MEETING:
        return None
    people: list[str] = []
    emails: dict[str, str] = {}
    attendees = raw.get("attendees") or []
    for person in [raw.get("organizer") or {}, *attendees]:
        if not isinstance(person, dict) or person.get("resource"):
            continue  # a room or equipment
        email = str(person.get("email") or "")
        if email.lower().endswith(CALENDAR_HOSTS):
            continue  # a group calendar as organizer, not a person
        name, email = name_and_email(str(person.get("displayName") or ""), email)
        if name and name not in people:
            people.append(name)
        if name and email:
            emails.setdefault(name, email)
    series = str(raw.get("iCalUID") or raw.get("recurringEventId") or raw["id"])
    return CalendarEvent(
        uid=f"{series}@{s.isoformat()}",  # series_of() gives the series back, as for ICS
        title=str(raw.get("summary") or "").strip() or "Untitled event",
        start=s,
        end=e,
        location=str(raw.get("location") or "").strip(),
        attendees=people,
        attendee_emails=emails,
        description=plain_text(str(raw.get("description") or "")),
    )


def _time(value: dict, calendar_zone: str) -> datetime:
    """An event time: RFC 3339 with an offset (Google always sends one); without one, in the
    event's or the calendar's time zone, else this computer's."""
    t = datetime.fromisoformat(str(value["dateTime"]))
    if t.tzinfo:
        return t
    for name in (value.get("timeZone"), calendar_zone):
        if name:
            try:
                return t.replace(tzinfo=ZoneInfo(str(name)))
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return t.astimezone()
