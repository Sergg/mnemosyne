"""Projects: a meeting belongs to at most one (Session.project_id, by the project's id).

Projects are settings of this computer (`settings.projects`, like meeting types), so a meeting's
project is local too: not synced, not in records. A meeting gets one by hand (the picker in its
header), or when it is created or named: the first project whose rules recognize it (the same
rules as meeting types, services/meeting_types.py `match_type`); "none" means the user chose no
project, and is never replaced.

A project gives the meeting's Obsidian note its folder (`<obsidian_subfolder>/<name>` unless
the project names one), where a project note (`<name>.md`, frontmatter `mnemosyne: project`)
lists its meetings, decisions and open action items; and the Google Drive client folder.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import Project, Settings
from ..fsutil import replace_retry, safe_filename
from ..models.session import Session

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)

NONE = "none"
MARKER = "mnemosyne: project"


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def active(settings: Settings) -> list[Project]:
    """The projects a meeting can be put in (not archived)."""
    return [p for p in settings.projects if not p.archived]


def get(settings: Settings, project_id: str) -> Project | None:
    return next((p for p in settings.projects if p.id == project_id), None)


def of_session(settings: Settings, session: Session) -> Project | None:
    """The meeting's project; None without one (or when it was deleted)."""
    if not session.project_id or session.project_id == NONE:
        return None
    return get(settings, session.project_id)


def folder_name(name: str) -> str:
    """A project name as one folder or file name."""
    return safe_filename(name.replace("/", "-").replace("\\", "-"))


def folder(settings: Settings, project: Project) -> str:
    """The vault folder of a project's meeting notes, relative to the vault."""
    own = project.obsidian_folder.strip().strip("/")
    if own:
        return own
    base = settings.obsidian_subfolder.strip().strip("/")
    return f"{base}/{folder_name(project.name)}" if base else folder_name(project.name)


def folders(settings: Settings) -> set[str]:
    return {folder(settings, p) for p in settings.projects}


def drive_folder(settings: Settings, session: Session) -> str:
    """The Google Drive client folder the meeting's project gives; "" = none."""
    project = of_session(settings, session)
    if project is None:
        return ""
    return (project.drive_folder or project.name).strip()


# ---- recognition ---------------------------------------------------------------------------


def context(app: AppContext, session: Session) -> dict:
    """What match_type needs besides the title (as for meeting types; the organization only
    when a project asks for one)."""
    from . import meeting_types

    extra = meeting_types.match_context(app, session)
    if not extra.get("organization") and any(p.match_organizations for p in active(app.settings)):
        from . import organizations

        try:
            found = organizations.for_meeting(
                app, session.name, [*extra["people"], *extra["emails"]]
            )
        except Exception:
            logger.warning("No organization for %s", session.id, exc_info=True)
            found = None
        extra["organization"] = found.name if found else ""
    return extra


def recognize(settings: Settings, session: Session, extra: dict) -> Project | None:
    """The project whose rules the meeting matches, None for none."""
    from .meeting_types import match_type

    candidates = [p for p in active(settings) if _has_rules(p)]
    if not candidates:
        return None
    return match_type(session.name, candidates, **extra)  # type: ignore[arg-type]


def _has_rules(p: Project) -> bool:
    return bool(
        p.match.strip() or p.match_people.strip() or p.match_series or p.match_organizations.strip()
    )


def wants_recognition(settings: Settings, session: Session) -> bool:
    """A meeting without a project, of this computer's person (never one shared with me, never
    on a team server: projects are personal)."""
    return (
        not session.project_id
        and not session.shared_from
        and not settings.team_mode
        and any(_has_rules(p) for p in active(settings))
    )


# ---- the project note ----------------------------------------------------------------------


