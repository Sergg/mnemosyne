"""xdg-desktop-portal ScreenCast over D-Bus (jeepney, blocking).

The session and the PipeWire fd belong to this process's D-Bus connection: they cannot be
handed to another process, so the recorder holds the connection for as long as it records
(`Portal.close` ends the session). The system draws the choice dialog; a restore token
(ScreenCast v4+, persist_mode 2) lets the next start skip it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field

BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"

MONITOR, WINDOW = 1, 2
CURSOR_HIDDEN, CURSOR_EMBEDDED = 1, 2

KIND_TYPES = {"monitor": MONITOR, "all": MONITOR, "window": WINDOW}


class PortalError(Exception):
    """No portal, or it refused. `cancelled`: the person closed the dialog."""

    def __init__(self, message: str, cancelled: bool = False):
        super().__init__(message)
        self.cancelled = cancelled


@dataclass
class Stream:
    node_id: int
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    source_type: int = MONITOR
    name: str = ""

    def as_json(self) -> dict:
        return {
            "node_id": self.node_id,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "name": self.name,
            "source_type": "window" if self.source_type == WINDOW else "monitor",
        }


@dataclass
class Started:
    streams: list[Stream] = field(default_factory=list)
    restore_token: str = ""
    fd: int | None = None


def _value(v):
    """jeepney gives variants as (signature, value)."""
    return v[1] if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str) else v


def info() -> dict:
    """What the portal offers, for `doctor`: {} when there is no portal."""
    try:
        from jeepney import DBusAddress, Properties
        from jeepney.io.blocking import open_dbus_connection
    except ImportError:
        return {}
    try:
        conn = open_dbus_connection(bus="SESSION")
    except Exception:
        return {}
    try:
        props = Properties(DBusAddress(PATH, bus_name=BUS, interface=IFACE))
        reply = conn.send_and_get_reply(props.get_all(), timeout=3)
        if reply.header.message_type.name == "error":
            return {}
        values = {k: _value(v) for k, v in reply.body[0].items()}
        return {
            "version": int(values.get("version", 0)),
            "source_types": int(values.get("AvailableSourceTypes", 0)),
            "cursor_modes": int(values.get("AvailableCursorModes", 0)),
        }
    except Exception:
        return {}
    finally:
        conn.close()


class Portal:
    """One ScreenCast session. `start()` asks (or restores), then `fd` is the PipeWire remote."""

    def __init__(self, timeout: float = 600.0):
        from jeepney.io.blocking import open_dbus_connection

        try:
            self.conn = open_dbus_connection(bus="SESSION", enable_fds=True)
        except Exception as e:
            raise PortalError(f"No D-Bus session: {e}") from e
        self.timeout = timeout
        self.session: str | None = None
        self.version = info().get("version", 0)
        if not self.version:
            self.conn.close()
            raise PortalError("This desktop has no screen-sharing portal (xdg-desktop-portal)")

    # -- requests ------------------------------------------------------------------------

    def _request(self, method: str, signature: str, args: tuple, options: dict) -> dict:
        """Call a portal method that answers through a Request object and wait for its
        Response. Raises PortalError on a refusal (cancelled when the person closed it)."""
        from jeepney import DBusAddress, MatchRule, message_bus, new_method_call

        token = "mnemosyne" + secrets.token_hex(6)
        sender = self.conn.unique_name.lstrip(":").replace(".", "_")
        handle = f"{PATH}/request/{sender}/{token}"
        rule = MatchRule(
            type="signal",
            interface="org.freedesktop.portal.Request",
            member="Response",
            path=handle,
        )
        self.conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=5)
        options = {**options, "handle_token": ("s", token)}
        address = DBusAddress(PATH, bus_name=BUS, interface=IFACE)
        with self.conn.filter(rule) as queue:
            reply = self.conn.send_and_get_reply(
                new_method_call(address, method, signature, (*args, options)), timeout=10
            )
            if reply.header.message_type.name == "error":
                raise PortalError(f"{method}: {reply.body[0] if reply.body else 'refused'}")
            signal = self.conn.recv_until_filtered(queue, timeout=self.timeout)
        code, results = signal.body
        if code == 1:
            raise PortalError("The choice was cancelled", cancelled=True)
        if code != 0:
            raise PortalError(f"The portal refused ({method})")
        return {k: _value(v) for k, v in results.items()}

    def start(
        self, kind: str, restore_token: str = "", cursor: bool = True, persist: bool = True
    ) -> Started:
        got = self._request(
            "CreateSession",
            "a{sv}",
            (),
            {"session_handle_token": ("s", "mnemosyne" + secrets.token_hex(6))},
        )
        self.session = str(got.get("session_handle", ""))
        if not self.session:
            raise PortalError("The portal made no session")
        options: dict = {
            "types": ("u", KIND_TYPES.get(kind, MONITOR)),
            "multiple": ("b", kind == "all"),
            "cursor_mode": ("u", CURSOR_EMBEDDED if cursor else CURSOR_HIDDEN),
        }
        if self.version >= 4 and persist:
            options["persist_mode"] = ("u", 2)
            if restore_token:
                options["restore_token"] = ("s", restore_token)
        self._request("SelectSources", "oa{sv}", (self.session,), options)
        got = self._request("Start", "osa{sv}", (self.session, ""), {})
        started = Started(restore_token=str(got.get("restore_token", "") or ""))
        for node_id, props in got.get("streams", []) or []:
            p = {k: _value(v) for k, v in props.items()}
            x, y = p.get("position", (0, 0)) or (0, 0)
            w, h = p.get("size", (0, 0)) or (0, 0)
            started.streams.append(
                Stream(
                    node_id=int(node_id),
                    x=int(x),
                    y=int(y),
                    w=int(w),
                    h=int(h),
                    source_type=int(p.get("source_type", MONITOR) or MONITOR),
                    name=str(p.get("id", "") or ""),
                )
            )
        if not started.streams:
            raise PortalError("Nothing was chosen to record")
        return started

    def open_remote(self) -> int:
        """The PipeWire remote's fd, for pipewiresrc (inherited by gst-launch)."""
        from jeepney import DBusAddress, new_method_call

        address = DBusAddress(PATH, bus_name=BUS, interface=IFACE)
        reply = self.conn.send_and_get_reply(
            new_method_call(address, "OpenPipeWireRemote", "oa{sv}", (self.session, {})),
            timeout=10,
        )
        if reply.header.message_type.name == "error":
            raise PortalError("The portal gave no PipeWire connection")
        fd = reply.body[0]
        return fd.to_raw_fd() if hasattr(fd, "to_raw_fd") else int(fd)

    def wait_closed(self, stop) -> bool:
        """Block until the portal closes the session (True: the person stopped sharing from the
        desktop, or the source went away) or `stop()` is true (False)."""
        from jeepney import MatchRule, message_bus

        if not self.session:
            return False
        rule = MatchRule(
            type="signal",
            interface="org.freedesktop.portal.Session",
            member="Closed",
            path=self.session,
        )
        try:
            self.conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=5)
            with self.conn.filter(rule) as queue:
                while not stop():
                    try:
                        self.conn.recv_until_filtered(queue, timeout=0.5)
                        return True
                    except TimeoutError:
                        continue
        except Exception:
            return False
        return False

    def close(self) -> None:
        from jeepney import DBusAddress, new_method_call

        try:
            if self.session:
                address = DBusAddress(
                    self.session, bus_name=BUS, interface="org.freedesktop.portal.Session"
                )
                self.conn.send(new_method_call(address, "Close"))
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
