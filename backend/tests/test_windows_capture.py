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
from mnemosyne.screen import EXIT_UNSUPPORTED, media
from mnemosyne.screen import __main__ as screen_main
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


def test_the_record_command_is_the_sidecars_without_voice_processing(windows):
    sidecar.set_voice_processing(True)  # a Mac's echo cancellation: never on Windows
    cmd = capture.build_record_command(MIC, Path("C:/r/a.wav"), 48000, 1, "s16")
    assert cmd[:4] == [str(windows), "record", "--target", MIC.name]
    assert "--voice-processing" not in cmd and cmd[-1] == str(Path("C:/r/a.wav"))
    assert sidecar.voice_processing_supported()[0] is False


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


# ---- echo cancellation and noise suppression: not on Windows yet ----------------------------


@pytest.mark.anyio
async def test_echo_cancellation_says_headphones_on_windows(windows):
    m = echo_cancel.EchoCancelManager()
    ok, reason = m.supported()
    assert not ok and "Windows" in reason and "headphones" in reason
    assert "PipeWire" not in reason and "pw-cli" not in reason
    st = await m.start()
    assert not st.active and st.reason == reason
    assert not (await m.status()).active and not m.active
    await m.stop()


def test_noise_suppression_is_not_on_windows(windows):
    ok, reason = noise_suppression.supported()
    assert not ok and "Windows" in reason and "PipeWire" not in reason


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


def test_one_window_is_not_recorded_on_windows(monkeypatch):
    emitted, events = _events()
    monkeypatch.setattr(screen_main, "windows_screens", lambda: [media.Screen(0, 1920, 1080)])
    assert screen_main._record_windows(_args(kind="window"), events, 1920, 10) == EXIT_UNSUPPORTED
    assert emitted[0]["why"] == "unsupported" and "Windows" in emitted[0]["message"]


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


def test_the_doctor_offers_monitors_but_no_window_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(screen_main.shutil, "which", lambda name: "C:/ffmpeg/ffmpeg.exe")
    monkeypatch.setattr(screen_main, "encoder_order", lambda choice: ["qsv", "software"])
    report = screen_main.doctor()
    assert report["kinds"] == ["monitor", "all_monitors"] and report["encoders"] == [
        "qsv",
        "software",
    ]
    assert report["playback_h264"] is True and "window" not in report["kinds"]


def test_pick_lists_the_displays_on_windows(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(screen_main, "windows_screens", lambda: [media.Screen(0, 1920, 1080)])
    assert screen_main.main(["pick", "--list"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["streams"] == [{"display_id": 0, "name": "Display 1 (1920x1080)"}]
