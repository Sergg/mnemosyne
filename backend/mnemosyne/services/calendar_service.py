"""Calendar awareness from an iCalendar (ICS) feed, the desktop's calendars or Google Calendar.

Works with any provider's private/secret ICS address (Google, Fastmail, Proton,
Outlook, Nextcloud), a local .ics file, or, for work calendars that cannot publish an ICS
address, the desktop's calendars (GNOME Online Accounts on Linux, desktop_calendar.py; classic
Outlook on Windows, outlook_calendar.py) or Google Calendar's API after a Google sign-in on every
OS (google_calendar.py). Recurring ICS events are expanded with recurring-ical-events.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
from pydantic import Field

from ..models.base import ApiModel

logger = logging.getLogger(__name__)

# Events longer than this are treated as blocks (OOO, "focus time"), not meetings.
MAX_MEETING = timedelta(hours=8)
DESKTOP = "desktop:"  # source prefix: the desktop's calendars (desktop_calendar.py)
GOOGLE = "google:"  # source prefix: Google Calendar's API (google_calendar.py)


def desktop_supported() -> bool:
    """The desktop's calendars: GNOME Online Accounts over D-Bus on Linux, classic Outlook over
    COM on Windows; none on the Mac."""
    return sys.platform != "darwin"


def calendar_source(settings) -> str:
    """The CalendarService source for these settings ("" = no calendar). A saved "desktop" is
    off on the Mac, not the ICS address: that one was left behind when they chose otherwise."""
    if settings.calendar_source == "desktop":
        if not desktop_supported():
            return ""
        return DESKTOP + settings.calendar_desktop_calendars.replace(" ", "")
    if settings.calendar_source == "google":
        return GOOGLE + settings.calendar_google_calendars.replace(" ", "")
    if settings.calendar_source == "ics":
        return settings.calendar_ics_url
    return ""


class CalendarEvent(ApiModel):
    uid: str
    title: str
    start: datetime
    end: datetime
    location: str = ""
    attendees: list[str] = Field(default_factory=list)
    # Attendee name -> email address, for those the calendar gave one (CRM matching).
    attendee_emails: dict[str, str] = Field(default_factory=dict)
    description: str = ""  # plain text (calendars often send HTML)


def plain_text(value: str) -> str:
    """An event description as plain text: HTML line breaks and list items become lines."""
    import html
    import re

    text = re.sub(r"(?i)<\s*(br|/p|/div|/li|/h\d)\s*/?>", "\n", value)
    text = re.sub(r"(?i)<\s*li[^>]*>", "\n- ", text)
    text = re.sub(r"<[^>]+>", "", text)
    return "\n".join(line.rstrip() for line in html.unescape(text).splitlines()).strip()


def agenda_from_description(description: str, limit: int = 12) -> list[str]:
    """Agenda points in an event description: the list under an "Agenda" heading, else every
    list item (- item, * item, • item, 1. item, 1) item)."""
    import re

    item = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.+?)\s*$")
    lines = description.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^\s*#*\s*agenda\b", line, re.IGNORECASE):
            lines = lines[i + 1 :]
            points = []
            for rest in lines:
                if m := item.match(rest):
                    points.append(m.group(1))
                elif points and rest.strip():
                    break  # the list ended
            return points[:limit]
    return [m.group(1) for line in lines if (m := item.match(line))][:limit]


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _aware(value) -> datetime | None:
    """ICS start/end to an aware datetime; all-day dates return None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=_local_tz())
    if isinstance(value, date):
        return None
    return None


def _person(addr) -> tuple[str | None, str | None]:
    """A display name and email address for an ATTENDEE/ORGANIZER, skipping rooms and
    resources."""
    params = getattr(addr, "params", {}) or {}
    if str(params.get("CUTYPE", "INDIVIDUAL")).upper() in ("ROOM", "RESOURCE"):
        return None, None
    name = str(params.get("CN", "")).strip().strip('"')
    email = str(addr).removeprefix("mailto:").removeprefix("MAILTO:").strip()
    return name_and_email(name, email)


def name_and_email(name: str, email: str) -> tuple[str | None, str | None]:
    """A display name and email address from what a calendar gave: a name from the address
    when there is no name (or the name is an address)."""
    name = name.strip()
    email = email.strip()
    email = email if "@" in email else None
    if name and "@" not in name:
        return name, email
    if email:
        local = email.split("@", 1)[0]
        name = " ".join(part.capitalize() for part in local.replace("_", ".").split(".") if part)
        return name, email
    return name or None, None


def parse_events(ics_text: str, start: datetime, end: datetime) -> list[CalendarEvent]:
    import icalendar
    import recurring_ical_events

    cal = icalendar.Calendar.from_ical(ics_text)
    events = []
    for comp in recurring_ical_events.of(cal).between(start, end):
        if str(comp.get("STATUS", "")).upper() == "CANCELLED":
            continue
        s = _aware(comp.decoded("DTSTART", None))
        if s is None:
            continue  # all-day
        e = _aware(comp.decoded("DTEND", None)) if comp.get("DTEND") else None
        if e is None:
            dur = comp.decoded("DURATION", None)
            e = s + (dur if isinstance(dur, timedelta) else timedelta(hours=1))
        if e - s > MAX_MEETING:
            continue
        people: list[str] = []
        emails: dict[str, str] = {}
        raw = comp.get("ATTENDEE") or []
        for addr in [comp.get("ORGANIZER"), *(raw if isinstance(raw, list) else [raw])]:
            if addr is None:
                continue
            name, email = _person(addr)
            if name and name not in people:
                people.append(name)
            if name and email:
                emails.setdefault(name, email)
        events.append(
            CalendarEvent(
                uid=f"{comp.get('UID', '')}@{s.isoformat()}",
                title=str(comp.get("SUMMARY", "")).strip() or "Untitled event",
                start=s,
                end=e,
                location=str(comp.get("LOCATION", "")).strip(),
                attendees=people,
                attendee_emails=emails,
                description=plain_text(str(comp.get("DESCRIPTION", ""))),
            )
        )
    events.sort(key=lambda ev: ev.start)
    return events


