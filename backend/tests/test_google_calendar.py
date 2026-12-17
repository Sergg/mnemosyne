"""Google Calendar (services/google_calendar.py, its routes in api/routes/calendar.py) against a
fake Google: a sign-in of its own (calendar.readonly, not Drive's token), refresh, the calendar
list, events mapped like an ICS feed, paging, errors as plain messages in the source's
last_error. Never the network."""

import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mnemosyne.services import gdrive, google_calendar, google_oauth
from mnemosyne.services.calendar_service import CalendarService, calendar_source
from mnemosyne.services.meeting_types import series_of

T0 = datetime(2026, 12, 17, 10, 0, tzinfo=timezone(timedelta(hours=1)))


def ev(id, start, end, **over):
    """An events.list item with dateTime times (start/end: hours after T0)."""
    item = {
        "id": id,
        "iCalUID": f"{id}@google.com",
        "status": "confirmed",
        "summary": f"Meeting {id}",
        "start": {"dateTime": (T0 + timedelta(hours=start)).isoformat()},
        "end": {"dateTime": (T0 + timedelta(hours=end)).isoformat()},
    }
    item.update(over)
    return item


class FakeGoogle:
    def __init__(self):
        self.calendars = [
            {"id": "team@group.calendar.google.com", "summary": "Team", "accessRole": "reader"},
            {"id": "me@vrp.test", "summary": "Me", "primary": True, "accessRole": "owner"},
        ]
        self.events: dict[str, list[dict]] = {"primary": []}
        self.page = 2  # events per page, so paging is exercised
        self.token_calls: list[dict] = []
        self.event_calls: list[dict] = []
        self.access = "AT1"
        self.expire_next = False  # the next API call answers 401 (token expired)
        self.refresh_ok = True
        self.api_off = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = req.url
        if url.host == "oauth2.googleapis.com" and url.path == "/token":
            form = parse_qs(req.content.decode())
            self.token_calls.append(form)
            if form["grant_type"] == ["refresh_token"] and not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            claims = base64.urlsafe_b64encode(
                json.dumps({"email": "me@vrp.test"}).encode()
            ).decode()
            return httpx.Response(
                200,
                json={
                    "access_token": self.access,
                    "expires_in": 3600,
                    "refresh_token": "RT-cal",
                    "scope": f"openid {google_calendar.SCOPE} email",
                    "id_token": f"h.{claims}.s",
                },
            )
        if url.host == "oauth2.googleapis.com":
            return httpx.Response(200)  # revoke
        assert url.host == "www.googleapis.com", url
        if self.api_off:
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "message": "Google Calendar API has not been used in project 1 before "
                        "or it is disabled.",
                        "errors": [{"reason": "accessNotConfigured"}],
                    }
                },
            )
        if self.expire_next or req.headers["authorization"] != f"Bearer {self.access}":
            self.expire_next = False
            return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
        p = url.path
        if p == "/calendar/v3/users/me/calendarList":
            return httpx.Response(200, json={"items": self.calendars})
        if p.startswith("/calendar/v3/calendars/") and p.endswith("/events"):
            cal = p.split("/")[4]
            params = dict(url.params)
            self.event_calls.append({"cal": cal, **params})
            assert params["singleEvents"] == "true" and params["orderBy"] == "startTime"
            assert params["timeMin"] and params["timeMax"]
            if cal not in self.events:
                return httpx.Response(404, json={"error": {"message": "Not Found"}})
            items = self.events[cal]
            at = int(params.get("pageToken") or 0)
            body = {"items": items[at : at + self.page], "timeZone": "Europe/Berlin"}
            if at + self.page < len(items):
                body["nextPageToken"] = str(at + self.page)
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected {req.method} {url}")


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()

    def client():
        return httpx.Client(transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(google_calendar, "http", client)
    monkeypatch.setattr(gdrive, "http", client)
    monkeypatch.setattr(google_oauth, "http", client)
    google_oauth._token.clear()
    google_oauth._pending.clear()
    return fake


def _sign_in(client, ctx):
    ctx.settings.gdrive_client_id = "cid.apps.googleusercontent.com"
    ctx.settings.gdrive_client_secret = "secret"
    url = client.post("/api/gcal/connect").json()["url"]
    q = parse_qs(urlparse(url).query)
    assert q["scope"] == [f"{google_calendar.SCOPE} openid email"]  # not Drive
    assert q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"][0].endswith("/api/gcal/callback")
    r = client.get("/api/gcal/callback", params={"code": "C", "state": q["state"][0]})
    assert r.status_code == 200 and "me@vrp.test" in r.text
    return q


def test_sign_in_is_its_own_not_drives(client, ctx, google):
    assert client.get("/api/gcal/status").json() == {
        "configured": False,
        "connected": False,
        "email": "",
    }
    assert client.post("/api/gcal/connect").status_code == 409  # no OAuth client yet
    q = _sign_in(client, ctx)
    assert google.token_calls[0]["code_verifier"][0]  # PKCE
    assert client.get("/api/gcal/status").json()["connected"] is True
    assert client.get("/api/gdrive/status").json()["connected"] is False  # Drive untouched
    assert (ctx.settings.data_dir / "google_calendar.json").is_file()
    assert not (ctx.settings.data_dir / "gdrive.json").exists()
    # A replayed state is refused; Drive's callback does not take a calendar sign-in.
    assert (
        client.get("/api/gcal/callback", params={"code": "C", "state": q["state"][0]}).status_code
        == 400
    )
    url = client.post("/api/gcal/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    assert (
        client.get("/api/gdrive/callback", params={"code": "C", "state": state}).status_code == 400
    )
    assert client.get("/api/gcal/callback", params={"code": "C", "state": state}).status_code == 200

    assert client.delete("/api/gcal").json()["connected"] is False
    assert not (ctx.settings.data_dir / "google_calendar.json").exists()


def test_a_sign_in_without_the_calendar_box_ticked_is_refused(client, ctx, google, monkeypatch):
    real = google.handler

    def no_scope(req):
        r = real(req)
        if req.url.path == "/token":
            body = r.json() | {"scope": "openid email"}
            return httpx.Response(200, json=body)
        return r

    google.handler = no_scope
    ctx.settings.gdrive_client_id = "cid"
    ctx.settings.gdrive_client_secret = "secret"
    url = client.post("/api/gcal/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = client.get("/api/gcal/callback", params={"code": "C", "state": state})
    assert r.status_code == 400 and "did not allow Google Calendar" in r.text
    assert client.get("/api/gcal/status").json()["connected"] is False


def test_lists_calendars_primary_first(client, ctx, google):
    assert client.get("/api/calendar/google").status_code == 409  # not signed in
    _sign_in(client, ctx)
    cals = client.get("/api/calendar/google").json()
    assert [c["name"] for c in cals] == ["Me", "Team"]
    assert cals[0] == {"id": "me@vrp.test", "name": "Me", "primary": True, "access_role": "owner"}


def test_events_map_like_an_ics_feed(google, settings):
    settings.gdrive_client_id, settings.gdrive_client_secret = "cid", "secret"
    google_oauth._save(google_calendar.ACCOUNT, settings, {"refresh_token": "RT", "email": "e"})
    google.events["primary"] = [
        ev(
            "weekly_20261217T090000Z",
            0,
            1,
            iCalUID="weekly@google.com",
            recurringEventId="weekly",
            description="<p>Agenda</p><ul><li>Budget</li></ul>",
            location="Room 1",
            organizer={"email": "boss@vrp.test", "displayName": "Big Boss"},
            attendees=[
                {"email": "ann.lee@vrp.test", "responseStatus": "accepted"},
                {"email": "room1@resource.calendar.google.com", "resource": True},
                {"email": "bob@vrp.test", "displayName": "Bob", "self": True},
            ],
        ),
        ev("cancel", 1, 2, status="cancelled"),
        {**ev("allday", 0, 1), "start": {"date": "2026-12-17"}, "end": {"date": "2026-12-18"}},
        ev("long", 0, 9),
        ev("focus", 2, 3, eventType="focusTime"),
        ev("weekly_20261224T090000Z", 168, 169, iCalUID="weekly@google.com"),
        {  # no offset: the event's time zone
            **ev("naive", 3, 4),
            "start": {"dateTime": "2026-12-17T15:00:00", "timeZone": "America/New_York"},
            "end": {"dateTime": "2026-12-17T16:00:00", "timeZone": "America/New_York"},
        },
        {  # UTC with a "Z"
            **ev("z", 4, 5),
            "start": {"dateTime": "2026-12-17T13:00:00Z"},
            "end": {"dateTime": "2026-12-17T13:30:00Z"},
        },
    ]
    evs = google_calendar.read_events(settings, [], T0 - timedelta(days=1), T0 + timedelta(days=14))
    assert [e.title for e in evs] == [
        "Meeting weekly_20261217T090000Z",
        "Meeting z",
        "Meeting naive",
        "Meeting weekly_20261224T090000Z",
    ]
    first = evs[0]
    assert first.attendees == ["Big Boss", "Ann Lee", "Bob"]
    assert first.attendee_emails == {
        "Big Boss": "boss@vrp.test",
        "Ann Lee": "ann.lee@vrp.test",
        "Bob": "bob@vrp.test",
    }
    assert first.description == "Agenda\n\n- Budget"
    assert first.location == "Room 1"
    assert first.start == T0 and first.start.utcoffset() == timedelta(hours=1)
    assert series_of(first.uid) == series_of(evs[-1].uid) == "weekly@google.com"
    assert evs[2].start.utcoffset() == timedelta(hours=-5)  # New York in December
    assert evs[1].start == datetime(2026, 12, 17, 13, 0, tzinfo=UTC)
    # Paged (2 per page), every page asked for with the window.
    assert len(google.event_calls) == 4 and google.event_calls[-1]["pageToken"] == "6"


def test_chosen_calendars_and_the_same_meeting_once(google, settings):
    settings.gdrive_client_id, settings.gdrive_client_secret = "cid", "secret"
    google_oauth._save(google_calendar.ACCOUNT, settings, {"refresh_token": "RT", "email": "e"})
    google.events["a@vrp.test"] = [ev("x", 0, 1), ev("y", 1, 2)]
    google.events["team@group.calendar.google.com"] = [ev("x", 0, 1)]
    ids = google_calendar.calendar_ids(" a@vrp.test, team@group.calendar.google.com ")
    evs = google_calendar.read_events(settings, ids, T0 - timedelta(days=1), T0 + timedelta(days=1))
    assert [e.title for e in evs] == ["Meeting x", "Meeting y"]
    assert {c["cal"] for c in google.event_calls} == {
        "a@vrp.test",
        "team@group.calendar.google.com",
    }
    assert google_calendar.calendar_ids("") == ["primary"]


def test_an_expired_access_token_is_refreshed_once(google, settings):
    settings.gdrive_client_id, settings.gdrive_client_secret = "cid", "secret"
    google_oauth._save(google_calendar.ACCOUNT, settings, {"refresh_token": "RT", "email": "e"})
    google_calendar.list_calendars(settings)
    assert len(google.token_calls) == 1 and google.token_calls[0]["refresh_token"] == ["RT"]
    google.expire_next = True
    google_calendar.list_calendars(settings)
    assert len(google.token_calls) == 2  # 401, refreshed, asked again
    google.access = "AT2"
    google.refresh_ok = False
    with pytest.raises(google_calendar.CalendarError, match="sign-in expired"):
        google_calendar.list_calendars(settings)


@pytest.mark.anyio
async def test_errors_reach_last_error_in_plain_words(google, settings, monkeypatch):
    settings.gdrive_client_id, settings.gdrive_client_secret = "cid", "secret"
    settings.calendar_source = "google"
    assert calendar_source(settings) == "google:"

    def read(ids, start, end):
        return google_calendar.read_events(settings, ids, start, end)

    cal = CalendarService(calendar_source(settings), google=read)
    assert await cal.upcoming() == []
    assert cal.last_error == "Sign in to Google Calendar in Settings → Recording"

    google_oauth._save(google_calendar.ACCOUNT, settings, {"refresh_token": "RT", "email": "e"})
    google.api_off = True
    assert await cal.events(T0, T0 + timedelta(hours=1), force=True) == []
    assert cal.last_error.startswith("Turn on the Google Calendar API")

    google.api_off = False
    settings.calendar_google_calendars = "gone@vrp.test"
    cal = CalendarService(calendar_source(settings), google=read)
    assert calendar_source(settings) == "google:gone@vrp.test"
    await cal.upcoming()
    assert "gone@vrp.test was not found" in cal.last_error

    # Signed in and readable: events, no error; a later failure keeps the last good copy.
    now = datetime.now().astimezone()
    google.events["primary"] = [
        {
            **ev("now", 0, 1),
            "start": {"dateTime": (now - timedelta(minutes=5)).isoformat()},
            "end": {"dateTime": (now + timedelta(minutes=25)).isoformat()},
        }
    ]
    settings.calendar_google_calendars = ""
    cal = CalendarService(calendar_source(settings), google=read)
    current = await cal.current()
    assert current is not None and current.title == "Meeting now" and cal.last_error is None
    google.api_off = True
    assert [e.title for e in await cal.upcoming()] == ["Meeting now"]  # cached
    await cal.events(now, now + timedelta(hours=1), force=True)
    assert cal.last_error.startswith("Turn on") and (await cal.current()).title == "Meeting now"


def test_the_app_reads_google_through_its_settings(client, ctx, google):
    _sign_in(client, ctx)
    google.events["primary"] = [ev("a", 0, 1)]
    r = client.put("/api/settings", json={"calendar_source": "google"})
    assert r.status_code == 200
    assert ctx.calendar.source == "google:" and ctx.calendar.google is not None
    assert client.get("/api/calendar", params={"refresh": "true"}).json()["error"] is None
    assert google.event_calls and google.event_calls[0]["cal"] == "primary"


def test_settings_and_scopes_stay_apart():
    st = SimpleNamespace(calendar_source="google", calendar_google_calendars="a, b")
    assert calendar_source(st) == "google:a,b"
    assert gdrive.ACCOUNT.file != google_calendar.ACCOUNT.file
    assert "drive" not in google_calendar.SCOPE
