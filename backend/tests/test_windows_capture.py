"""Recording on Windows (docs/plans/2026-12-16-windows.md §5.3, §5.4, §7.3): the capture sidecar
on every OS but Linux, Windows' app names for auto-record, the words for what is not there, and
the screen recorder's ddagrab sources and encoder choice.

All of it runs on any OS: `sys.platform` is monkeypatched, and nothing is spawned (the sidecar's
and ffmpeg's answers are stand-ins), so nothing records the real screen or plays audio.
"""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemosyne.audio import capture, echo_cancel, levels, noise_suppression, sidecar
from mnemosyne.audio.capture import AudioDevice
from mnemosyne.audio.streams import capture_apps
from mnemosyne.screen import EXIT_UNSUPPORTED, media, win_windows
from mnemosyne.screen import __main__ as screen_main
from mnemosyne.screen.win_windows import Window
from mnemosyne.services import recovery

MIC = AudioDevice(
    id=3,
    name="{0.0.1.00000000}.{6b1c-mic}",
    description="Microphone (Realtek)",
    media_class="Audio/Source",
)
SYSTEM = AudioDevice(id=1, name="system", description="System", media_class="Audio/Sink")


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """A pretend Windows whose sidecar is a file that is never run (its answers are faked)."""
    binary = tmp_path / "mnemosyne-capture.exe"
    binary.write_bytes(b"")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("MNEMOSYNE_CAPTURE_FAKE", raising=False)
    monkeypatch.setenv("MNEMOSYNE_CAPTURE_BIN", str(binary))
    monkeypatch.setattr(sidecar, "_data_dir", None)
    monkeypatch.setattr(sidecar, "_voice_processing", False)
    monkeypatch.setattr(sidecar, "_vp_checked", {})
    return binary


# ---- the capture sidecar ------------------------------------------------------------------


def test_devices_come_from_the_sidecar_on_windows(windows, monkeypatch):
    calls = []
    listed = [
        {"id": 3, "name": MIC.name, "description": MIC.description, "media_class": "Audio/Source"}
    ]

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(listed), "")

    monkeypatch.setattr(sidecar.subprocess, "run", run)
    assert [d.name for d in capture.list_devices()] == [MIC.name]
    assert calls == [[str(windows), "devices"]]


def test_the_record_command_is_the_sidecars(windows):
    cmd = capture.build_record_command(MIC, Path("C:/r/a.wav"), 48000, 1, "s16")
    assert cmd[:4] == [str(windows), "record", "--target", MIC.name]
    assert "--voice-processing" not in cmd and cmd[-1] == str(Path("C:/r/a.wav"))


def test_the_binary_name_has_its_extension_on_windows(monkeypatch):
    import importlib

    monkeypatch.setattr(sys, "platform", "win32")
    try:
        assert importlib.reload(sidecar).BIN_NAME == "mnemosyne-capture.exe"
    finally:
        monkeypatch.setattr(sys, "platform", "linux")
        importlib.reload(sidecar)


@pytest.mark.anyio
async def test_the_self_test_plays_nothing_on_windows(windows, monkeypatch):
    async def never(*a, **kw):
        raise AssertionError("nothing is started for the self-test on Windows")

    monkeypatch.setattr(levels.asyncio, "create_subprocess_exec", never)
    result = await levels.self_test(SYSTEM)
    assert not result.passed and "no test sound on Windows" in result.message
    assert levels.linked_sources("x") == []


# ---- stopping recorders ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_recorder_is_ended_through_procs_stop(monkeypatch):
    stopped = []

    async def stop(proc, grace=5.0, group=False):
        stopped.append((proc, grace))
        return 0

    monkeypatch.setattr(capture.procs, "stop", stop)
    real = SimpleNamespace(pid=4321, returncode=None)
    await capture.end_process(real, grace=3)
    assert stopped == [(real, 3)]
    browser = capture.BrowserProcess()  # no pid: told to end, never signalled
    await capture.end_process(browser)
    assert browser.returncode == 0 and len(stopped) == 1