class CalendarService:
    def __init__(
        self,
        source: str,
        refresh_seconds: float = 600,
        transport: httpx.AsyncBaseTransport | None = None,
        google=None,
    ):
        self.source = source.strip()
        self.refresh_seconds = refresh_seconds
        self._transport = transport
        # The feed's text, or (Outlook on Windows) the events themselves.
        self._text: str | list[CalendarEvent] | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()
        self._refresh: asyncio.Task | None = None  # background refresh behind a stale read
        self.last_error: str | None = None
        # Google Calendar's reader, (ids, start, end) -> events, blocking; set by AppContext,
        # which knows the sign-in (google_calendar.read_events with its settings).
        self.google = google

    def invalidate(self) -> None:
        """Forget what was read (the sign-in changed): the next read fetches again."""
        self._text, self._fetched_at, self.last_error = None, 0.0, None

    @property
    def configured(self) -> bool:
        return bool(self.source)

    async def _load(
        self, force: bool = False, stale_ok: bool = False
    ) -> str | list[CalendarEvent] | None:
        if not self.configured:
            return None
        if stale_ok and not force and self._text is not None:
            stale = time.monotonic() - self._fetched_at >= self.refresh_seconds
            if stale and (self._refresh is None or self._refresh.done()):
                self._refresh = asyncio.create_task(self._load())  # fresh for next time
            return self._text
        async with self._lock:
            fresh = time.monotonic() - self._fetched_at < self.refresh_seconds
            if self._text is not None and fresh and not force:
                return self._text
            try:
                src = self.source
                if src.startswith(DESKTOP):
                    from .desktop_calendar import read_events, window

                    if sys.platform == "win32":
                        from .outlook_calendar import read_events
                    uids = [u for u in src[len(DESKTOP) :].split(",") if u]
                    text = await asyncio.to_thread(read_events, uids, *window())
                    self._text, self._fetched_at, self.last_error = text, time.monotonic(), None
                    return self._text
                if src.startswith(GOOGLE):
                    from .desktop_calendar import window

                    if self.google is None:
                        raise RuntimeError("Google Calendar is not available here")
                    ids = [i for i in src[len(GOOGLE) :].split(",") if i]
                    text = await asyncio.to_thread(self.google, ids, *window())
                    self._text, self._fetched_at, self.last_error = text, time.monotonic(), None
                    return self._text
                if src.startswith("webcal://"):
                    src = "https://" + src[len("webcal://") :]
                if src.startswith(("http://", "https://")):
                    async with httpx.AsyncClient(
                        timeout=15, follow_redirects=True, transport=self._transport
                    ) as client:
                        resp = await client.get(src)
                        resp.raise_for_status()
                        text = resp.text
                else:
                    text = Path(src).expanduser().read_text(encoding="utf-8")
                if "BEGIN:VCALENDAR" not in text:
                    raise ValueError("Not an iCalendar feed (no BEGIN:VCALENDAR)")
                self._text, self._fetched_at, self.last_error = text, time.monotonic(), None
            except Exception as e:
                # Keep serving the last good copy if there is one.
                plain = getattr(e, "plain", False)  # already says what to do
                self.last_error = str(e) if plain else f"{type(e).__name__}: {e}"
                logger.warning("Calendar fetch failed: %s", self.last_error)
                if self._text is None:
                    return None
            return self._text

    async def events(
        self, start: datetime, end: datetime, force: bool = False, stale_ok: bool = False
    ):
        text = await self._load(force, stale_ok)
        if text is None:
            return []
        if isinstance(text, list):  # Outlook, Google: already events, for the whole window
            return [e for e in text if e.end > start and e.start < end]
        try:
            return parse_events(text, start, end)
        except Exception as e:
            self.last_error = f"Could not parse calendar: {e}"
            logger.warning(self.last_error)
            return []

    async def current(
        self, at: datetime | None = None, lookahead_minutes: int = 10, stale_ok: bool = False
    ):
        """The meeting in progress (latest-started wins), else the next one starting
        within `lookahead_minutes`. `stale_ok`: use the cached feed however old (refreshing it
        in the background) rather than wait for a download."""
        at = (at or datetime.now()).astimezone()
        evs = await self.events(
            at - MAX_MEETING, at + timedelta(minutes=lookahead_minutes), stale_ok=stale_ok
        )
        running = [e for e in evs if e.start <= at < e.end]
        if running:
            return max(running, key=lambda e: e.start)
        soon = [e for e in evs if at < e.start <= at + timedelta(minutes=lookahead_minutes)]
        return min(soon, key=lambda e: e.start) if soon else None

    async def upcoming(self, hours: float = 12, at: datetime | None = None):
        at = (at or datetime.now()).astimezone()
        evs = await self.events(at - MAX_MEETING, at + timedelta(hours=hours))
        return [e for e in evs if e.end > at]
