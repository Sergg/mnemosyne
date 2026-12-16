"""Child processes on every OS: start them in their own group, ask them to stop, kill them.

Linux and the Mac stop a child with SIGTERM and kill its group with SIGKILL. Windows has neither:
`Popen.terminate()` there is TerminateProcess, a hard kill that leaves a WAV or MP4 unfinished,
and a console control event only reaches processes sharing our console (our children run
without one). So on Windows a child of ours that must end cleanly (the capture sidecar, the
screen recorder, phonon serve) waits on a named event, `Local\\mnemosyne-stop-<its pid>`
(`STOP_EVENT`), and `request_stop` sets it. A child that does not listen (ffmpeg, a foreign
program) is killed after the grace period; ffmpeg gets "q" on its stdin from its owner instead.

Children written in Python call `on_stop(callback)` once at startup: SIGTERM on POSIX, a thread
waiting on the stop event on Windows. The Rust capture sidecar opens the same event name.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

WINDOWS = sys.platform == "win32"

STOP_EVENT = "Local\\mnemosyne-stop-{pid}"

# subprocess creation flags (defined here so the module imports on every OS).
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

# Win32 constants for the named event.
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF


def group_kwargs() -> dict:
    """Popen/create_subprocess_exec keyword arguments that start a child in its own process
    group (POSIX: its own session, so the backend's group signals do not reach it; Windows: a
    new process group without a console window)."""
    if WINDOWS:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {"start_new_session": True}


def no_window_kwargs() -> dict:
    """Keyword arguments that keep a console window from flashing up for a child on Windows."""
    if WINDOWS:
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


# --- the stop event (Windows) ------------------------------------------------------------------


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateEventW.restype = wintypes.HANDLE
    k.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.OpenEventW.restype = wintypes.HANDLE
    k.SetEvent.argtypes = [wintypes.HANDLE]
    k.SetEvent.restype = wintypes.BOOL
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    return k


def _set_stop_event(pid: int) -> bool:
    """Set the child's stop event. False when the child has not created it (yet, or never)."""
    k = _kernel32()
    handle = k.OpenEventW(_EVENT_MODIFY_STATE, False, STOP_EVENT.format(pid=pid))
    if not handle:
        return False
    try:
        return bool(k.SetEvent(handle))
    finally:
        k.CloseHandle(handle)


def request_stop(pid: int, wait_for_event: float = 1.0) -> bool:
    """Ask a child to end cleanly. POSIX: SIGTERM. Windows: set its stop event, waiting up to
    `wait_for_event` seconds for a child that has only just started to create it. False when it
    could not be asked (gone, or it does not listen): the caller kills it after its grace."""
    if not WINDOWS:
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    deadline = time.monotonic() + wait_for_event
    while True:
        try:
            if _set_stop_event(pid):
                return True
        except OSError:
            return False
        if time.monotonic() >= deadline or not alive(pid):
            return False
        time.sleep(0.05)


def on_stop(callback: Callable[[], None]) -> None:
    """In a child: run `callback` when the parent asks it to stop (`request_stop`). POSIX: on
    SIGTERM (in the main thread, as a signal handler). Windows: from a daemon thread waiting on
    this process's stop event; Ctrl+C / Ctrl+Break also call it."""
    if not WINDOWS:
        signal.signal(signal.SIGTERM, lambda *_: callback())
        return
    k = _kernel32()
    handle = k.CreateEventW(None, True, False, STOP_EVENT.format(pid=os.getpid()))
    if not handle:
        logger.warning("Could not create the stop event; only a hard stop will end this process")
        return

    def wait() -> None:
        k.WaitForSingleObject(handle, _INFINITE)
        callback()

    threading.Thread(target=wait, name="stop-event", daemon=True).start()
    with contextlib.suppress(ValueError, OSError, AttributeError):
        signal.signal(signal.SIGBREAK, lambda *_: callback())  # type: ignore[attr-defined]


# --- liveness and killing -----------------------------------------------------------------------


def alive(pid: int) -> bool:
    """The process exists and has not exited (a zombie counts as gone)."""
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a dependency
        if WINDOWS:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    try:
        proc = psutil.Process(pid)
        return proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
        return False


def kill(pid: int) -> None:
    """Kill one process now (SIGKILL / TerminateProcess). Never raises."""
    try:
        if WINDOWS:
            import psutil

            psutil.Process(pid).kill()
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception:  # noqa: BLE001 - gone already, or not ours
        pass


def kill_group(pid: int) -> None:
    """Kill a child started with `group_kwargs()` and everything it started. Never raises."""
    if not WINDOWS:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
        kill(pid)
        return
    try:
        import psutil

        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            with contextlib.suppress(Exception):
                child.kill()
        parent.kill()
    except Exception:  # noqa: BLE001
        pass


def terminate(proc: subprocess.Popen | asyncio.subprocess.Process) -> None:
    """Ask a running child to stop without waiting (`request_stop`, else the platform's
    terminate). Never raises."""
    if proc.returncode is not None:
        return
    if request_stop(proc.pid, wait_for_event=0.5 if WINDOWS else 0):
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()


async def stop(
    proc: asyncio.subprocess.Process, grace: float = 5.0, group: bool = False
) -> int | None:
    """End an asyncio child: ask it to stop, wait `grace` seconds, then kill it (with its group
    when `group`). Returns its exit code."""
    if proc.returncode is not None:
        return proc.returncode
    await asyncio.to_thread(terminate, proc)
    try:
        return await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        if group:
            kill_group(proc.pid)
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        return await proc.wait()


def stop_sync(proc: subprocess.Popen, grace: float = 5.0, group: bool = False) -> int | None:
    """`stop` for a subprocess.Popen."""
    if proc.poll() is not None:
        return proc.returncode
    terminate(proc)
    try:
        return proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        if group:
            kill_group(proc.pid)
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        return proc.wait()
