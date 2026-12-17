"""The desktop calendar on Windows: classic Outlook's calendars, read through its COM object model.

Linux reads GNOME Online Accounts (desktop_calendar.py); Windows has no such service, but work
calendars that cannot publish an ICS address are usually in Outlook. We run one PowerShell
script per read (no Python dependency, no temp files: the script goes in `-EncodedCommand`),
which asks `Outlook.Application` for the default store's calendar (or the chosen ones), lists
the occurrences in the window with recurrences expanded, and prints JSON. The new Outlook (and
Outlook on the web) has no COM object model: then the source reports itself unavailable and
the person uses an ICS link. A read never blocks longer than `TIMEOUT`.

COM starts Outlook when it is not running; the script quits it again in that case, so a refresh
does not leave a hidden Outlook behind.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import shutil
import subprocess
from datetime import datetime

from .. import procs
from .calendar_service import MAX_MEETING, CalendarEvent, name_and_email, plain_text
from .desktop_calendar import DesktopCalendar

logger = logging.getLogger(__name__)

MESSAGE = "Desktop calendar on Windows reads classic Outlook; use an ICS link otherwise"
TIMEOUT = 45.0  # seconds: a cold Outlook start with a big mailbox takes a while
BODY_CHARS = 8000  # descriptions are cut here in the script (agendas sit at the top)
MAX_ITEMS = 2000  # per folder, a guard against a runaway recurrence

OL_RESOURCE = 3  # Recipient.Type olResource: rooms and equipment, not people

_ENTRY_ID = re.compile(r"^[0-9A-Fa-f]{2,1024}$")


class OutlookUnavailable(RuntimeError):
    """Classic Outlook could not be read (missing, the new Outlook, COM failed, no answer)."""

    plain = True  # calendar_service shows the message as is

    def __init__(self, detail: str = ""):
        super().__init__(f"{MESSAGE} ({detail})" if detail else MESSAGE)


SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$inv = [Globalization.CultureInfo]::InvariantCulture
function Out-Json($o) { [Console]::Out.Write((ConvertTo-Json -InputObject $o -Depth 6 -Compress)) }
function Smtp($entry) {
  if ($null -eq $entry) { return '' }
  try {
    if ($entry.Type -eq 'EX') {
      try {
        $u = $entry.GetExchangeUser()
        if ($u -and $u.PrimarySmtpAddress) { return [string]$u.PrimarySmtpAddress }
      } catch {}
      try {
        $d = $entry.GetExchangeDistributionList()
        if ($d -and $d.PrimarySmtpAddress) { return [string]$d.PrimarySmtpAddress }
      } catch {}
      $smtp = 'http://schemas.microsoft.com/mapi/proptag/0x39FE001E'  # PR_SMTP_ADDRESS
      try { return [string]$entry.PropertyAccessor.GetProperty($smtp) } catch { return '' }
    }
    return [string]$entry.Address
  } catch { return '' }
}
function Stamp($d, $allDay) {
  if ($allDay) { return $d.ToString('yyyy-MM-dd', $inv) }
  return ([DateTimeOffset]$d).ToString('yyyy-MM-ddTHH:mm:sszzz', $inv)
}
try {
  $running = @(Get-Process -Name OUTLOOK -ErrorAction SilentlyContinue).Count -gt 0
  $app = New-Object -ComObject Outlook.Application
  $ns = $app.GetNamespace('MAPI')
} catch { Out-Json @{ ok = $false; error = [string]$_.Exception.Message }; exit 2 }
try {
  if ($mode -eq 'list') {
    $cals = New-Object System.Collections.Generic.List[object]
    foreach ($store in $ns.Stores) {
      try { $f = $store.GetDefaultFolder(9) } catch { continue }
      $cals.Add(@{
        uid = [string]$f.EntryID; name = [string]$f.Name; account = [string]$store.DisplayName
      })
    }
    Out-Json @{ ok = $true; calendars = $cals.ToArray() }
  } else {
    $folders = New-Object System.Collections.Generic.List[object]
    if ($ids.Count -eq 0) { $folders.Add($ns.GetDefaultFolder(9)) }
    foreach ($id in $ids) { try { $folders.Add($ns.GetFolderFromID($id)) } catch {} }
    $from = [DateTimeOffset]::Parse($startIso, $inv).LocalDateTime
    $to = [DateTimeOffset]::Parse($endIso, $inv).LocalDateTime
    $filter = "[Start] < '" + $to.ToString('g') + "' AND [End] > '" + $from.ToString('g') + "'"
    $events = New-Object System.Collections.Generic.List[object]
    foreach ($folder in $folders) {
      $items = $folder.Items
      $items.IncludeRecurrences = $true
      $items.Sort('[Start]')
      $found = $items.Restrict($filter)
      $item = $found.GetFirst()
      $n = 0
      while ($null -ne $item -and $n -lt $maxItems) {
        $n++
        try {
          if ($item.Class -eq 26) {
            $allDay = [bool]$item.AllDayEvent
            $start = Stamp $item.Start $allDay
            $gid = [string]$item.GlobalAppointmentID
            if (-not $gid) { $gid = [string]$item.EntryID }
            $org = @{ name = [string]$item.Organizer; email = '' }
            try {
              $o = $item.GetOrganizer()
              if ($o) { $org = @{ name = [string]$o.Name; email = (Smtp $o) } }
            } catch {}
            $people = New-Object System.Collections.Generic.List[object]
            foreach ($r in $item.Recipients) {
              $mail = ''
              try { $mail = Smtp $r.AddressEntry } catch {}
              if (-not $mail) { try { $mail = [string]$r.Address } catch {} }
              $people.Add(@{ name = [string]$r.Name; email = $mail; type = [int]$r.Type })
            }
            $body = [string]$item.Body
            if ($body.Length -gt $bodyChars) { $body = $body.Substring(0, $bodyChars) }
            $events.Add(@{
              uid = $gid + '@' + $start; series = $gid
              subject = [string]$item.Subject; location = [string]$item.Location
              start = $start; end = (Stamp $item.End $allDay); all_day = $allDay
              cancelled = ($item.MeetingStatus -in 5, 7)
              body = $body; organizer = $org; attendees = $people.ToArray()
            })
          }
        } catch {}
        $item = $found.GetNext()
      }
    }
    Out-Json @{ ok = $true; events = $events.ToArray() }
  }
} catch { Out-Json @{ ok = $false; error = [string]$_.Exception.Message }; exit 2 }
finally { if (-not $running) { try { $app.Quit() } catch {} } }
"""


