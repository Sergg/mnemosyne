"""The Windows desktop calendar: classic Outlook through a PowerShell COM script, stubbed here
(tests never run PowerShell or touch Outlook)."""

import base64
import json
import subprocess
from datetime import datetime, timedelta

import pytest

from mnemosyne.config import Settings
from mnemosyne.services import desktop_calendar as dc
from mnemosyne.services import outlook_calendar as oc
from mnemosyne.services.calendar_service import CalendarService, calendar_source
from mnemosyne.services.meeting_types import series_of

GID = "040000008200E00074C5B7101A82E00800000000"


def item(start, end, **over):
    base = {
        "uid": f"{GID}@{start}",
        "series": GID,
        "subject": "Weekly sync",
        "location": "Teams",
        "start": start,
        "end": end,
        "all_day": False,
        "cancelled": False,
        "body": "Agenda\r\n- Budget\r\n- Hiring\r\n\r\n",
        "organizer": {"name": "Ana Silva", "email": "ana@example.com"},
        "attendees": [
            {"name": "Ana Silva", "email": "ana@example.com", "type": 1},
            {"name": "bo.chen@example.com", "email": "bo.chen@example.com", "type": 2},
            {"name": "Room 4.01", "email": "room401@example.com", "type": 3},
            {
                "name": "Zoë Ångström",
                "email": "/o=ExchangeLabs/ou=Exchange/cn=Recipients/cn=x",
                "type": 1,
            },
        ],
    }
    return base | over


def answer(**data):
    return json.dumps({"ok": True, **data}, ensure_ascii=False)


class Runner:
    """Stands in for run_powershell: records the scripts, answers canned JSON."""

    def __init__(self, out):
        self.out = out
        self.scripts = []

    def __call__(self, text, timeout=oc.TIMEOUT):
        self.scripts.append(text)
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


def test_events_map_like_an_ics_feed():
    run = Runner(
        answer(
            events=[
                item("2026-12-17T10:00:00+03:00", "2026-12-17T10:30:00+03:00"),
                item("2026-12-18T00:00:00+03:00", "2026-12-19T00:00:00+03:00", all_day=True),
                item("2026-12-17T12:00:00+03:00", "2026-12-17T13:00:00+03:00", cancelled=True),
                item("2026-12-17T08:00:00+03:00", "2026-12-17T20:00:00+03:00", subject="OOO"),
                item("2026-12-17T09:00:00+03:00", "2026-12-17T09:15:00+03:00", subject=""),
            ]
        )
    )
    start = datetime(2026, 12, 16).astimezone()
    events = oc.read_events([], start, start + timedelta(days=15), run=run)
    assert [e.title for e in events] == ["Untitled event", "Weekly sync"]
    ev = events[1]
    assert ev.start.isoformat() == "2026-12-17T10:00:00+03:00"
    assert ev.uid == f"{GID}@2026-12-17T10:00:00+03:00" and series_of(ev.uid) == GID
    assert ev.attendees == ["Ana Silva", "Bo Chen", "Zoë Ångström"]  # no room, no duplicate
    assert ev.attendee_emails == {"Ana Silva": "ana@example.com", "Bo Chen": "bo.chen@example.com"}
    assert ev.location == "Teams" and ev.description == "Agenda\n- Budget\n- Hiring"


def test_the_script_carries_the_window_and_only_hex_folder_ids():
    run = Runner(answer(events=[]))
    start = datetime(2026, 12, 16, 9, 0).astimezone()
    oc.read_events(["00AB12", "x'; Remove-Item C:\\", ""], start, start + timedelta(days=1), run)
    text = run.scripts[0]
    assert "$mode = 'read'" in text and "$ids = @('00AB12')" in text
    assert f"$startIso = '{start.isoformat()}'" in text
    assert "Remove-Item" not in text.split("$ErrorActionPreference")[0]
    for needle in (
        "Outlook.Application",
        "GetDefaultFolder(9)",
        "IncludeRecurrences = $true",
        "Sort('[Start]')",
        "Restrict($filter)",
        "GetExchangeUser()",
        "GlobalAppointmentID",
        "OutputEncoding",
    ):
        assert needle in text