def test_recovery_knows_the_sidecar_by_its_exe_name():
    assert recovery._program("C:\\Program Files\\Mnemosyne\\mnemosyne-capture.exe") in (
        "mnemosyne-capture",  # Windows: the backslashes are separators
        "C:\\Program Files\\Mnemosyne\\mnemosyne-capture",  # elsewhere they are not
    )
    assert recovery._program("mnemosyne-capture.EXE") == "mnemosyne-capture"
    assert recovery._program("/usr/bin/pw-record") == "pw-record"


# ---- auto-record: Windows executables -------------------------------------------------------

WIN_PROCS = [
    {"pid": 101, "bundle_id": "Zoom.exe", "name": "Zoom Meetings"},
    {"pid": 102, "bundle_id": "ms-teams.exe", "name": "Microsoft Teams"},
    {"pid": 103, "bundle_id": "msedge.exe", "name": "Microsoft Edge"},
    {"pid": 104, "bundle_id": "chrome.exe", "name": ""},
    {"pid": 105, "bundle_id": "chrome.exe", "name": "Google Chrome"},  # another tab: once
    {"pid": 106, "bundle_id": "mnemosyne-capture.exe", "name": ""},  # our recorder
    {"pid": 107, "bundle_id": "svchost.exe", "name": "Host Process for Windows Services"},
    {"pid": 108, "bundle_id": "msedgewebview2.exe", "name": "WebView2"},
    {"pid": 109, "bundle_id": "Recorder.exe", "name": ""},  # unknown: its file name
    {"pid": 110, "bundle_id": "Teams.exe", "name": "Teams"},  # classic Teams: same app
    {"pid": 111, "bundle_id": "firefox.exe", "name": "Firefox"},
]


def test_windows_apps_are_named_by_their_executable():
    apps = capture_apps(processes=WIN_PROCS)
    assert [(a.app, a.binary, a.node_id) for a in apps] == [
        ("Zoom", "Zoom Meetings", 101),
        ("Teams", "Microsoft Teams", 102),
        ("Edge", "Microsoft Edge", 103),
        ("Chrome", "chrome.exe", 104),
        ("Browser call", "WebView2", 108),
        ("Recorder", "Recorder.exe", 109),
        ("Firefox", "Firefox", 111),
    ]
    ignored = {"zoom", "teams", "edge", "chrome", "browser call", "recorder.exe", "firefox"}
    assert capture_apps(ignore=ignored, processes=WIN_PROCS) == []


def test_on_windows_capture_apps_asks_the_sidecar(windows, monkeypatch):
    monkeypatch.setattr(sidecar, "capture_processes", lambda timeout=5: WIN_PROCS[:2])
    assert [a.app for a in capture_apps()] == ["Zoom", "Teams"]


# ---- echo cancellation: Windows' Voice Capture DSP in the sidecar; no noise suppression -------


def _doctor(monkeypatch, available: bool, error: str | None = None) -> list:
    """The sidecar's `doctor` answer about the Voice Capture DSP (never run here)."""
    calls = []
    report = {"real_capture": True, "voice_processing": available}
    if not available:
        report["voice_processing_error"] = error
    monkeypatch.setattr(sidecar, "doctor", lambda: calls.append(1) or dict(report))
    return calls


def test_voice_processing_goes_on_windows_microphones_only(windows, monkeypatch):
    sidecar.set_voice_processing(True)
    cmd = capture.build_record_command(MIC, Path("C:/r/a.wav"), 48000, 1, "s16")
    assert cmd[1:5] == ["record", "--target", MIC.name, "--voice-processing"]
    assert "--voice-processing" not in capture.build_record_command(
        SYSTEM, Path("C:/r/s.wav"), 48000, 1, "s16"
    )
    # Level meters and the self-test measure the plain microphone.
    assert "--voice-processing" not in sidecar.build_record_command(
        MIC, Path("C:/t.wav"), 48000, 1, log=False
    )
    monkeypatch.setenv("MNEMOSYNE_CAPTURE_FAKE", "tone")  # the sidecar refuses it with --fake
    assert "--voice-processing" not in capture.build_record_command(
        MIC, Path("C:/r/a.wav"), 48000, 1, "s16"
    )


