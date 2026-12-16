"""Projects (services/projects.py): the list, each project's meetings and decisions, and the
project of a meeting. Projects are this computer's person's settings: changing them is owner
only (a team member's app or a contact never gets here)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field

from ...config import Project, Settings, save_settings
from ...models.base import ApiModel
from ...models.session import Session, SessionSummary
from ...services import projects
from ..auth import require_owner_channel
from ..context import AppContext, get_ctx

router = APIRouter(prefix="/api", tags=["projects"])
OWNER = [Depends(require_owner_channel)]


class ProjectInput(ApiModel):
    name: str
    description: str = ""
    color: str = ""
    obsidian_folder: str = ""
    drive_folder: str = ""
    match: str = ""
    match_people: str = ""
    match_series: list[str] = Field(default_factory=list)
    match_organizations: str = ""
    archived: bool = False


class ProjectInfo(ApiModel):
    project: Project
    meetings: int  # how many meetings the caller can read are in it
    last_meeting_at: datetime | None
    folder: str  # its meeting notes' vault folder (relative to the vault)


class ProjectDecision(ApiModel):
    session_id: str
    session_name: str
    created_at: datetime
    text: str


class ProjectDetail(ProjectInfo):
    sessions: list[SessionSummary]  # newest first
    decisions: list[ProjectDecision]  # newest meeting first


class ProjectChoice(ApiModel):
    project_id: str  # a project's id, or "none"
    # Also put the meeting's calendar series in the project: its later meetings join by
    # themselves (and the series leaves any other project).
    series: bool = False


async def _save(ctx: AppContext, items: list[Project]) -> None:
    new = Settings.model_validate(
        {**ctx.settings.model_dump(), "projects": [p.model_dump() for p in items]}
    )
    save_settings(new)
    await ctx.apply_settings(new)


def _info(ctx: AppContext, project: Project, rows: list[SessionSummary]) -> ProjectInfo:
    mine = [r for r in rows if r.project_id == project.id]
    return ProjectInfo(
        project=project,
        meetings=len(mine),
        last_meeting_at=mine[0].created_at if mine else None,
        folder=projects.folder(ctx.settings, project),
    )


def _checked(ctx: AppContext, data: ProjectInput, project_id: str | None = None) -> dict:
    name = projects.clean_name(data.name)
    if not name:
        raise HTTPException(status_code=400, detail="Give the project a name")
    if any(
        p.name.casefold() == name.casefold() and p.id != project_id for p in ctx.settings.projects
    ):
        raise HTTPException(status_code=409, detail=f'There is already a project "{name}"')
    folder = data.obsidian_folder.strip().strip("/")
    if folder and (".." in folder.split("/") or folder.startswith("~")):
        raise HTTPException(status_code=400, detail="The Obsidian folder must be inside the vault")
    return {**data.model_dump(), "name": name, "obsidian_folder": folder}


@router.get("/projects", response_model=list[ProjectInfo])
async def list_projects(ctx: AppContext = Depends(get_ctx)):
    rows = ctx.repo.list_summaries()
    return [_info(ctx, p, rows) for p in ctx.settings.projects]


@router.post("/projects", response_model=Project, dependencies=OWNER)
async def create_project(data: ProjectInput, ctx: AppContext = Depends(get_ctx)):
    project = Project(id=projects.new_id(), **_checked(ctx, data))
    await _save(ctx, [*ctx.settings.projects, project])
    return project


@router.get("/projects/{project_id}", response_model=ProjectDetail)
async def get_project(project_id: str, ctx: AppContext = Depends(get_ctx)):
    project = projects.get(ctx.settings, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    rows = ctx.repo.list_summaries()  # what the caller may read, newest first
    sessions = [r for r in rows if r.project_id == project.id]
    decisions = []
    for r in sessions:
        if not r.has_summary:
            continue
        s = ctx.repo.get(r.id)
        if s is None or s.summary_data is None:
            continue
        decisions += [
            ProjectDecision(session_id=s.id, session_name=s.name, created_at=s.created_at, text=d)
            for d in s.summary_data.decisions
        ]
    return ProjectDetail(
        **_info(ctx, project, rows).model_dump(), sessions=sessions, decisions=decisions
    )


@router.put("/projects/{project_id}", response_model=Project, dependencies=OWNER)
async def update_project(project_id: str, data: ProjectInput, ctx: AppContext = Depends(get_ctx)):
    if projects.get(ctx.settings, project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    project = Project(id=project_id, **_checked(ctx, data, project_id))
    await _save(ctx, [project if p.id == project_id else p for p in ctx.settings.projects])
    return project


@router.delete("/projects/{project_id}", dependencies=OWNER)
async def delete_project(project_id: str, ctx: AppContext = Depends(get_ctx)):
    """The project only: its meetings stay, without a project (their vault notes stay where
    they are until they are exported again)."""
    if projects.get(ctx.settings, project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    await _save(ctx, [p for p in ctx.settings.projects if p.id != project_id])
    cleared = ctx.repo.clear_project(project_id)
    return {"deleted": project_id, "meetings": cleared}


@router.put("/sessions/{session_id}/project", response_model=Session)
async def set_session_project(
    session_id: str, choice: ProjectChoice, request: Request, ctx: AppContext = Depends(get_ctx)
):
    session = ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.shared_from:
        raise HTTPException(status_code=409, detail="A meeting shared with you has no project")
    project = None
    if choice.project_id != projects.NONE:
        project = projects.get(ctx.settings, choice.project_id)
        if project is None:
            raise HTTPException(status_code=400, detail="No such project")
    if choice.series and session.series:
        require_owner_channel(request)  # a project's rules are settings
        changed = []
        for p in ctx.settings.projects:
            wanted = [s for s in p.match_series if s != session.series]
            if project is not None and p.id == project.id:
                wanted.append(session.series)
            changed.append(p.model_copy(update={"match_series": wanted}))
        await _save(ctx, changed)
    updated = ctx.sessions.set_project(session_id, project.id if project else projects.NONE)
    if updated is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return updated
