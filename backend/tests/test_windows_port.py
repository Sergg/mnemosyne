"""The Windows port of the non-recording backend (docs/plans/2026-12-16-windows.md): file names
from titles, notes that differ only in case, and the Windows branches, run on any OS by
pretending to be Windows (sys.platform monkeypatched)."""

from __future__ import annotations

import io
import os
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemosyne import fsutil
from mnemosyne.api.routes.export import export_session
from mnemosyne.export.obsidian import sanitize_filename
from mnemosyne.models.session import ActionItem, Session, SummaryData
from mnemosyne.services import vault_sync

# ---- names from titles ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["Weekly sync", "Team  sync", "Встреча с клиентом", "Q3 plan (draft)", "a.b", "Ünïcødé – ok"],
)
def test_names_that_were_valid_stay_the_same(name):
    assert sanitize_filename(name) == name
    assert fsutil.safe_filename(name) == name


def test_what_windows_refuses_goes():
    assert sanitize_filename('a<b>c:d"e/f\\g|h?i*j') == "abcdefghij"
    assert sanitize_filename("  trailing dots... ") == "trailing dots"
    assert sanitize_filename("line\nbreak\ttab") == "linebreaktab"
    assert sanitize_filename("???") == "untitled"
    assert sanitize_filename("CON") == "CON_"
    assert sanitize_filename("nul.txt") == "nul_.txt"
    assert sanitize_filename("Console") == "Console"