@pytest.mark.anyio
async def test_echo_cancellation_on_windows_is_the_voice_capture_dsp(windows, monkeypatch):
    calls = _doctor(monkeypatch, available=True)
    m = echo_cancel.EchoCancelManager(pw_cli="/nonexistent/pw-cli")  # never run on Windows
    assert m.supported() == (True, None)
    assert m.supported() == (True, None) and len(calls) == 1  # asked once per sidecar file
    assert not m.active and not (await m.status()).active
    # The mic and the noise suppressor are PipeWire's choices: ignored.
    st = await m.start("{0.0.1.00000000}.{other}", denoise=object())
    assert st.supported and st.active and st.reason is None
    assert st.source_node_id is None and st.mic is None and st.denoise is None
    assert m.active and sidecar.voice_processing() and (await m.status()).active
    cmd = capture.build_record_command(MIC, Path("C:/r/a.wav"), 48000, 1, "s16")
    assert "--voice-processing" in cmd
    await m.stop()
    assert not m.active and not sidecar.voice_processing()
    assert "--voice-processing" not in capture.build_record_command(
        MIC, Path("C:/r/a.wav"), 48000, 1, "s16"
    )


@pytest.mark.anyio
async def test_without_the_dsp_windows_says_headphones(windows, monkeypatch, caplog):
    caplog.set_level("INFO", logger=sidecar.__name__)
    _doctor(monkeypatch, available=False, error="CoCreateInstance: Class not registered")
    m = echo_cancel.EchoCancelManager()
    ok, reason = m.supported()
    assert not ok and "Voice Capture DSP" in reason and "headphones" in reason
    assert "PipeWire" not in reason and "pw-cli" not in reason and "Mac" not in reason
    assert "Class not registered" in caplog.text  # the sidecar's words go to the log
    st = await m.start()
    assert not st.active and st.reason == reason
    assert not (await m.status()).active and not m.active and not sidecar.voice_processing()
    await m.stop()


def test_noise_suppression_is_not_on_windows(windows):
    ok, reason = noise_suppression.supported()
    assert not ok and "Windows" in reason and "PipeWire" not in reason
    assert "echo cancellation" in reason


# ---- the screen recorder: ddagrab and the encoders ------------------------------------------


def test_one_display_is_downloaded_from_the_gpu_and_scaled():
    cmd = media.windows_source([1], 1920, 1080, 10, cursor=True)
    assert cmd[:4] == ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    assert cmd[cmd.index("-i") - 2 : cmd.index("-i") + 2] == [
        "-f",
        "lavfi",
        "-i",
        "ddagrab=output_idx=1:framerate=10:draw_mouse=1",
    ]
    vf = cmd[cmd.index("-vf") + 1]
    assert vf.startswith("hwdownload,format=bgra,scale=1920:1080")
    assert vf.endswith("format=yuv420p")
    assert cmd[-5:] == ["-r", "10", "-f", "rawvideo", "pipe:1"]


def test_all_displays_are_stacked_side_by_side():
    cmd = media.windows_source([0, 1, 2], 3840, 720, 5, cursor=False)
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == [f"ddagrab=output_idx={n}:framerate=5:draw_mouse=0" for n in range(3)]
    graph = cmd[cmd.index("-filter_complex") + 1]
    for n in range(3):
        assert f"[{n}:v]hwdownload,format=bgra,scale=-2:1080[s{n}];" in graph
    assert "[s0][s1][s2]hstack=inputs=3," in graph and "-vf" not in cmd


def test_the_frame_fits_the_displays():
    one = [media.Screen(0, 2560, 1440)]
    assert media.windows_frame(one, 1920) == (1920, 1080)
    assert media.windows_frame(one, 4000) == (2560, 1440)
    two = [media.Screen(0, 1920, 1080), media.Screen(1, 1280, 1024)]
    w, h = media.windows_frame(two, 3840)
    assert (w, h) == (1920 + 1350, 1080) and w % 2 == 0
    assert media.Screen(1, 1280, 1024).name == "Display 2 (1280x1024)"