def _ps_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def script(mode: str, ids: list[str] = (), start: datetime | None = None, end=None) -> str:
    """The PowerShell script for one call: a preamble of values, then `SCRIPT`. Folder ids are
    Outlook EntryIDs (hex); anything else is dropped, so nothing foreign reaches the script."""
    good = [i for i in ids if _ENTRY_ID.match(i)]
    lines = [
        f"$mode = {_ps_string(mode)}",
        "$ids = @(" + ", ".join(_ps_string(i) for i in good) + ")",
        f"$startIso = {_ps_string(start.isoformat() if start else '')}",
        f"$endIso = {_ps_string(end.isoformat() if end else '')}",
        f"$bodyChars = {BODY_CHARS}",
        f"$maxItems = {MAX_ITEMS}",
    ]
    return "\n".join(lines) + "\n" + SCRIPT


def run_powershell(text: str, timeout: float = TIMEOUT) -> str:
    """Run a script with Windows PowerShell, no window, no profile; its stdout as text."""
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe is None:
        raise OutlookUnavailable("PowerShell was not found")
    encoded = base64.b64encode(text.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            **procs.no_window_kwargs(),
        )
    except subprocess.TimeoutExpired as e:
        raise OutlookUnavailable(f"Outlook did not answer within {timeout:.0f} s") from e
    except OSError as e:
        raise OutlookUnavailable(f"could not start PowerShell: {e}") from e
    out = proc.stdout.decode("utf-8-sig", errors="replace")
    if not out.strip():
        err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise OutlookUnavailable(err[-1] if err else f"PowerShell exited with {proc.returncode}")
    return out


