"""Windows: the top-level windows one can record, and ffmpeg's `gfxcapture` source for one.

gfxcapture (FFmpeg 8.1+, Windows.Graphics.Capture) captures one window by its HWND, also when
other windows cover it and when it is hardware accelerated (which gdigrab misses). It gives D3D11
frames at whatever rate the compositor draws, capped by `max_framerate`, repeats the last frame
while the window draws nothing (a minimized window, a static page: `dup_frames`, on by default),
and ends with EOF when the window is closed: the recorder reads that as `window_closed`, as on
Linux when the portal's window stream ends.

The listing uses ctypes only (user32, dwmapi, kernel32) and is imported lazily, so the module
loads on every OS; the parts that decide (`keep`, `choose`, `gfxcapture_source`) are pure.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field

from .. import procs
from .media import even

# Shell windows that pass every visibility test but are not an application's window.
SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})


@dataclass
class Window:
    """One top-level window: what `pick --list` lists and `record --window` takes."""

    hwnd: int
    title: str
    exe: str = ""  # the executable's file name, "chrome.exe"
    pid: int = 0
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    minimized: bool = False
    cls: str = field(default="", repr=False)

    @property
    def name(self) -> str:
        return self.title

    def as_json(self) -> dict:
        """The shape of a Linux portal window stream (`Stream.as_json`) plus `display_id` (what
        the Mac and Windows display entries carry, so the same picker can list both) and
        what identifies the window again next time (`exe`)."""
        return {
            "display_id": self.hwnd,
            "node_id": self.hwnd,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "name": self.title,
            "source_type": "window",
            "exe": self.exe,
            "pid": self.pid,
            "minimized": self.minimized,
        }


def keep(
    *,
    visible: bool,
    title: str,
    tool: bool,
    owned: bool,
    cloaked: bool,
    cls: str = "",
) -> bool:
    """Whether a top-level window is one a person would call a window: visible, titled, not a
    tool window (floating palettes, tray helpers), not owned by another window (dialogs follow
    their owner), not cloaked (suspended UWP apps, windows on another virtual desktop) and not
    the desktop or the taskbar."""
    return (
        visible
        and bool(title.strip())
        and not tool
        and not owned
        and not cloaked
        and cls not in SHELL_CLASSES
    )


def own_pids() -> set[int]:
    """Processes whose windows are Mnemosyne's own: this one, its parent (the backend) and the
    desktop app (`MNEMOSYNE_APP_PID`). Never picked without being asked for."""
    pids = {os.getpid(), os.getppid()}
    app = os.environ.get("MNEMOSYNE_APP_PID", "")
    if app.isdigit():
        pids.add(int(app))
    return pids


def choose(
    windows: list[Window],
    *,
    hwnd: int = 0,
    exe: str = "",
    title: str = "",
    any_window: bool = False,
    skip_pids: set[int] | None = None,
) -> Window | None:
    """The window to record, from the list in Z-order (topmost first, as EnumWindows gives it).

    - `hwnd`: that window, if it is still there (a choice from `pick --list`).
    - `exe` (+ `title`): a remembered window found again. Window handles do not outlive the
      window, so like the portal's restore token on Linux (which restores the same app's
      window) it is the same executable: the same title first, else its topmost window.
    - Neither, or nothing found and `any_window`: the topmost window that is not Mnemosyne's
      (the meeting app the person was in before pressing Record). None if there is none.
    """
    if hwnd:
        for w in windows:
            if w.hwnd == hwnd:
                return w
    if exe:
        same = [w for w in windows if w.exe.lower() == exe.lower()]
        for w in same:
            if title and w.title == title:
                return w
        if same:
            return same[0]
    if (hwnd or exe) and not any_window:
        return None
    skip = skip_pids if skip_pids is not None else own_pids()
    for w in windows:
        if w.pid not in skip and not w.minimized:
            return w
    return None


def window_frame(window: Window, max_width: int) -> tuple[int, int]:
    """The output size: the window's size when recording starts, scaled to at most
    `max_width` wide, even in both directions (a window gfxcapture could not measure: 1080p)."""
    cw, ch = (window.w, window.h) if window.w > 0 and window.h > 0 else (1920, 1080)
    scale = min(1.0, max_width / cw)
    return even(cw * scale), even(ch * scale)


def gfxcapture_source(hwnd: int, width: int, height: int, fps: int, cursor: bool) -> list[str]:
    """ffmpeg's gfxcapture for one window into raw I420 frames of `width`x`height` on stdout.

    The canvas is fixed at the start size; a window that is resized later is scaled into it
    keeping its aspect ratio, the rest black (`resize_mode=scale_aspect`, on the GPU), so the
    frames keep the one size the recorder and encoder expect. The window's own border is left
    out (`capture_border` off by default) and no yellow highlight is drawn (`display_border`
    off by default). The recorder ends it with "q" on its stdin."""
    graph = (
        f"gfxcapture=hwnd={hwnd}:max_framerate={max(1, fps)}"
        f":capture_cursor={1 if cursor else 0}"
        f":width={width}:height={height}:resize_mode=scale_aspect"
        ",hwdownload,format=bgra,format=yuv420p"
    )
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-filter_complex",
        graph,
        "-r",
        str(fps),
        "-f",
        "rawvideo",
        "pipe:1",
    ]


def has_gfxcapture(timeout: float = 10) -> bool:
    """Whether this ffmpeg has the gfxcapture source (`ffmpeg -filters` lists it)."""
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **procs.no_window_kwargs(),
        ).stdout
    except Exception:
        return False
    return any(line.split()[1:2] == ["gfxcapture"] for line in out.splitlines())


# ---- the listing (Windows only) -------------------------------------------------------------

_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_GW_OWNER = 4
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4


def _placement_type(wintypes):
    import ctypes

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", wintypes.POINT),
            ("ptMaxPosition", wintypes.POINT),
            ("rcNormalPosition", wintypes.RECT),
        ]

    return WINDOWPLACEMENT


def list_windows() -> list[Window]:
    """The recordable top-level windows in Z-order, topmost first. [] on other OSes."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
    except OSError:
        dwmapi = None
    try:  # real pixels, not the 96-dpi ones a DPI-unaware process is told
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(
            ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        )
    except (AttributeError, OSError):
        pass

    HWND = wintypes.HWND
    WINDOWPLACEMENT = _placement_type(wintypes)
    user32.GetWindowTextLengthW.argtypes = [HWND]
    user32.GetWindowTextW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [HWND]
    user32.IsIconic.argtypes = [HWND]
    user32.GetWindow.argtypes = [HWND, wintypes.UINT]
    user32.GetWindow.restype = HWND
    user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    user32.GetWindowPlacement.argtypes = [HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    if dwmapi is not None:
        dwmapi.DwmGetWindowAttribute.argtypes = [
            HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    exes: dict[int, str] = {}

    def exe_of(pid: int) -> str:
        if pid in exes:
            return exes[pid]
        name = ""
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                size = wintypes.DWORD(1024)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    name = buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
            finally:
                kernel32.CloseHandle(handle)
        exes[pid] = name
        return name

    def cloaked(hwnd) -> bool:
        if dwmapi is None:
            return False
        value = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
        )
        return hr == 0 and value.value != 0

    def bounds(hwnd, minimized: bool) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        ok = False
        if minimized:  # its size when restored, not the taskbar stub's
            placement = WINDOWPLACEMENT()
            placement.length = ctypes.sizeof(placement)
            if user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
                r = placement.rcNormalPosition
                return r.left, r.top, r.right - r.left, r.bottom - r.top
        if dwmapi is not None:  # without the invisible resize border and shadow
            ok = (
                dwmapi.DwmGetWindowAttribute(
                    hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
                )
                == 0
            )
        if not ok and not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return 0, 0, 0, 0
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top

    found: list[Window] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM)
    def each(hwnd, _lparam):
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            text = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, text, length + 1)
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            ex = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            if not keep(
                visible=bool(user32.IsWindowVisible(hwnd)),
                title=text.value,
                tool=bool(ex & _WS_EX_TOOLWINDOW),
                owned=bool(user32.GetWindow(hwnd, _GW_OWNER)),
                cloaked=cloaked(hwnd),
                cls=cls.value,
            ):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            minimized = bool(user32.IsIconic(hwnd))
            x, y, w, h = bounds(hwnd, minimized)
            found.append(
                Window(
                    hwnd=int(hwnd),
                    title=text.value,
                    exe=exe_of(pid.value),
                    pid=pid.value,
                    x=x,
                    y=y,
                    w=w,
                    h=h,
                    minimized=minimized,
                    cls=cls.value,
                )
            )
        except Exception:
            pass
        return True

    user32.EnumWindows(each, 0)
    return found