def test_lists_each_stores_calendar():
    run = Runner(
        answer(calendars=[{"uid": "00AA", "name": "Calendar", "account": "ana@example.com"}])
    )
    cals = oc.list_calendars(run=run)
    assert [(c.uid, c.name, c.account) for c in cals] == [("00AA", "Calendar", "ana@example.com")]
    assert "$mode = 'list'" in run.scripts[0]


def test_one_calendar_unwrapped_by_powershell_still_reads():
    run = Runner(
        json.dumps({"ok": True, "calendars": {"uid": "00AA", "name": "C", "account": "A"}})
    )
    assert [c.uid for c in oc.list_calendars(run=run)] == ["00AA"]


@pytest.mark.parametrize(
    "out",
    [
        json.dumps({"ok": False, "error": "Class not registered"}),  # the new Outlook / none
        "garbage",
        oc.OutlookUnavailable("Outlook did not answer within 45 s"),
    ],
)
def test_outlook_missing_is_reported_with_the_ics_hint(out):
    with pytest.raises(oc.OutlookUnavailable) as err:
        oc.read_events([], datetime.now().astimezone(), datetime.now().astimezone(), Runner(out))
    assert str(err.value).startswith(oc.MESSAGE)


def test_run_powershell_encodes_hides_and_times_out(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen["args"], seen["kw"] = args, kw
        return subprocess.CompletedProcess(args, 0, b'{"ok": true}', b"")

    monkeypatch.setattr(oc.shutil, "which", lambda name: "C:\\ps\\powershell.exe")
    monkeypatch.setattr(oc.subprocess, "run", fake_run)
    monkeypatch.setattr(oc.procs, "no_window_kwargs", lambda: {"creationflags": 0x08000000})
    assert oc.run_powershell("Write-Output 'é'") == '{"ok": true}'
    args = seen["args"]
    assert args[1:4] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    assert base64.b64decode(args[4]).decode("utf-16-le") == "Write-Output 'é'"
    assert seen["kw"]["timeout"] == oc.TIMEOUT and seen["kw"]["creationflags"] == 0x08000000

    def slow(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    monkeypatch.setattr(oc.subprocess, "run", slow)
    with pytest.raises(oc.OutlookUnavailable, match="did not answer"):
        oc.run_powershell("x")
    monkeypatch.setattr(oc.shutil, "which", lambda name: None)
    with pytest.raises(oc.OutlookUnavailable, match="PowerShell"):
        oc.run_powershell("x")


def test_desktop_source_is_on_for_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    st = Settings(calendar_source="desktop", calendar_desktop_calendars="00AA")
    assert calendar_source(st) == "desktop:00AA"


def test_desktop_calendar_list_goes_to_outlook_on_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    cal = dc.DesktopCalendar(uid="00AA", name="Calendar", account="Outlook")
    monkeypatch.setattr(oc, "list_calendars", lambda: [cal])
    assert dc.list_calendars() == [cal]


@pytest.mark.anyio
async def test_the_calendar_service_reads_outlook_on_windows(monkeypatch):
    now = datetime.now().astimezone().replace(second=0, microsecond=0)
    out = answer(
        events=[
            item(
                (now - timedelta(minutes=5)).isoformat(), (now + timedelta(minutes=25)).isoformat()
            ),
            item(
                (now + timedelta(days=2)).isoformat(),
                (now + timedelta(days=2, hours=1)).isoformat(),
            ),
        ]
    )
    run = Runner(out)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(oc, "run_powershell", run)
    cal = CalendarService("desktop:")
    current = await cal.current()
    assert current is not None and current.title == "Weekly sync" and cal.last_error is None
    assert len(await cal.upcoming(hours=72)) == 2
    assert "$ids = @()" in run.scripts[0]


@pytest.mark.anyio
async def test_the_calendar_service_shows_why_outlook_failed(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")

    def missing(uids, s, e):
        raise oc.OutlookUnavailable("Class not registered")

    monkeypatch.setattr(oc, "read_events", missing)
    cal = CalendarService("desktop:")
    assert await cal.current() is None
    assert cal.last_error == f"{oc.MESSAGE} (Class not registered)"
