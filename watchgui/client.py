"""Asynchronous JSON-line IPC client for the host ``watchd`` daemon."""
from __future__ import annotations

import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

from watchctl.cli import send_request
from watchctl.config import default_socket_path
from watchctl.protocol import DEFAULT_NOTIFY_APP_TYPE

__all__ = ["WatchdClient", "get_watchd_service_state", "restart_watchd_service"]


def _glib_dispatcher() -> Callable[..., Any]:
    try:
        from gi.repository import GLib
        return lambda fn, *args: GLib.idle_add(fn, *args)
    except (ImportError, ValueError):
        return lambda fn, *args: fn(*args)


class WatchdClient:
    """Small worker-pool client; callbacks are dispatched to the caller's UI loop."""
    def __init__(self, socket_path=None, timeout: float = 5.0, dispatcher=None):
        self.socket_path = default_socket_path() if socket_path is None else socket_path
        self.timeout = timeout
        self.dispatcher = dispatcher if dispatcher is not None else _glib_dispatcher()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="watchd-ipc")

    def _sync(self, cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return send_request(self.socket_path, {"cmd": cmd, "args": args or {}}, self.timeout)

    def _async(self, cmd, args=None, on_done=None):
        future = self._executor.submit(self._sync, cmd, args)
        if on_done is not None:
            def finished(done: Future):
                try:
                    result, error = done.result(), None
                except Exception as exc:
                    result, error = None, exc
                self.dispatcher(on_done, result, error)
            future.add_done_callback(finished)
        return future

    def get_status(self, on_done): return self._async("status", {}, on_done)
    def send_notify(self, title, message, *, app_type=DEFAULT_NOTIFY_APP_TYPE, on_done=None):
        return self._async("notify", {"title": title, "message": message, "app_type": app_type}, on_done)
    def set_find(self, enabled=True, *, use_alert=False, on_done=None):
        return self._async("find", {"enabled": enabled, "use_alert": use_alert}, on_done)
    def sync_time(self, on_done=None): return self._async("sync_time", {}, on_done)
    def pause(self, on_done=None): return self._async("pause", {}, on_done)
    def resume(self, on_done=None): return self._async("resume", {}, on_done)
    def pomodoro_start(self, work_minutes=25, break_minutes=5, cycles=4, on_done=None):
        return self._async("pomodoro_start", {"work_minutes": work_minutes, "break_minutes": break_minutes, "cycles": cycles}, on_done)
    def pomodoro_stop(self, on_done=None): return self._async("pomodoro_stop", {}, on_done)
    def pomodoro_status(self, on_done=None): return self._async("pomodoro_status", {}, on_done)

    def get_status_sync(self): return self._sync("status")
    def send_notify_sync(self, title, message, *, app_type=DEFAULT_NOTIFY_APP_TYPE):
        return self._sync("notify", {"title": title, "message": message, "app_type": app_type})
    def set_find_sync(self, enabled=True, *, use_alert=False):
        return self._sync("find", {"enabled": enabled, "use_alert": use_alert})
    def sync_time_sync(self): return self._sync("sync_time")
    def pause_sync(self): return self._sync("pause")
    def resume_sync(self): return self._sync("resume")
    def pomodoro_start_sync(self, work_minutes=25, break_minutes=5, cycles=4):
        return self._sync("pomodoro_start", {"work_minutes": work_minutes, "break_minutes": break_minutes, "cycles": cycles})
    def pomodoro_stop_sync(self): return self._sync("pomodoro_stop")
    def pomodoro_status_sync(self): return self._sync("pomodoro_status")
    def shutdown(self, wait=True): self._executor.shutdown(wait=wait, cancel_futures=True)


def get_watchd_service_state() -> str:
    """Return systemd's LoadState/ActiveState text, or a useful error string."""
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", "watchd.service"], capture_output=True, text=True, check=False)
        return (result.stdout or result.stderr).strip() or f"exit status {result.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)


def restart_watchd_service() -> bool:
    try:
        return subprocess.run(["systemctl", "--user", "restart", "watchd.service"], check=False, capture_output=True).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
