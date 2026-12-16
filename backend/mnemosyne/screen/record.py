"""`record`: pace the source's frames into the encoder, answer `snap`, report events."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import procs
from . import EXIT_LOST, EXIT_OK
from .media import encoder_command, encoder_order, frame_size, snap_command

FIRST_FRAME_TIMEOUT = 30.0  # seconds for the source's first frame
ENCODER_SETTLE = 1.5  # an encoder still running after this many seconds is taken as working


class Events:
    """One JSON object per line, to stdout (the backend reads it) and the log file. A backend
    that went away leaves the recorder recording: a broken stdout is ignored."""

    def __init__(self, log: str | None):
        self.log = open(log, "a", buffering=1) if log else None  # noqa: SIM115
        self.lock = threading.Lock()

    def emit(self, ev: str, **fields) -> None:
        line = json.dumps({"ev": ev, **fields})
        with self.lock:
            for f in (sys.stdout, self.log):
                if f is None:
                    continue
                try:
                    f.write(line + "\n")
                    f.flush()
                except (OSError, ValueError):
                    pass


class Recorder:
    def __init__(
        self,
        source_cmd: list[str],
        width: int,
        height: int,
        fps: int,
        out: Path,
        encoder: str,
        quality: str,
        events: Events,
        kind: str,
        pass_fds: tuple[int, ...] = (),
        extra_started: dict | None = None,
    ):
        self.source_cmd = source_cmd
        self.width, self.height, self.fps = width, height, max(1, fps)
        self.out = out
        self.encoder_choice = encoder
        self.quality = quality
        self.events = events
        self.kind = kind
        self.pass_fds = pass_fds
        self.extra_started = extra_started or {}
        self.size = frame_size(width, height)
        self.stop = threading.Event()
        self.lost: str | None = None  # why the source went away
        self.latest: bytes | None = None
        self.latest_seq = 0
        self.first = threading.Event()
        self.frames_in = 0
        self.lock = threading.Lock()
        self.source: subprocess.Popen | None = None
        self.enc: subprocess.Popen | None = None
        self.encoder = ""
        self.t_first = 0
        self.start = 0.0
        self.ticks = 0
        self.used_seq = 0
        self.unique = 0

    # -- the source ----------------------------------------------------------------------

    def _read_source(self) -> None:
        assert self.source is not None and self.source.stdout is not None
        pipe = self.source.stdout
        buf = bytearray(self.size)
        view = memoryview(buf)
        while True:
            got = 0
            while got < self.size:
                n = pipe.readinto(view[got:])
                if not n:
                    if not self.stop.is_set() and self.lost is None:
                        self.lost = "window_closed" if self.kind == "window" else "monitor_removed"
                    self.stop.set()
                    return
                got += n
            with self.lock:
                self.latest = bytes(buf)
                self.latest_seq += 1
                self.frames_in += 1
            self.first.set()

    def source_gone(self, why: str) -> None:
        if not self.stop.is_set():
            self.lost = why
            self.stop.set()

    # -- the encoder ---------------------------------------------------------------------

    def _start_encoder(self, name: str) -> subprocess.Popen:
        cmd = encoder_command(name, self.width, self.height, self.fps, self.quality, str(self.out))
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=self.events.log,
            **procs.no_window_kwargs(),
        )

    def _open_encoder(self) -> bool:
        """Start the best encoder that keeps running on its first frames (a hardware one may
        refuse at run time: then the next, software last). The frames written meanwhile are
        the video's first ones: `self.t_first` (unix ns) and `self.ticks` say when and how many."""
        interval = 1.0 / self.fps
        for name in encoder_order(self.encoder_choice):
            self.out.unlink(missing_ok=True)
            enc = self._start_encoder(name)
            self.used_seq, self.unique = 0, 0
            t_first = time.time_ns()
            start = time.monotonic()
            ticks = 0
            ok = True
            try:
                while time.monotonic() - start < ENCODER_SETTLE:
                    with self.lock:
                        frame, seq = self.latest, self.latest_seq
                    if seq != self.used_seq:
                        self.unique += 1
                        self.used_seq = seq
                    assert enc.stdin is not None and frame is not None
                    enc.stdin.write(frame)
                    enc.stdin.flush()
                    ticks += 1
                    if enc.poll() is not None:
                        ok = False
                        break
                    delay = start + ticks * interval - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
            except (BrokenPipeError, OSError):
                ok = False
            if ok and enc.poll() is None:
                self.enc, self.encoder = enc, name
                self.t_first, self.start, self.ticks = t_first, start, ticks
                return True
            try:
                enc.kill()
                enc.wait(5)
            except Exception:
                pass
        return False

    # -- snapshots -----------------------------------------------------------------------

    def snap(self, path: str, quality: int = 100) -> None:
        with self.lock:
            frame = self.latest
        t = time.time_ns()
        if frame is None:
            self.events.emit("snap", path=path, t=t, error="no frame yet")
            return
        try:
            done = subprocess.run(
                snap_command(self.width, self.height, path, quality),
                input=frame,
                capture_output=True,
                timeout=30,
                **procs.no_window_kwargs(),
            )
            if done.returncode != 0:
                raise RuntimeError(done.stderr.decode(errors="replace")[-200:])
            self.events.emit("snap", path=path, t=t)
        except Exception as e:
            self.events.emit("snap", path=path, t=t, error=str(e))

    def _commands(self) -> None:
        """stdin: `snap <path> [quality]`, `stop`. End of input (the backend went away) is not
        a stop: the recording outlives it, as the audio's does."""
        for line in sys.stdin:
            parts = line.strip().split()
            if not parts:
                continue
            if parts[0] == "stop":
                self.stop.set()
                return
            if parts[0] == "snap" and len(parts) >= 2:
                quality = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 100
                threading.Thread(target=self.snap, args=(parts[1], quality), daemon=True).start()

    # -- the loop ------------------------------------------------------------------------

    def run(self) -> int:
        """Record until stopped. The stop request (SIGTERM; the stop event on Windows) reaches
        `self.stop` through the handler cmd_record installed with procs.on_stop."""
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        try:
            self.source = subprocess.Popen(
                self.source_cmd,
                stdout=subprocess.PIPE,
                stderr=self.events.log,
                # Windows: ffmpeg is the source and ends cleanly on "q" (_end_source).
                stdin=subprocess.PIPE if procs.WINDOWS else subprocess.DEVNULL,
                pass_fds=self.pass_fds,
                bufsize=0,
                **procs.no_window_kwargs(),
            )
        except OSError as e:
            self.events.emit("error", why="source", message=str(e))
            return EXIT_LOST
        threading.Thread(target=self._read_source, daemon=True).start()
        threading.Thread(target=self._commands, daemon=True).start()
        deadline = time.monotonic() + FIRST_FRAME_TIMEOUT
        while not self.first.wait(0.2):
            if self.stop.is_set() or time.monotonic() > deadline:
                self._end_source()
                if self.lost or time.monotonic() > deadline:
                    self.events.emit("error", why="source", message="No picture from the source")
                    return EXIT_LOST
                self.events.emit("stopped", frames=0, dropped=0)
                return EXIT_OK
        if not self._open_encoder():
            self._end_source()
            self.events.emit("error", why="encoder", message="No H.264 encoder would start")
            return EXIT_LOST
        self.events.emit(
            "started",
            t_first_frame=self.t_first,
            w=self.width,
            h=self.height,
            fps=self.fps,
            encoder=self.encoder,
            **self.extra_started,
        )
        # A constant rate from the first frame, the newest frame at each tick (repeated when the
        # screen did not change), so the video's length is the wall time.
        interval = 1.0 / self.fps
        start, tick = self.start, self.ticks
        used_seq, unique = self.used_seq, self.unique
        code = EXIT_OK
        late = 0  # ticks written more than one interval late: the encoder could not keep up
        while not self.stop.is_set():
            delay = start + tick * interval - time.monotonic()
            if delay > 0 and self.stop.wait(delay):
                break
            with self.lock:
                frame, seq = self.latest, self.latest_seq
            try:
                assert self.enc is not None and self.enc.stdin is not None
                self.enc.stdin.write(frame)  # type: ignore[arg-type]
            except (BrokenPipeError, OSError):
                self.events.emit("error", why="encoder", message="The encoder stopped")
                code = EXIT_LOST
                break
            if seq != used_seq:
                unique += 1
                used_seq = seq
            tick += 1
            behind = time.monotonic() - (start + tick * interval)
            if behind > interval:
                late += 1
            if behind > 2.0:  # asleep (a suspended laptop): do not burst frames to catch up
                start += behind
        self._end_encoder()
        self._end_source()
        if self.lost and code == EXIT_OK:
            self.events.emit("source_lost", why=self.lost)
            code = EXIT_LOST
        # `dropped`: frames that came late (a slow encoder), not the screen's surplus over the
        # rate, which is thinned on purpose.
        self.events.emit("stopped", frames=tick, dropped=late, unique=unique)
        return code

    def _end_encoder(self) -> None:
        if self.enc is None:
            return
        try:
            if self.enc.stdin:
                self.enc.stdin.close()
        except OSError:
            pass
        try:
            self.enc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.enc.kill()
            self.enc.wait()

    def _end_source(self) -> None:
        if self.source is None or self.source.poll() is not None:
            return
        try:
            if procs.WINDOWS:
                # No SIGINT for a child without our console: ffmpeg quits on "q".
                if self.source.stdin is not None:
                    try:
                        self.source.stdin.write(b"q")
                        self.source.stdin.close()
                    except OSError:
                        pass
            else:
                self.source.send_signal(signal.SIGINT)
            self.source.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.source.kill()
            self.source.wait()
        except OSError:
            pass


def close_fd(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