def test_long_names_fit_every_file_system():
    assert len(fsutil.safe_filename("x" * 400)) == fsutil.MAX_NAME
    cyrillic = fsutil.safe_filename("ж" * 140)  # 280 bytes of UTF-8: over ext4's 255
    assert len(cyrillic.encode("utf-8")) <= fsutil.MAX_BYTES
    assert cyrillic == "ж" * (fsutil.MAX_BYTES // 2)


def test_drive_project_and_clip_names():
    from mnemosyne.services import clips, gdrive, projects

    assert gdrive.safe_name("A/B: c") == "A_B_ c"  # as before
    assert gdrive.safe_name("Acme Inc.") == "Acme Inc"
    assert gdrive.safe_name("PRN") == "PRN_"
    assert gdrive.safe_name("   ") == gdrive.DEFAULT_CLIENT
    assert projects.folder_name("R&D/Ops") == "R&D-Ops"
    assert projects.folder_name("a\\b") == "a-b"
    session = Session(name="AUX", created_at=datetime(2026, 12, 1))
    assert clips.clip_filename(session, 61) == "AUX_ 1m01s.ogg"
    assert clips.clip_filename(Session(name="?!"), 0) == "Quote 0m00s.ogg"


def test_replace_retry_waits_for_a_file_held_open(monkeypatch, tmp_path):
    monkeypatch.setattr(fsutil, "WINDOWS", True)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    calls = []
    real = os.replace

    def busy_twice(src, dst):
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", busy_twice)
    (tmp_path / "a").write_text("new")
    fsutil.replace_retry(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text() == "new" and len(calls) == 3

    monkeypatch.setattr(fsutil.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(fsutil.FileBusyError, match="open in another program"):
        fsutil.replace_retry(tmp_path / "b", tmp_path / "c", attempts=3)


# ---- "Sync" and "sync" on one day: two notes -------------------------------------------------


def _day(*names: str, day: int = 12):
    return [(f"id{n}", name, datetime(2026, 10, day, 9 + n)) for n, name in enumerate(names)]


def test_unique_stems_tell_case_variants_apart():
    stems = vault_sync.unique_stems(_day("Sync", "sync", "SYNC", "Sync", "Other"))
    assert stems == {
        "id0": "2026-10-12-Sync",
        "id1": "2026-10-12-sync (2)",
        "id2": "2026-10-12-SYNC (3)",
        "id3": "2026-10-12-Sync",  # the same name as before: one note, as it always was
        "id4": "2026-10-12-Other",
    }
    # The oldest spelling keeps the plain name whatever order the meetings come in.
    assert vault_sync.unique_stems(list(reversed(_day("Sync", "sync"))))["id0"] == "2026-10-12-Sync"


@pytest.fixture
def vault(ctx, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    st = ctx.settings
    st.obsidian_vault_path = str(root)
    st.obsidian_subfolder = "meetings"
    st.obsidian_people_notes = False
    st.obsidian_daily_notes = False
    return root


def _meeting(ctx, name: str, hour: int) -> Session:
    session = Session(
        name=name,
        created_at=datetime(2026, 10, 12, hour),
        summary="s",
        summary_data=SummaryData(action_items=[ActionItem(text=f"Task of {name}")]),
    )
    ctx.repo.save(session)
    return ctx.sessions.get_session(session.id)


def test_two_meetings_differing_in_case_get_two_notes(ctx, vault):
    first, second = _meeting(ctx, "Sync", 9), _meeting(ctx, "sync", 11)
    a = export_session(ctx, first, str(vault))
    b = export_session(ctx, second, str(vault))
    assert a.name == "2026-10-12-Sync.md" and b.name == "2026-10-12-sync (2).md"
    assert "Task of Sync" in a.read_text(encoding="utf-8")
    assert "Task of sync" in b.read_text(encoding="utf-8")
    assert vault_sync.note_path(ctx, second, str(vault)) == b
    # A tick in the second note comes back to the second meeting.
    b.write_text(
        b.read_text(encoding="utf-8").replace("- [ ] Task of sync", "- [x] Task of sync"),
        encoding="utf-8",
    )
    t = datetime.now().timestamp() + 5
    os.utime(b, (t, t))
    assert vault_sync.sync_vault(ctx) >= 1
    assert ctx.sessions.get_session(second.id).summary_data.action_items[0].done is True
    assert ctx.sessions.get_session(first.id).summary_data.action_items[0].done is False


def test_a_note_written_under_the_plain_name_keeps_it(ctx, vault):
    _meeting(ctx, "Sync", 9)
    later = _meeting(ctx, "sync", 11)
    plain = vault / "meetings" / "2026-10-12-sync.md"
    ctx.repo.put_vault_note(later.id, str(plain), b"", {}, "")  # written before this rule
    assert vault_sync.note_file_stem(ctx, later) == "2026-10-12-sync"


def test_a_lone_meeting_keeps_its_plain_name(ctx, vault):
    s = _meeting(ctx, "Sync", 9)
    assert vault_sync.note_file_stem(ctx, s) == "2026-10-12-Sync"


# ---- the Windows branches -------------------------------------------------------------------


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")


def test_owner_name_on_windows(windows, monkeypatch):
    from mnemosyne.services import team_host

    monkeypatch.setattr(team_host, "_windows_display_name", lambda: "Ada Lovelace")
    assert team_host.owner_name() == "Ada Lovelace"
    monkeypatch.setattr(team_host, "_windows_display_name", lambda: "")
    monkeypatch.setattr(team_host, "login_name", lambda: "ada")
    assert team_host.owner_name() == "ada"


def test_tailscale_found_where_its_installer_puts_it(windows, monkeypatch, tmp_path):
    from mnemosyne.services import team_host

    exe = tmp_path / "tailscale.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(team_host.shutil, "which", lambda name: None)
    monkeypatch.setattr(team_host, "_TAILSCALE_WINDOWS", exe)
    assert team_host.tailscale_binary() == str(exe)
    monkeypatch.setattr(team_host, "_TAILSCALE_WINDOWS", tmp_path / "missing.exe")
    assert team_host.tailscale_binary() is None


def test_scratch_folder_on_windows(windows, monkeypatch, tmp_path):
    from mnemosyne.storage import crypto

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(crypto.tempfile, "gettempdir", lambda: str(tmp_path))
    assert crypto._scratch_root() == tmp_path / "mnemosyne"


def test_built_in_model_builds_for_windows(windows, monkeypatch, tmp_path):
    from mnemosyne.services import local_llm

    monkeypatch.setattr(local_llm.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(local_llm, "has_vulkan", lambda: True)
    assert local_llm.server_choice() == "win-vulkan"
    monkeypatch.setattr(local_llm, "has_vulkan", lambda: False)
    assert local_llm.server_choice() == "win-cpu"
    for key in ("win-vulkan", "win-cpu"):
        item = local_llm.SERVERS[key]
        assert item.url.endswith("-x64.zip") and len(item.sha256) == 64
        assert local_llm.LLAMA_BUILD in item.url
    monkeypatch.setattr(local_llm.platform, "machine", lambda: "ARM64")
    with pytest.raises(RuntimeError, match="x64"):
        local_llm.server_choice()

    llm = local_llm.LocalLLM(tmp_path)
    assert llm.server_binary().name == "llama-server.exe"
    archive = tmp_path / "llama.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("llama-server.exe", b"MZ")
        z.writestr("build/bin/ggml-vulkan.dll", b"dll")
        z.writestr("../escape.dll", b"no")
    archive.write_bytes(buf.getvalue())
    llm._unpack(archive)
    names = sorted(p.name for p in llm.server_dir().iterdir())
    assert names == ["escape.dll", "ggml-vulkan.dll", "llama-server.exe"]
    assert not (tmp_path / "server" / "escape.dll").exists()


def test_ram_from_psutil(monkeypatch):
    from mnemosyne.services import local_llm

    monkeypatch.setattr(sys, "platform", "linux")
    fake = SimpleNamespace(virtual_memory=lambda: SimpleNamespace(total=16 * 1024**3))
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert local_llm.ram_gb() == 16


def test_cloudflared_for_windows(monkeypatch):
    from mnemosyne.services import tunnel

    monkeypatch.setattr(tunnel.platform, "system", lambda: "Windows")
    monkeypatch.setattr(tunnel.platform, "machine", lambda: "AMD64")
    item = tunnel.cloudflared_download()
    assert item is tunnel.CLOUDFLARED_WINDOWS
    assert item.url.endswith("cloudflared-windows-amd64.exe") and len(item.sha256) == 64
    monkeypatch.setattr(tunnel.platform, "machine", lambda: "ARM64")
    assert tunnel.cloudflared_download() is None


def test_desktop_calendar_is_outlook_on_windows(windows):
    from mnemosyne.services.calendar_service import calendar_source, desktop_supported

    assert desktop_supported() is True  # classic Outlook (services/outlook_calendar.py)
    settings = SimpleNamespace(calendar_source="desktop", calendar_desktop_calendars="")
    assert calendar_source(settings) == "desktop:"


def test_phonon_and_voices_install_on_windows_x64(windows, client, monkeypatch, tmp_path):
    """Windows x64: the Windows pins (CPU torch from PyTorch's index, as Linux; CUDA with an
    NVIDIA driver for the voices) and the venv's Scripts folder."""
    from mnemosyne.services import phonon_install, tts_install
    from mnemosyne.synthesis.workers import python_of
    from mnemosyne.transcription.transcribers import phonon

    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setattr(tts_install, "uv_binary", lambda: "uv.exe")
    assert phonon_install.supported() is True
    assert phonon_install.requirements() == phonon_install.WINDOWS_REQUIREMENTS
    home = tmp_path / "phonon"
    assert phonon.managed_program(home) == home / "venv" / "Scripts" / "phonon.exe"
    assert phonon.venv_program(home / "venv", "python").name == "python.exe"

    assert tts_install.supported() is True
    assert python_of(tmp_path) == tmp_path / "venv" / "Scripts" / "python.exe"
    for spec in tts_install.ENGINES.values():
        monkeypatch.setattr(tts_install, "has_nvidia", lambda: False)
        assert tts_install.platform(spec) == "windows"
        monkeypatch.setattr(tts_install, "has_nvidia", lambda: True)
        assert tts_install.platform(spec) == "windows-cuda"
        for plat in ("windows", "windows-cuda"):
            assert spec.requirements(plat).is_file()
            assert tts_install.TORCH_INDEX[plat].startswith("https://download.pytorch.org/whl/")

    engine = client.get("/api/voices/engine").json()
    assert engine["supported"] is True and engine["installable"] is True


def test_phonon_and_voices_not_on_windows_on_arm(windows, client, monkeypatch, tmp_path):
    """Their pins are win_amd64 wheels: nothing to install on an Arm PC."""
    import asyncio

    from mnemosyne.services import phonon_install, tts_install

    monkeypatch.setattr("platform.machine", lambda: "ARM64")
    assert phonon_install.supported() is False
    assert phonon_install.installed(tmp_path) is False
    with pytest.raises(RuntimeError, match="64-bit Intel or AMD"):
        asyncio.run(phonon_install.install(tmp_path, lambda m, f: None, uv="uv"))
    spec = next(iter(tts_install.ENGINES.values()))
    assert tts_install.installed(spec, tmp_path) is False
    with pytest.raises(RuntimeError, match="64-bit Intel or AMD"):
        asyncio.run(tts_install.install(spec, tmp_path, lambda m, f: None, True, uv="uv"))

    assert client.post("/api/system/phonon").status_code == 409
    engine = client.get("/api/voices/engine").json()
    assert engine["supported"] is False and engine["installable"] is False
    body = {"engine": spec.name, "accept_license": True}
    assert client.post("/api/voices/engine", json=body).status_code == 409


def test_nemotron_on_windows_under_the_linux_conditions(windows, monkeypatch, settings):
    """No Windows short-circuit: NeMo importable and CUDA working pick Nemotron, as on Linux."""
    import importlib.util
    import types

    from mnemosyne.transcription import registry

    cuda = {"ok": True}
    torch = types.SimpleNamespace(cuda=types.SimpleNamespace(is_available=lambda: cuda["ok"]))
    monkeypatch.setitem(sys.modules, "torch", torch)
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: object() if name == "nemo" else real(name, *a)
    )
    assert registry.nemotron_available() is True
    assert registry.resolve_diarizer(settings) == "nemotron"
    assert registry.resolve_live_diarizer(settings) == "streaming"

    cuda["ok"] = False  # no NVIDIA GPU: never Nemotron
    assert registry.nemotron_available() is False
    assert registry.resolve_diarizer(settings) != "nemotron"
    assert registry.resolve_live_diarizer(settings) == "clustering"


def test_nemotron_needs_nemo_on_windows(windows, monkeypatch):
    import importlib.util

    from mnemosyne.transcription import registry

    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "nemo" else real(name, *a)
    )
    assert registry.nemotron_available() is False


def test_phonon_is_looked_for_on_windows(windows, monkeypatch, settings):
    """No Windows short-circuit: an installed `phonon` is picked for English, as elsewhere."""
    from mnemosyne.transcription import registry
    from mnemosyne.transcription.transcribers import phonon

    found = {"path": "C:/phonon/Scripts/phonon.exe"}
    monkeypatch.setattr(phonon, "find_phonon", lambda command, home: found["path"])
    settings.language = "en"
    assert registry.phonon_available(settings) is True
    assert registry.resolve_transcriber(settings) == "phonon"
    found["path"] = None
    assert registry.phonon_available(settings) is False
    assert registry.resolve_transcriber(settings) != "phonon"


def test_database_encryption_unavailable_without_sqlcipher(windows, client, monkeypatch):
    import importlib.util

    from mnemosyne.services import encryption

    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a: None if name == "sqlcipher3" else real(name, *a),
    )
    status = client.get("/api/encryption").json()
    assert status["available"] is False
    assert status["unavailable"] == encryption.NO_SQLCIPHER_WINDOWS
    r = client.post("/api/encryption/enable")
    assert r.status_code == 400 and "Windows" in r.json()["detail"]


def test_encryption_available_where_sqlcipher_is(client):
    status = client.get("/api/encryption").json()
    assert status["available"] is True and status["unavailable"] == ""


def _sidecar(monkeypatch, path, report):
    from mnemosyne.audio import sidecar

    monkeypatch.setattr(sidecar, "sidecar", lambda: path)
    monkeypatch.setattr(sidecar, "doctor", lambda: report)


def test_capture_problems_on_windows(windows, monkeypatch):
    from mnemosyne.api.routes import system

    _sidecar(monkeypatch, None, None)
    assert system._capture() == (False, system.WINDOWS_CAPTURE_PROBLEM)
    _sidecar(monkeypatch, "C:/x/mnemosyne-capture.exe", None)
    assert system._capture() == (False, system.WINDOWS_HELPER_SILENT)
    report = {"real_capture": True, "mic_authorization": "denied"}
    _sidecar(monkeypatch, "C:/x/mnemosyne-capture.exe", report)
    ok, problem = system._capture()
    assert ok is False and "Let desktop apps access your microphone" in problem
    assert "PipeWire" not in problem
    _sidecar(monkeypatch, "C:/x/mnemosyne-capture.exe", {**report, "mic_authorization": "unknown"})
    assert system._capture() == (True, None)


def test_windows_version_and_install_kind(windows, monkeypatch):
    from mnemosyne.api.routes import system
    from mnemosyne.services import diagnostics

    monkeypatch.setattr(
        diagnostics.platform, "win32_ver", lambda: ("10", "10.0.22631", "SP0", "Multiprocessor")
    )
    monkeypatch.setattr(diagnostics.platform, "machine", lambda: "AMD64")
    text = diagnostics.windows_version()
    assert text.startswith("Windows 11") and "build 22631" in text
    assert system.platform_name() == text
    monkeypatch.setattr(diagnostics.platform, "win32_ver", lambda: ("10", "10.0.19045", "", ""))
    assert diagnostics.windows_version().startswith("Windows 10")

    monkeypatch.setenv("MNEMOSYNE_INSTALL_KIND", "nsis")
    assert diagnostics.install_kind() == "Windows installer (nsis)"
    monkeypatch.delenv("MNEMOSYNE_INSTALL_KIND")
    assert diagnostics.install_kind() in ("source checkout", "Windows app")


def test_diagnostics_on_windows_name_the_venv_and_no_pipewire(windows, client, monkeypatch):
    from mnemosyne.services import diagnostics

    monkeypatch.setattr(diagnostics, "windows_version", lambda: "Windows 11 23H2 (build 22631)")
    monkeypatch.setattr(
        diagnostics, "_capture_helper", lambda: ["capture helper: C:/x/mnemosyne-capture.exe"]
    )
    monkeypatch.setattr(diagnostics, "_video_encoders", lambda choice: "video encoders: software")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)  # no _winapi off Windows
    text = client.get("/api/system/diagnostics").json()["text"]
    assert "os Windows 11 23H2 (build 22631)" in text
    assert f"({len(sys.prefix)} characters)" in text
    assert "capture helper: C:/x/mnemosyne-capture.exe" in text
    assert "pw-record" not in text and "kernel" not in text
    assert "video encoders: software" in text


# ---- text files and their encoding ----------------------------------------------------------


def test_count_text_opens_without_an_encoding():
    """Reported, not enforced: the backend runs with PYTHONUTF8=1 (the desktop shell and CI set
    it), which makes UTF-8 the default for every open() without an encoding. This only keeps
    the number in view (run with -s to see it)."""
    import re

    root = Path(__file__).resolve().parents[1] / "mnemosyne"
    pattern = re.compile(r"\b(?:open|read_text|write_text)\(([^)]*)\)")
    bare = 0
    for path in root.rglob("*.py"):
        for args in pattern.findall(path.read_text(encoding="utf-8")):
            if "encoding" in args or re.search(r"['\"][rwax+]*b[rwax+]*['\"]", args):
                continue
            bare += 1
    print(f"open/read_text/write_text calls without an encoding: {bare}")
    assert bare >= 0
