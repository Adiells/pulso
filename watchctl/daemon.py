"""Host ``watchd`` daemon for the WearPro ``c63C2`` smartwatch.

Runs on ``GLib.MainLoop`` with:
- Event-driven :class:`watchctl.ble.WatchBLEClient` (BlueZ D-Bus)
- Non-blocking Unix domain stream socket (JSON-line RPC protocol)
- Zero-polling :class:`watchctl.pomodoro.PomodoroTimer` integration
- Periodic 6-hour time sync while connected
- Clean ``SIGINT`` / ``SIGTERM`` shutdown
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib

from watchctl.ble import WatchBLEClient
from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
    WATCH_BLE_MAC,
    default_socket_path,
)
from watchctl.pomodoro import PomodoroEvent, PomodoroTimer
from watchctl.protocol import DEFAULT_NOTIFY_APP_TYPE

__all__ = [
    "TIME_SYNC_INTERVAL_SECONDS",
    "WatchDaemon",
    "main",
]

logger = logging.getLogger(__name__)

#: Periodic time sync interval while connected (6 hours).
TIME_SYNC_INTERVAL_SECONDS = 6 * 60 * 60

#: Maximum JSON request line size accepted from a Unix socket client.
MAX_REQUEST_BYTES = 65_536

#: Idle timeout for a single Unix socket client request.
CLIENT_TIMEOUT_SECONDS = 5

#: Pomodoro event kinds forwarded as watch notifications.
_NOTIFY_POMODORO_KINDS = frozenset({"started", "work_done", "break_done", "completed"})


@dataclass(slots=True)
class _ClientConn:
    sock: socket.socket
    read_buf: bytearray = field(default_factory=bytearray)
    write_buf: bytearray = field(default_factory=bytearray)
    io_watch_id: int | None = None
    timeout_id: int | None = None


class WatchDaemon:
    """Persistent BLE + Pomodoro + Unix-socket RPC daemon."""

    def __init__(
        self,
        *,
        socket_path: Path | str | None = None,
        mac: str = WATCH_BLE_MAC,
        ble_client: Any | None = None,
        pomodoro: PomodoroTimer | None = None,
        clock: Callable[[], float] = time.monotonic,
        time_sync_interval_s: int = TIME_SYNC_INTERVAL_SECONDS,
    ) -> None:
        self.socket_path = (
            Path(socket_path) if socket_path is not None else default_socket_path()
        )
        self._clock = clock
        self.ble = ble_client if ble_client is not None else WatchBLEClient(mac=mac)
        self.pomodoro = (
            pomodoro if pomodoro is not None else PomodoroTimer(clock=clock)
        )
        self._time_sync_interval_s = max(60, int(time_sync_interval_s))

        self._loop: GLib.MainLoop | None = None
        self._server_sock: socket.socket | None = None
        self._server_watch_id: int | None = None
        self._clients: dict[int, _ClientConn] = {}

        self._pomodoro_source_id: int | None = None
        self._time_sync_source_id: int | None = None
        self._signal_source_ids: list[int] = []
        self._started = False

    # -- Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Bind Unix socket, start BLE client, and arm periodic time sync."""
        if self._started:
            return
        self._started = True
        self._open_socket()
        self.ble.start()
        self._time_sync_source_id = GLib.timeout_add_seconds(
            self._time_sync_interval_s,
            self._on_periodic_time_sync,
        )
        logger.info("watchd listening on %s", self.socket_path)

    def run(self) -> None:
        """Start daemon and run the ``GLib.MainLoop`` until stopped."""
        self._loop = GLib.MainLoop()
        self._install_signal_handlers()
        try:
            self.start()
            self._loop.run()
        finally:
            self.stop()
            self._remove_signal_handlers()
            self._loop = None

    def request_stop(self) -> None:
        """Quit the running ``GLib.MainLoop`` (safe from signal handlers)."""
        if self._loop is not None and self._loop.is_running():
            self._loop.quit()

    def stop(self) -> None:
        """Cleanly stop timers, client sockets, listening socket, and BLE client."""
        if not self._started:
            return
        self._started = False

        self._cancel_pomodoro_timer()
        if self._time_sync_source_id is not None:
            GLib.source_remove(self._time_sync_source_id)
            self._time_sync_source_id = None

        for fd in list(self._clients):
            self._close_client(fd)

        if self._server_watch_id is not None:
            GLib.source_remove(self._server_watch_id)
            self._server_watch_id = None

        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None

        try:
            self.socket_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove socket %s: %s", self.socket_path, exc)

        try:
            self.ble.stop()
        except Exception:
            logger.exception("Error stopping BLE client")

        logger.info("watchd stopped")

    def _install_signal_handlers(self) -> None:
        if self._signal_source_ids:
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            sid = GLib.unix_signal_add(
                GLib.PRIORITY_DEFAULT,
                sig,
                self._on_unix_signal,
                sig,
            )
            self._signal_source_ids.append(sid)

    def _remove_signal_handlers(self) -> None:
        for sid in self._signal_source_ids:
            GLib.source_remove(sid)
        self._signal_source_ids.clear()

    def _on_unix_signal(self, signum: int) -> bool:
        logger.info("Received signal %d; shutting down", signum)
        self.request_stop()
        return False

    # -- Unix domain socket server -------------------------------------------

    def _open_socket(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            if self._is_socket_live(self.socket_path):
                raise RuntimeError(
                    f"Another watchd daemon is already listening on {self.socket_path}"
                )
            self.socket_path.unlink(missing_ok=True)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.setblocking(False)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(16)
        self._server_sock = srv
        self._server_watch_id = GLib.io_add_watch(
            srv.fileno(),
            GLib.PRIORITY_DEFAULT,
            GLib.IOCondition.IN,
            self._on_accept,
        )

    @staticmethod
    def _is_socket_live(path: Path) -> bool:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.setblocking(False)
        try:
            probe.connect(str(path))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def _on_accept(self, _fd: int, _cond: GLib.IOCondition) -> bool:
        if self._server_sock is None:
            return False
        while True:
            try:
                conn, _ = self._server_sock.accept()
            except BlockingIOError:
                break
            except OSError as exc:
                logger.warning("Unix socket accept error: %s", exc)
                break

            conn.setblocking(False)
            fd = conn.fileno()
            client = _ClientConn(sock=conn)
            client.io_watch_id = GLib.io_add_watch(
                fd,
                GLib.PRIORITY_DEFAULT,
                GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                self._on_client_readable,
                fd,
            )
            client.timeout_id = GLib.timeout_add_seconds(
                CLIENT_TIMEOUT_SECONDS,
                self._on_client_timeout,
                fd,
            )
            self._clients[fd] = client
        return True

    def _on_client_timeout(self, fd: int) -> bool:
        client = self._clients.get(fd)
        if client is not None:
            client.timeout_id = None
            logger.debug("Closing idle Unix socket client fd=%d", fd)
            self._close_client(fd)
        return False

    def _on_client_readable(
        self, _source_fd: int, cond: GLib.IOCondition, fd: int
    ) -> bool:
        client = self._clients.get(fd)
        if client is None:
            return False

        if cond & GLib.IOCondition.ERR:
            self._close_client(fd)
            return False

        eof = False
        while True:
            try:
                chunk = client.sock.recv(4096)
            except BlockingIOError:
                break
            except OSError:
                self._close_client(fd)
                return False

            if not chunk:
                eof = True
                break
            client.read_buf.extend(chunk)
            if len(client.read_buf) > MAX_REQUEST_BYTES:
                self._send_client_response(
                    fd,
                    {"ok": False, "error": "Request exceeds maximum line length"},
                )
                return False
            if b"\n" in chunk:
                break

        if b"\n" in client.read_buf:
            raw_line, _, _ = client.read_buf.partition(b"\n")
            response = self._process_raw_line(bytes(raw_line))
            self._send_client_response(fd, response)
            return False

        if eof or (cond & GLib.IOCondition.HUP):
            if client.read_buf.strip():
                response = self._process_raw_line(bytes(client.read_buf))
                self._send_client_response(fd, response)
            else:
                self._close_client(fd)
            return False

        return True

    def _send_client_response(self, fd: int, payload: dict[str, Any]) -> None:
        client = self._clients.get(fd)
        if client is None:
            return

        if client.io_watch_id is not None:
            GLib.source_remove(client.io_watch_id)
            client.io_watch_id = None

        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        client.write_buf = bytearray(encoded)
        self._flush_client_write(fd)

    def _flush_client_write(self, fd: int) -> None:
        client = self._clients.get(fd)
        if client is None:
            return

        while client.write_buf:
            try:
                sent = client.sock.send(client.write_buf)
            except BlockingIOError:
                if client.io_watch_id is None:
                    client.io_watch_id = GLib.io_add_watch(
                        fd,
                        GLib.PRIORITY_DEFAULT,
                        GLib.IOCondition.OUT | GLib.IOCondition.ERR,
                        self._on_client_writable,
                        fd,
                    )
                return
            except OSError:
                self._close_client(fd)
                return

            if sent == 0:
                self._close_client(fd)
                return
            del client.write_buf[:sent]

        self._close_client(fd)

    def _on_client_writable(
        self, _source_fd: int, cond: GLib.IOCondition, fd: int
    ) -> bool:
        client = self._clients.get(fd)
        if client is None:
            return False
        client.io_watch_id = None
        if cond & GLib.IOCondition.ERR:
            self._close_client(fd)
            return False
        self._flush_client_write(fd)
        return False

    def _close_client(self, fd: int) -> None:
        client = self._clients.pop(fd, None)
        if client is None:
            return
        if client.io_watch_id is not None:
            GLib.source_remove(client.io_watch_id)
            client.io_watch_id = None
        if client.timeout_id is not None:
            GLib.source_remove(client.timeout_id)
            client.timeout_id = None
        try:
            client.sock.close()
        except OSError:
            pass

    # -- JSON-line RPC dispatch ----------------------------------------------

    def _process_raw_line(self, raw_line: bytes) -> dict[str, Any]:
        try:
            text = raw_line.decode("utf-8").strip()
            if not text:
                raise ValueError("Empty request")
            req = json.loads(text)
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            cmd = req.get("cmd")
            if not isinstance(cmd, str) or not cmd:
                raise ValueError("Missing or invalid 'cmd' string")
            args = req.get("args", {})
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError("'args' must be a JSON object")
            result = self.handle_command(cmd, args)
            return {"ok": True, "result": result}
        except Exception as exc:
            logger.debug("RPC error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def handle_command(self, cmd: str, args: dict[str, Any]) -> dict[str, Any]:
        """Execute one RPC command and return its JSON-serializable ``result``."""
        if cmd == "status":
            snap = dict(self.ble.status_snapshot())
            snap["pomodoro"] = self.pomodoro.status()
            return snap

        if cmd == "notify":
            title = args.get("title")
            message = args.get("message")
            if not isinstance(title, str) or not isinstance(message, str):
                raise ValueError("'title' and 'message' must be strings")
            app_type = args.get("app_type", DEFAULT_NOTIFY_APP_TYPE)
            if isinstance(app_type, bool) or not isinstance(app_type, int):
                raise ValueError("'app_type' must be an integer")
            queued = bool(self.ble.send_notify(title, message, app_type=app_type))
            return {"queued": queued, "connected": bool(self.ble.connected)}

        if cmd == "find":
            enabled = args.get("enabled", True)
            use_alert = args.get("use_alert", False)
            if not isinstance(enabled, bool):
                raise ValueError("'enabled' must be a boolean")
            if not isinstance(use_alert, bool):
                raise ValueError("'use_alert' must be a boolean")
            if use_alert:
                queued = bool(self.ble.send_alert(level=2 if enabled else 0))
            else:
                queued = bool(self.ble.send_find(enabled=enabled))
            return {"queued": queued, "connected": bool(self.ble.connected)}

        if cmd == "sync_time":
            now = datetime.now().astimezone()
            queued = bool(self.ble.sync_time(now))
            return {
                "queued": queued,
                "connected": bool(self.ble.connected),
                "timestamp": now.isoformat(timespec="seconds"),
            }

        if cmd == "pause":
            self.ble.pause()
            return {"paused": True}

        if cmd == "resume":
            self.ble.resume()
            return {"paused": False}

        if cmd == "pomodoro_start":
            work_minutes = args.get("work_minutes", DEFAULT_POMODORO_WORK_MIN)
            break_minutes = args.get("break_minutes", DEFAULT_POMODORO_BREAK_MIN)
            cycles = args.get("cycles", DEFAULT_POMODORO_CYCLES)
            ev = self.pomodoro.start(
                work_minutes=work_minutes,
                break_minutes=break_minutes,
                cycles=cycles,
            )
            self._dispatch_pomodoro_event(ev)
            self._schedule_pomodoro_wakeup()
            return {
                "event": ev.as_dict(),
                "pomodoro": self.pomodoro.status(),
            }

        if cmd == "pomodoro_stop":
            ev = self.pomodoro.stop()
            self._cancel_pomodoro_timer()
            return {
                "event": ev.as_dict() if ev is not None else None,
                "pomodoro": self.pomodoro.status(),
            }

        if cmd == "pomodoro_status":
            return {"pomodoro": self.pomodoro.status()}

        raise ValueError(f"Unknown command: {cmd!r}")

    # -- Pomodoro zero-polling scheduling ------------------------------------

    def _cancel_pomodoro_timer(self) -> None:
        if self._pomodoro_source_id is not None:
            GLib.source_remove(self._pomodoro_source_id)
            self._pomodoro_source_id = None

    def _schedule_pomodoro_wakeup(self) -> None:
        self._cancel_pomodoro_timer()
        deadline = self.pomodoro.next_deadline()
        if deadline is None:
            return
        delay_s = max(0.0, deadline - self._clock())
        delay_ms = max(1, math.ceil(delay_s * 1000.0))
        self._pomodoro_source_id = GLib.timeout_add(
            delay_ms, self._on_pomodoro_timeout
        )

    def _on_pomodoro_timeout(self) -> bool:
        self._pomodoro_source_id = None
        for ev in self.pomodoro.tick():
            self._dispatch_pomodoro_event(ev)
        self._schedule_pomodoro_wakeup()
        return False

    def _dispatch_pomodoro_event(self, ev: PomodoroEvent) -> None:
        if ev.kind in _NOTIFY_POMODORO_KINDS:
            logger.info("Pomodoro event %s: %s - %s", ev.kind, ev.title, ev.message)
            self.ble.send_notify(ev.title, ev.message)

    # -- Periodic time sync --------------------------------------------------

    def _on_periodic_time_sync(self) -> bool:
        if self.ble.connected and not self.ble.paused:
            logger.info("Running periodic 6-hour time sync")
            self.ble.sync_time()
        return True


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watchd",
        description="Background BLE & Pomodoro daemon for the WearPro c63C2 smartwatch.",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=None,
        help=f"Unix domain socket path (default: {default_socket_path()})",
    )
    parser.add_argument(
        "--mac",
        default=WATCH_BLE_MAC,
        help=f"Watch BLE MAC address (default: {WATCH_BLE_MAC})",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity (default: INFO)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python3 -m watchctl.daemon``."""
    args = _build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    daemon = WatchDaemon(socket_path=args.socket, mac=args.mac)
    daemon.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
