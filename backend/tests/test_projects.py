"""Projects (services/projects.py, api/routes/projects.py): the list, a meeting's project by hand
and by its rules, the vault folder with the project note, the note following a new project, and
the Google Drive folder."""

from datetime import datetime
from pathlib import Path

from mnemosyne.models.session import Session, SummaryData


def _project(client, name, **fields):
    resp = client.post("/api/projects", json={"name": name, **fields})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_create_rename_list_and_delete(client, ctx):
    acme = _project(client, "Acme pilot", description="The pilot")
    assert client.post("/api/projects", json={"name": "acme PILOT"}).status_code == 409
    assert client.post("/api/projects", json={"name": "  "}).status_code == 400
    bad = client.post("/api/projects", json={"name": "X", "obsidian_folder": "../out"})
    assert bad.status_code == 400

    sid = ctx.sessions.create_session("Kickoff").id
    resp = client.put(f"/api/sessions/{sid}/project", json={"project_id": acme["id"]})
    assert resp.status_code == 200 and resp.json()["project_id"] == acme["id"]
    assert (
        client.put(f"/api/sessions/{sid}/project", json={"project_id": "nope"}).status_code == 400
    )

    (info,) = client.get("/api/projects").json()
    assert info["meetings"] == 1 and info["folder"] == "meetings/mnemosyne/Acme pilot"
    summary = next(s for s in client.get("/api/sessions").json() if s["id"] == sid)
    assert summary["project_id"] == acme["id"]

    renamed = client.put(f"/api/projects/{acme['id']}", json={"name": "Acme rollout"}).json()
    assert renamed["name"] == "Acme rollout" and renamed["id"] == acme["id"]
    assert ctx.repo.get(sid).project_id == acme["id"]  # by id: a rename keeps its meetings

    resp = client.delete(f"/api/projects/{acme['id']}")
    assert resp.json() == {"deleted": acme["id"], "meetings": 1}
    assert ctx.repo.get(sid).project_id == ""
    assert client.get("/api/projects").json() == []


def test_the_detail_lists_meetings_and_decisions(client, ctx):
    p = _project(client, "Beta")
    s = ctx.repo.save(
        Session(name="Review", summary="ok", summary_data=SummaryData(decisions=["Ship it"]))
    )
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": p["id"]})
    detail = client.get(f"/api/projects/{p['id']}").json()
    assert [x["id"] for x in detail["sessions"]] == [s.id]
    assert [d["text"] for d in detail["decisions"]] == ["Ship it"]
    assert client.get("/api/projects/missing").status_code == 404


def test_rules_put_new_meetings_in_a_project_but_never_over_a_choice(client, ctx):
    p = _project(client, "Acme", match="acme")
    _project(client, "Old", match="weekly", archived=True)  # archived: offered for nothing
    named = ctx.sessions.create_session("Untitled")
    assert named.project_id == ""
    assert ctx.sessions.rename_session(named.id, "Acme weekly sync").project_id == p["id"]
    assert ctx.sessions.create_session("Team weekly").project_id == ""

    chosen = ctx.sessions.create_session("Untitled")
    client.put(f"/api/sessions/{chosen.id}/project", json={"project_id": "none"})
    assert ctx.sessions.rename_session(chosen.id, "Acme call").project_id == "none"


def test_a_series_joins_the_project(client, ctx):
    a = _project(client, "A")
    b = _project(client, "B")
    s = ctx.sessions.create_session("Standup")
    ctx.repo.update_fields(s.id, series="series-1")
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": a["id"], "series": True})
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": b["id"], "series": True})
    by_id = {p.id: p for p in ctx.settings.projects}
    assert by_id[a["id"]].match_series == [] and by_id[b["id"]].match_series == ["series-1"]
    later = ctx.sessions.create_session("Untitled")
    ctx.repo.update_fields(later.id, series="series-1")
    assert ctx.sessions.recognize(later.id).project_id == b["id"]


def _vault(ctx, tmp_path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    ctx.settings.obsidian_vault_path = str(vault)
    ctx.settings.obsidian_subfolder = "notes"
    return vault


def _export(client, sid) -> Path:
    resp = client.post(f"/api/sessions/{sid}/export/obsidian")
    assert resp.status_code == 200, resp.text
    return Path(resp.json()["path"])


def test_the_note_goes_to_the_project_folder_with_a_project_note(client, ctx, tmp_path):
    vault = _vault(ctx, tmp_path)
    p = _project(client, "Acme")
    s = ctx.repo.save(
        Session(
            name="Kickoff",
            created_at=datetime(2026, 12, 1, 9, 0),
            summary="ok",
            summary_data=SummaryData(decisions=["Go"]),
        )
    )
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": p["id"]})
    path = _export(client, s.id)
    assert path == vault / "notes" / "Acme" / "2026-12-01-Kickoff.md"
    assert 'project: "[[Acme]]"' in path.read_text()
    project_note = (vault / "notes" / "Acme" / "Acme.md").read_text()
    assert "mnemosyne: project" in project_note
    assert "[[2026-12-01-Kickoff|Kickoff]]" in project_note and "- Go" in project_note

    # Another project: the note moves along (no copy left behind).
    other = _project(client, "Beta", obsidian_folder="Clients/Beta")
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": other["id"]})
    moved = _export(client, s.id)
    assert moved == vault / "Clients" / "Beta" / "2026-12-01-Kickoff.md"
    assert not path.exists()
    assert (vault / "Clients" / "Beta" / "Beta.md").exists()


def test_a_note_of_the_users_named_like_the_project_is_left_alone(client, ctx, tmp_path):
    vault = _vault(ctx, tmp_path)
    p = _project(client, "Acme")
    mine = vault / "notes" / "Acme" / "Acme.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("# My own page\n")
    s = ctx.sessions.create_session("Kickoff")
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": p["id"]})
    _export(client, s.id)
    assert mine.read_text() == "# My own page\n"


def test_the_drive_folder_is_the_projects(client, ctx):
    from mnemosyne.services import gdrive

    p = _project(client, "Acme", drive_folder="ACME Corp")
    q = _project(client, "Beta")
    s = ctx.sessions.create_session("Kickoff")
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": p["id"]})
    assert gdrive.client_name(ctx, ctx.repo.get(s.id)) == "ACME Corp"
    client.put(f"/api/sessions/{s.id}/project", json={"project_id": q["id"]})
    assert gdrive.client_name(ctx, ctx.repo.get(s.id)) == "Beta"