def _answer(out: str, key: str) -> list:
    text = out.strip()
    try:
        # From the first brace, and only the one object: stray output around it is ignored.
        data, _ = json.JSONDecoder().raw_decode(text[text.index("{") :] if "{" in text else text)
    except ValueError as e:
        raise OutlookUnavailable("unreadable answer from Outlook") from e
    if not isinstance(data, dict) or not data.get("ok"):
        detail = str(data.get("error", "")) if isinstance(data, dict) else ""
        raise OutlookUnavailable(detail.strip() or "Outlook could not be opened")
    value = data.get(key) or []
    return value if isinstance(value, list) else [value]  # one element can come unwrapped


def list_calendars(run=None) -> list[DesktopCalendar]:
    """Each Outlook store's default calendar (the mailbox, shared mailboxes, PST files)."""
    run = run or run_powershell
    out = []
    for c in _answer(run(script("list")), "calendars"):
        if isinstance(c, dict) and c.get("uid"):
            out.append(
                DesktopCalendar(
                    uid=str(c["uid"]),
                    name=str(c.get("name") or "Calendar"),
                    account=str(c.get("account") or "Outlook"),
                )
            )
    return out


def read_events(uids: list[str], start: datetime, end: datetime, run=None) -> list[CalendarEvent]:
    """The meetings in these calendars (the default one when `uids` is empty) between start and
    end, mapped the way calendar_service.parse_events maps an ICS feed."""
    run = run or run_powershell
    return parse(_answer(run(script("read", uids, start, end)), "events"))


def parse(items: list) -> list[CalendarEvent]:
    events = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        try:
            ev = _event(raw)
        except (KeyError, TypeError, ValueError) as e:
            logger.debug("Skipping an Outlook item: %s", e)
            continue
        if ev is not None:
            events.append(ev)
    events.sort(key=lambda ev: ev.start)
    return events


def _event(raw: dict) -> CalendarEvent | None:
    if raw.get("cancelled") or raw.get("all_day"):
        return None  # cancelled, or all-day (not a meeting): as for an ICS feed
    s = _aware(raw["start"])
    e = _aware(raw["end"]) if raw.get("end") else None
    if e is None or e <= s:
        return None
    if e - s > MAX_MEETING:
        return None
    people: list[str] = []
    emails: dict[str, str] = {}
    org = raw.get("organizer") or {}
    attendees = raw.get("attendees") or []
    if isinstance(attendees, dict):
        attendees = [attendees]
    for person in [org, *attendees]:
        if not isinstance(person, dict):
            continue
        if person.get("type") == OL_RESOURCE:
            continue
        name, email = name_and_email(str(person.get("name") or ""), str(person.get("email") or ""))
        if name and name not in people:
            people.append(name)
        if name and email:
            emails.setdefault(name, email)
    series = str(raw.get("series") or "") or str(raw.get("uid") or "").rsplit("@", 1)[0]
    return CalendarEvent(
        uid=f"{series}@{s.isoformat()}",  # series_of() gives the series back, as on Linux
        title=str(raw.get("subject") or "").strip() or "Untitled event",
        start=s,
        end=e,
        location=str(raw.get("location") or "").strip(),
        attendees=people,
        attendee_emails=emails,
        description=plain_text(str(raw.get("body") or "")),
    )


def _aware(value: str) -> datetime:
    t = datetime.fromisoformat(str(value))
    return t if t.tzinfo else t.astimezone()
