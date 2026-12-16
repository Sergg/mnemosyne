"""Keeping the computer awake: a logind sleep inhibitor held while something is recording here (the
desktop's own recording or a teammate's in their browser), and, when `keep_awake_while_sharing`
is on, while this computer is shared with a team (services/team_host.py), and while guest notes
rooms on this computer (iroh or tunnel) are live: guests type straight into it.

It runs `systemd-inhibit --what=sleep --mode=block ... sleep infinity` and stops it to let go.
On macOS it runs `/usr/bin/caffeinate -i -w <backend pid>` instead: `-i` stops idle sleep and `-w`
ends it when the backend exits. `release` stops it the same way.
On Windows a daemon thread calls `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`
and clears it (`ES_CONTINUOUS`) when released: the flag belongs to the thread that set it, so
the same thread sets and clears it (`ThreadHold`, which looks like the Popen of the others).
Best effort: without systemd-inhibit (the Flatpak) nothing is held, and `available` says so.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..api.context import AppContext

logger = logging.getLogger(__name__)


CAFFEINATE = "/usr/bin/caffeinate"


def _command(reason: str) -> list[str]:
    if sys.platform == "darwin":
        return [CAFFEINATE, "-i", "-w", str(os.getpid())]
    return [
        "systemd-inhibit",
        "--what=sleep",
        "--mode=block",
        "--who=Mnemosyne",
        f"--why={reason}",
        "sleep",
        "infinity",
    ]


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_execution_state(flags: int) -> int:
    """kernel32's SetThreadExecutionState (Windows only); the previous state, 0 on failure."""
    import ctypes

    k = ctypes.WinDLL("kernel32")
    k.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
    k.SetThreadExecutionState.restype = ctypes.c_uint32
    return int(k.SetThreadExecutionState(flags))


class ThreadHold:
    """Windows: keeps the system from sleeping while this object holds, from a thread of its
    own. Answers poll/terminate/wait/kill like the Popen of the other systems."""

    def __init__(self, reason: str, set_state: Callable[[int], int] = _set_execution_state):
        self.reason = reason
        self._set_state = set_state
        self._release = threading.Event()
        self._started = threading.Event()
        self._ok = False
        self._thread = threading.Thread(target=self._hold, name="keep-awake", daemon=True)
        self._thread.start()
        self._started.wait(5)
        if not self._ok:
            self._thread.join(1)
            raise OSError("SetThreadExecutionState refused to keep the computer awake")

    def _hold(self) -> None:
        try:
            self._ok = bool(self._set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
        except Exception:  # noqa: BLE001 - no kernel32 (not Windows), or it failed
            self._ok = False
        self._started.set()
        if not self._ok:
            return
        self._release.wait()
        try:
            self._set_state(ES_CONTINUOUS)
        except Exception:  # noqa: BLE001
            logger.warning("Could not clear the keep-awake state", exc_info=True)

    def poll(self) -> int | None:
        return None if self._thread.is_alive() else 0

    def terminate(self) -> None:
        self._release.set()

    kill = terminate

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired("SetThreadExecutionState", timeout or 0)
        return 0


def _available() -> bool:
    if sys.platform == "win32":
        return True
    if sys.platform == "darwin":
        return os.path.exists(CAFFEINATE)
    return shutil.which("systemd-inhibit") is not None


def _spawn(reason: str) -> subprocess.Popen | ThreadHold:
    if sys.platform == "win32":
        return ThreadHold(reason)
    return subprocess.Popen(
        _command(reason),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # not stopped with the backend's process group by accident
    )


def reason(ctx: AppContext) -> str:
    """Why the computer must stay awake now ("" when it need not)."""
    if any(r.is_recording for r in ctx.active_recordings.values()):
        return "Recording a meeting"
    from .guest_notes import needs_awake

    if needs_awake(ctx):
        return "Guest notes are open"
    st = ctx.settings
    if st.share_on_network and st.keep_awake_while_sharing and ctx.team_host.running:
        return "Shared with a team"
    return ""


class KeepAwake:
    def __init__(
        self,
        spawn: Callable[[str], subprocess.Popen | ThreadHold] | None = None,
        available: bool | None = None,
    ):
        self._own_spawn = spawn  # tests; else the module's _spawn, looked up when used
        if available is None:
            available = _available()
        self.available = available
        self._proc: subprocess.Popen | ThreadHold | None = None
        self.reason = ""

    @property
    def holding(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def want(self, why: str) -> None:
        """Hold the inhibitor for `why`, or let go when it is ""."""
        if why == self.reason and (self.holding or not why):
            return
        self.release()
        if not why or not self.available:
            return
        try:
            self._proc = (self._own_spawn or _spawn)(why)
            self.reason = why
            logger.info("Keeping the computer awake: %s", why)
        except OSError:
            logger.warning("Could not keep the computer awake", exc_info=True)
            self.available = False

    def release(self) -> None:
        proc, self._proc = self._proc, None
        if self.reason:
            logger.info("No longer keeping the computer awake")
        self.reason = ""
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