def test_displays_are_found_by_trying_their_index(monkeypatch):
    sizes = ["1920x1080", "2560x1440"]
    seen = []

    def run(cmd, **kw):
        idx = int(cmd[cmd.index("-i") + 1].split("output_idx=")[1].split(":")[0])
        seen.append(idx)
        if idx < len(sizes):
            log = f"  Stream #0:0: Video: d3d11, bgra(pc), {sizes[idx]}, q=2-31, 1 fps\n"
            return subprocess.CompletedProcess(cmd, 0, "", log)
        return subprocess.CompletedProcess(cmd, 1, "", "Failed to find output 2\n")

    monkeypatch.setattr(media.subprocess, "run", run)
    screens = media.windows_screens()
    assert [(s.index, s.w, s.h) for s in screens] == [(0, 1920, 1080), (1, 2560, 1440)]
    assert seen == [0, 1, 2]
    assert media.parse_stream_size("Input #0, lavfi\nno video here") is None


def test_windows_tries_nvenc_quick_sync_amf_then_software(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert media.encoder_candidates("auto") == ["nvenc", "qsv", "amf", "software"]
    assert media.encoder_candidates("nvenc") == ["nvenc", "software"]
    assert media.encoder_candidates("software") == ["software"]
    assert media.vaapi_device() is None
    have = frozenset({"h264_nvenc", "h264_qsv", "h264_amf", "libx264"})
    monkeypatch.setattr(media, "ffmpeg_encoders", lambda: have)
    works = {"nvenc": False, "qsv": True, "amf": True}  # an Intel laptop without NVIDIA
    monkeypatch.setattr(media, "hardware_works", lambda e: works[e])
    assert media.encoder_order("auto") == ["qsv", "amf", "software"]
    monkeypatch.setattr(media, "ffmpeg_encoders", lambda: frozenset({"libx264"}))
    assert media.encoder_order("auto") == ["software"]


def test_linux_still_asks_the_nvidia_driver_first(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(media, "vaapi_device", lambda: None)
    monkeypatch.setattr(media.os.path, "exists", lambda p: False)
    assert media.encoder_candidates("auto") == ["software"]  # no /proc/driver/nvidia
    monkeypatch.setattr(media.os.path, "exists", lambda p: p == "/proc/driver/nvidia")
    assert media.encoder_candidates("auto") == ["nvenc", "software"]


def test_quick_sync_and_amf_write_the_same_fragmented_mp4():
    for name, codec in (("qsv", "h264_qsv"), ("amf", "h264_amf")):
        cmd = media.encoder_command(name, 1920, 1080, 10, "balanced", "out.mp4")
        assert cmd[cmd.index("-c:v") + 1] == codec
        assert "+frag_keyframe+empty_moov+default_base_moof" in cmd and cmd[-1] == "out.mp4"
    qsv = media.encoder_command("qsv", 1920, 1080, 10, "sharp", "o.mp4")
    assert qsv[qsv.index("-global_quality") + 1] == str(media.QUALITY_CQ["sharp"])


def _args(**kw):
    base = {"kind": "monitor", "display": [], "cursor": True}
    return SimpleNamespace(**{**base, **kw})


def _events():
    emitted = []
    return emitted, SimpleNamespace(emit=lambda ev, **f: emitted.append({"ev": ev, **f}))


def test_the_chosen_display_is_recorded(monkeypatch):
    screens = [media.Screen(0, 1920, 1080), media.Screen(1, 2560, 1440)]
    monkeypatch.setattr(screen_main, "windows_screens", lambda: screens)
    _, events = _events()
    source, w, h, extra = screen_main._record_windows(_args(display=["1"]), events, 1920, 10)
    assert "ddagrab=output_idx=1:framerate=10:draw_mouse=1" in source
    assert (w, h) == (1920, 1080) and extra["displays"] == [1]
    assert extra["label"] == "Display 2 (2560x1440)"
    source, w, h, extra = screen_main._record_windows(_args(kind="all"), events, 3840, 10)
    assert extra["displays"] == [0, 1] and extra["label"] == "2 monitors"
    monkeypatch.setattr(screen_main, "windows_screens", lambda: [])
    emitted, events = _events()
    assert screen_main._record_windows(_args(), events, 1920, 10) == EXIT_UNSUPPORTED
    assert emitted[0]["why"] == "unsupported"


def test_the_doctor_offers_monitors_and_a_window_with_gfxcapture(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(screen_main.shutil, "which", lambda name: "C:/ffmpeg/ffmpeg.exe")
    monkeypatch.setattr(screen_main, "encoder_order", lambda choice: ["qsv", "software"])
    monkeypatch.setattr(screen_main, "has_gfxcapture", lambda: True)
    report = screen_main.doctor()
    assert report["kinds"] == ["window", "monitor", "all_monitors"]
    assert report["encoders"] == ["qsv", "software"] and report["playback_h264"] is True
    assert "window_unavailable" not in report
    monkeypatch.setattr(screen_main, "has_gfxcapture", lambda: False)  # an ffmpeg before 8.1
    report = screen_main.doctor()
    assert (
        report["kinds"] == ["monitor", "all_monitors"]
        and "gfxcapture" in report["window_unavailable"]
    )


def test_pick_lists_the_displays_on_windows(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(screen_main, "windows_screens", lambda: [media.Screen(0, 1920, 1080)])
    assert screen_main.main(["pick", "--list"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["streams"] == [{"display_id": 0, "name": "Display 1 (1920x1080)"}]


# ---- one window: gfxcapture --------------------------------------------------------------------

ZOOM = Window(hwnd=0x1A2B, title="Zoom Meeting", exe="Zoom.exe", pid=40, w=1600, h=900)
EDGE = Window(hwnd=0x3C4D, title="Plan - Edge", exe="msedge.exe", pid=41, w=2560, h=1400)
OURS = Window(hwnd=0x5E6F, title="Mnemosyne", exe="Mnemosyne.exe", pid=7, w=1200, h=800)


def test_gfxcapture_records_one_window_by_its_handle():
    cmd = win_windows.gfxcapture_source(0x1A2B, 1600, 900, 10, cursor=False)
    assert cmd[:4] == ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert graph == (
        "gfxcapture=hwnd=6699:max_framerate=10:capture_cursor=0"
        ":width=1600:height=900:resize_mode=scale_aspect"
        ",hwdownload,format=bgra,format=yuv420p"
    )
    assert cmd[-5:] == ["-r", "10", "-f", "rawvideo", "pipe:1"] and "-i" not in cmd


def test_the_window_frame_is_its_size_scaled_and_even():
    assert win_windows.window_frame(ZOOM, 1920) == (1600, 900)
    assert win_windows.window_frame(EDGE, 1920) == (1920, 1050)
    odd = Window(hwnd=1, title="x", w=1001, h=577)
    assert win_windows.window_frame(odd, 1920) == (1000, 576)
    assert win_windows.window_frame(Window(hwnd=1, title="x"), 1280) == (1280, 720)


def test_only_real_application_windows_are_listed():
    base = {"visible": True, "title": "Zoom", "tool": False, "owned": False, "cloaked": False}
    assert win_windows.keep(**base)
    assert not win_windows.keep(**{**base, "visible": False})
    assert not win_windows.keep(**{**base, "title": "  "})
    assert not win_windows.keep(**{**base, "tool": True})
    assert not win_windows.keep(**{**base, "owned": True})
    assert not win_windows.keep(**{**base, "cloaked": True})
    assert not win_windows.keep(**base, cls="Progman")
    if sys.platform != "win32":
        assert win_windows.list_windows() == []  # nothing to ask off Windows


def test_the_window_is_chosen_by_handle_then_executable_then_topmost():
    order = [OURS, EDGE, ZOOM]  # Z-order: Mnemosyne in front (the Record button was pressed)
    pick = win_windows.choose
    assert pick(order, hwnd=ZOOM.hwnd, skip_pids={7}) is ZOOM
    assert pick(order, hwnd=999, skip_pids={7}) is None  # closed since the list
    assert pick(order, hwnd=999, any_window=True, skip_pids={7}) is EDGE
    other_zoom = Window(hwnd=9, title="Zoom Workplace", exe="Zoom.exe", pid=40)
    two = [OURS, other_zoom, EDGE, ZOOM]
    assert pick(two, exe="zoom.exe", title="Zoom Meeting", skip_pids={7}) is ZOOM
    assert pick(two, exe="Zoom.exe", title="Gone", skip_pids={7}) is other_zoom
    assert pick(order, exe="Teams.exe", skip_pids={7}) is None
    assert pick(order, exe="Teams.exe", any_window=True, skip_pids={7}) is EDGE
    assert pick(order, skip_pids={7}) is EDGE  # never Mnemosyne's own window unasked
    hidden = Window(hwnd=2, title="Min", exe="a.exe", pid=50, minimized=True)
    assert pick([hidden, ZOOM], skip_pids=set()) is ZOOM
    assert pick([OURS], skip_pids={7}) is None


def test_gfxcapture_is_found_in_the_filter_list(monkeypatch):
    listing = (
        "Filters:\n  T.. = Timeline support\n ---\n"
        " ... ddagrab           |->V       Grab Windows Desktop images.\n"
        " ... gfxcapture        |->V       Capture graphics/screen content as a video source\n"
    )
    monkeypatch.setattr(
        win_windows.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, listing, ""),
    )
    assert win_windows.has_gfxcapture()
    old = listing.replace("gfxcapture", "gfxcapturex")
    monkeypatch.setattr(
        win_windows.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, old, ""),
    )
    assert not win_windows.has_gfxcapture()


def _window_args(**kw):
    base = {"window": "", "window_exe": "", "window_title": "", "any_window": False}
    return _args(kind="window", **{**base, **kw})


def test_one_window_is_recorded_on_windows(monkeypatch):
    monkeypatch.setattr(screen_main, "has_gfxcapture", lambda: True)
    monkeypatch.setattr(screen_main, "list_windows", lambda: [OURS, EDGE, ZOOM])
    monkeypatch.setattr(win_windows, "own_pids", lambda: {7})
    _, events = _events()
    source, w, h, extra = screen_main._record_windows(
        _window_args(window=str(ZOOM.hwnd)), events, 1920, 10
    )
    assert f"gfxcapture=hwnd={ZOOM.hwnd}:max_framerate=10:capture_cursor=1" in " ".join(source)
    assert (w, h) == (1600, 900)
    assert extra == {
        "label": "Zoom Meeting",
        "window": {"exe": "Zoom.exe", "title": "Zoom Meeting"},
        "restore_token": "",
    }
    # Remembered: found again by its executable and title; with nothing chosen, the topmost
    # window that is not Mnemosyne's.
    _, _, _, extra = screen_main._record_windows(
        _window_args(window_exe="Zoom.exe", window_title="Zoom Meeting"), events, 1920, 10
    )
    assert extra["label"] == "Zoom Meeting"
    _, _, _, extra = screen_main._record_windows(_window_args(), events, 1920, 10)
    assert extra["label"] == "Plan - Edge"


def test_a_missing_window_or_gfxcapture_is_said_plainly(monkeypatch):
    monkeypatch.setattr(screen_main, "list_windows", lambda: [ZOOM])
    monkeypatch.setattr(win_windows, "own_pids", lambda: set())
    monkeypatch.setattr(screen_main, "has_gfxcapture", lambda: False)
    emitted, events = _events()
    assert screen_main._record_windows(_window_args(), events, 1920, 10) == EXIT_UNSUPPORTED
    assert emitted[-1]["why"] == "unsupported" and "gfxcapture" in emitted[-1]["message"]
    monkeypatch.setattr(screen_main, "has_gfxcapture", lambda: True)
    assert screen_main._record_windows(_window_args(window="77"), events, 1920, 10) == 2
    assert emitted[-1]["why"] == "window_closed"
    assert screen_main._record_windows(_window_args(window_exe="Teams.exe"), events, 1920, 10) == 2
    assert emitted[-1]["why"] == "not_remembered"
    _, _, _, extra = screen_main._record_windows(
        _window_args(window_exe="Teams.exe", any_window=True), events, 1920, 10
    )
    assert extra["label"] == "Zoom Meeting"
    monkeypatch.setattr(screen_main, "list_windows", lambda: [])
    assert screen_main._record_windows(_window_args(), events, 1920, 10) == 2
    assert emitted[-1]["why"] == "unsupported"


def test_pick_lists_the_windows_on_windows(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(screen_main, "list_windows", lambda: [ZOOM])
    assert screen_main.main(["pick", "--list", "--kind", "window"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["kind"] == "window" and out["streams"] == [
        {
            "display_id": ZOOM.hwnd,
            "node_id": ZOOM.hwnd,
            "x": 0,
            "y": 0,
            "w": 1600,
            "h": 900,
            "name": "Zoom Meeting",
            "source_type": "window",
            "exe": "Zoom.exe",
            "pid": 40,
            "minimized": False,
        }
    ]
    monkeypatch.setattr(screen_main, "list_windows", lambda: [])
    assert screen_main.main(["pick", "--list", "--kind", "window"]) == EXIT_UNSUPPORTED


def test_the_backend_passes_the_window_and_remembers_it(ctx, monkeypatch, tmp_path):
    """The choice goes to the recorder by HWND; a remembered window by executable and title,
    with a fall back to the topmost window for a person's own start but not an automatic one."""
    import asyncio

    from mnemosyne.audio import video
    from mnemosyne.audio.capture import RecordingSession

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("MNEMOSYNE_SCREEN_FAKE", raising=False)
    monkeypatch.setattr(video, "fake_wanted", lambda: False)
    commands = []

    async def spawn(*cmd, **kw):
        commands.append(list(cmd))
        raise OSError("not started in a test")

    monkeypatch.setattr(video.asyncio, "create_subprocess_exec", spawn)

    def start(**request):
        rec = RecordingSession(session_id="s1", output_dir=tmp_path, is_recording=True)
        asyncio.run(video.start_video(ctx, "s1", rec, video.VideoRequest(**request)))
        return commands[-1] if commands else []

    cmd = start(kind="window", source_id=str(ZOOM.hwnd))
    assert cmd[cmd.index("--window") + 1] == str(ZOOM.hwnd) and "--display" not in cmd
    assert "--any-window" not in cmd

    entry = {"label": "Zoom Meeting", "window": {"exe": "Zoom.exe", "title": "Zoom Meeting"}}
    assert video.has_source(entry) and not video.has_source({"label": "x", "window": {}})
    ctx.video_sources.put("window", entry)
    ctx.settings.video_remember_source = True
    cmd = start(kind="window")
    assert cmd[cmd.index("--window-exe") + 1] == "Zoom.exe"
    assert cmd[cmd.index("--window-title") + 1] == "Zoom Meeting" and "--any-window" in cmd
    cmd = start(kind="window", auto=True)
    assert "--window-exe" in cmd and "--any-window" not in cmd
    cmd = start(kind="monitor", source_id="1")  # displays as before
    assert cmd[cmd.index("--display") + 1] == "1" and "--window" not in cmd

    # What the recorder said it recorded is what is remembered (never an HWND).
    ctx.video_sources.forget()
    rec = RecordingSession(session_id="s1", output_dir=tmp_path, is_recording=True)
    vp = video.VideoProcess(seg=0, kind="window", path=tmp_path / "v.mp4", label="Zoom Meeting")
    video._remember(ctx, rec, vp, {"window": {"exe": "Zoom.exe", "title": "Zoom Meeting"}})
    assert ctx.video_sources.get("window")["window"] == {"exe": "Zoom.exe", "title": "Zoom Meeting"}