def _yaml(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_note(
    project: Project,
    meetings: list[Session],
    open_items: list[tuple[str, str, str | None]],  # (meeting stem, text, owner)
    today: date | None = None,
) -> str:
    """The project note: description, meetings newest first, recent decisions, open items."""
    from ..export.obsidian import note_stem

    out = [
        "---",
        MARKER,
        "tags: [project, mnemosyne]",
        f"project: {_yaml(project.name)}",
        f"updated: {(today or date.today()).isoformat()}",
        "---",
        "",
        f"# {project.name}",
        "",
    ]
    if project.description.strip():
        out += [project.description.strip(), ""]
    out += ["## Meetings", ""]
    for s in meetings:
        out.append(f"- {s.created_at.strftime('%Y-%m-%d')} [[{note_stem(s)}|{s.name}]]")
    if not meetings:
        out.append("_No meetings yet._")
    out.append("")
    decisions = [
        (note_stem(s), d) for s in meetings if s.summary_data for d in s.summary_data.decisions
    ][:30]
    if decisions:
        out += ["## Decisions", ""]
        out += [f"- {d} ([[{stem}]])" for stem, d in decisions]
        out.append("")
    if open_items:
        out += ["## Open action items", ""]
        for stem, text, owner in open_items[:50]:
            who = f" ({owner})" if owner else ""
            out.append(f"- {text}{who} ([[{stem}]])")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _ours(path: Path) -> bool:
    try:
        return MARKER in path.read_text(encoding="utf-8")[:300]
    except OSError:
        return False


def write_note(app: AppContext, vault: Path, project: Project) -> Path | None:
    """Write (or rewrite) the project's note in its folder. Never overwrites a note of the
    user's of that name. Returns its path, None when it was left alone."""
    from ..export.obsidian import note_stem
    from ..summarization.privacy import redact_identifiers

    path = vault / folder(app.settings, project) / f"{folder_name(project.name)}.md"
    if path.exists() and not _ours(path):
        logger.info("%s is the user's own note: the project note is not written", path)
        return None
    meetings = []
    for summary in app.repo.list_summaries():  # newest first, what the caller may read
        if summary.project_id != project.id or summary.shared_from:
            continue
        s = app.repo.get(summary.id)
        if s is not None:
            meetings.append(s)
    items = [
        (note_stem(s), a.text, a.owner)
        for s in meetings
        if s.summary_data
        for a in s.summary_data.action_items
        if not a.done
    ]
    text = render_note(project, meetings, items)
    if app.settings.redact_exports:
        text = redact_identifiers(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    path.write_text(text, encoding="utf-8")
    return path


# ---- a meeting's note following its project ------------------------------------------------


def follow_note(app: AppContext, session: Session, path: Path, vault: Path) -> None:
    """The meeting's note was written to another folder before (another project, or none):
    move it to `path`, with its merge record, so the user's edits stay with it. Only a note of
    ours with the same file name, and only when nothing is at `path` yet."""

    from .vault_sync import is_ours

    if path.exists():
        return
    record = app.repo.get_vault_note(session.id)
    old: Path | None = None
    if record is not None and record["path"] != str(path):
        old = Path(record["path"])
    elif record is None:
        # No record (no merge sidecar): look in the other folders the app writes to.
        from .meeting_types import available_types

        st = app.settings
        places = {st.obsidian_subfolder} | {t.obsidian_folder for t in available_types(st)}
        places |= folders(st)
        found = [
            vault / f / path.name
            for f in places
            if f and (vault / f / path.name) != path and (vault / f / path.name).is_file()
        ]
        old = found[0] if len(found) == 1 else None
    if old is None or old.name != path.name or not old.is_file():
        return
    try:
        if not is_ours(old.read_text(encoding="utf-8")):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_retry(old, path)
    except OSError:
        logger.warning("Could not move the note of %s to %s", session.id, path, exc_info=True)
        return
    if record is not None:
        app.repo.put_vault_note(
            session.id, str(path), record["history"], record["boxes"], record["written_sha"]
        )
    seen = app.vault_seen.pop(str(old), None)
    if seen is not None:
        app.vault_seen[str(path)] = seen
    logger.info("Moved the note of %s to %s", session.id, path)


def clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()[:120]
