"""Unit tests for the ``watch`` CLI (:mod:`watchctl.cli`).

Each test spins up a tiny in-process ``AF_UNIX`` mock ``watchd`` in a temporary
directory, so the suite never touches Bluetooth, a real daemon or the network.

Run with::

    python3 -m unittest tests/test_cli.py -v
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Callable

from watchctl.cli import format_duration, main

REPO_ROOT = Path(__file__).resolve().parents[1]

STATUS_RESULT: dict[str, Any] = {
    "connected": True,
    "paused": False,
    "rssi": -52,
    "battery_percent": 85,
    "battery_charging": True,
    "mtu": 247,
    "last_sync_at": "2026-11-29T12:00:00",
    "last_error": None,
    "pomodoro": {
        "active": True,
        "phase": "work",
        "cycle": 2,
        "total_cycles": 4,
        "work_minutes": 25.0,
        "break_minutes": 5.0,
        "remaining_seconds": 754.0,
        "next_transition_in_seconds": 754.0,
    },
}

IDLE_POMODORO: dict[str, Any] = {
    "active": False,
    "phase": "idle",
    "cycle": 0,
    "total_cycles": 4,
    "work_minutes": 25.0,
    "break_minutes": 5.0,
    "remaining_seconds": 0.0,
    "next_transition_in_seconds": None,
}

START_EVENT: dict[str, Any] = {
    "kind": "started",
    "phase": "work",
    "cycle": 1,
    "total_cycles": 4,
    "title": "Pomodoro",
    "message": "Work interval started",
}


class MockWatchd:
    """A minimal JSON-line ``watchd`` for CLI tests."""

    def __init__(
        self,
        path: Path,
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.path = path
        self.handler = handler or default_handler
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(8)
        self._server.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                reader = conn.makefile("rb")
                try:
                    line = reader.readline()
                finally:
                    reader.close()
                if not line:
                    continue
                request = json.loads(line.decode("utf-8"))
                with self._lock:
                    self.requests.append(request)
                response = self.handler(request)
                conn.sendall(
                    json.dumps(response).encode("utf-8") + b"\n"
                )

    def close(self) -> None:
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass
        self._thread.join(timeout=2)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def default_handler(request: dict[str, Any]) -> dict[str, Any]:
    """Return a plausible daemon response for every CLI command."""
    cmd = request.get("cmd")
    if cmd == "status":
        return {"ok": True, "result": STATUS_RESULT}
    if cmd == "notify":
        return {"ok": True, "result": {"queued": True, "connected": True}}
    if cmd == "find":
        return {"ok": True, "result": {"queued": True, "connected": True}}
    if cmd == "sync_time":
        return {
            "ok": True,
            "result": {
                "queued": True,
                "connected": True,
                "timestamp": "2026-11-29T12:00:00",
            },
        }
    if cmd == "pause":
        return {"ok": True, "result": {"paused": True}}
    if cmd == "resume":
        return {"ok": True, "result": {"paused": False}}
    if cmd == "pomodoro_start":
        return {
            "ok": True,
            "result": {"event": START_EVENT, "pomodoro": STATUS_RESULT["pomodoro"]},
        }
    if cmd == "pomodoro_stop":
        return {
            "ok": True,
            "result": {"event": None, "pomodoro": IDLE_POMODORO},
        }
    if cmd == "pomodoro_status":
        return {
            "ok": True,
            "result": {"pomodoro": STATUS_RESULT["pomodoro"]},
        }
    return {"ok": False, "error": f"unknown command: {cmd}"}


class CliTestBase(unittest.TestCase):
    """Common setup: a temporary directory plus a mock daemon."""

    handler: Callable[[dict[str, Any]], dict[str, Any]] = staticmethod(
        default_handler
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.socket_path = self.tmpdir / "watchd.sock"
        self.mock = MockWatchd(self.socket_path, self.handler)

    def tearDown(self) -> None:
        self.mock.close()
        self._tmp.cleanup()

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        """Invoke ``main`` in-process, capturing stdout/stderr."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def run_cli_process(self, *argv: str) -> subprocess.CompletedProcess[str]:
        """Invoke the CLI in a child process (for ``watch run`` stdio tests)."""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from watchctl.cli import main; "
                "raise SystemExit(main(sys.argv[1:]))",
                *argv,
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def only_request(self) -> dict[str, Any]:
        self.assertEqual(len(self.mock.requests), 1, self.mock.requests)
        return self.mock.requests[0]


class StatusTests(CliTestBase):
    def test_status_human_output_and_request(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "status"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(), {"cmd": "status", "args": {}}
        )
        self.assertIn("Connection:  connected", out)
        self.assertIn("-52 dBm", out)
        self.assertIn("85% (charging)", out)
        self.assertIn("2026-11-29T12:00:00", out)
        self.assertIn("work · cycle 2/4 · 12:34 remaining", out)
        self.assertEqual(err, "")

    def test_status_json_output(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "status", "--json"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), STATUS_RESULT)

    def test_status_paused_and_disconnected_formatting(self) -> None:
        result = {
            "connected": False,
            "paused": True,
            "rssi": None,
            "battery_percent": None,
            "battery_charging": None,
            "last_sync_at": None,
            "last_error": "BLE link lost",
            "pomodoro": IDLE_POMODORO,
        }
        self.mock.handler = lambda request: {"ok": True, "result": result}
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "status"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Connection:  paused", out)
        self.assertIn("Battery:     -", out)
        self.assertIn("Last sync:   never", out)
        self.assertIn("Pomodoro:    idle", out)
        self.assertIn("BLE link lost", out)

    def test_status_missing_socket_is_helpful(self) -> None:
        missing = self.tmpdir / "does-not-exist.sock"
        code, out, err = self.run_cli("--socket", str(missing), "status")
        self.assertNotEqual(code, 0)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("watchd", err)
        self.assertIn(str(missing), err)

    def test_daemon_error_is_reported(self) -> None:
        self.mock.handler = lambda request: {
            "ok": False,
            "error": "BLE adapter unavailable",
        }
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "status"
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("BLE adapter unavailable", err)


class NotifyTests(CliTestBase):
    def test_notify_default_app_type(self) -> None:
        code, out, err = self.run_cli(
            "--socket",
            str(self.socket_path),
            "notify",
            "Meeting",
            "Stand-up in 5 minutes",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(),
            {
                "cmd": "notify",
                "args": {
                    "title": "Meeting",
                    "message": "Stand-up in 5 minutes",
                    "app_type": 2,
                },
            },
        )
        self.assertIn("Notification queued", out)

    def test_notify_custom_app_type_and_json(self) -> None:
        code, out, err = self.run_cli(
            "--socket",
            str(self.socket_path),
            "notify",
            "T",
            "M",
            "--app-type",
            "3",
            "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.only_request()["args"]["app_type"], 3)
        self.assertEqual(
            json.loads(out), {"queued": True, "connected": True}
        )

    def test_notify_disconnected_note(self) -> None:
        self.mock.handler = lambda request: {
            "ok": True,
            "result": {"queued": False, "connected": False},
        }
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "notify", "T", "M"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("not queued", out)
        self.assertIn("disconnected", out)


class FindTests(CliTestBase):
    def test_find_default(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "find"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(),
            {"cmd": "find", "args": {"enabled": True, "use_alert": False}},
        )
        self.assertIn("Find Watch queued", out)

    def test_find_off_and_alert(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "find", "--off", "--alert"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(),
            {"cmd": "find", "args": {"enabled": False, "use_alert": True}},
        )
        self.assertIn("Find Watch stopped", out)


class MiscCommandTests(CliTestBase):
    def test_sync_time(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "sync-time"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(), {"cmd": "sync_time", "args": {}}
        )
        self.assertIn("2026-11-29T12:00:00", out)

    def test_pause(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "pause"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.only_request(), {"cmd": "pause", "args": {}})
        self.assertIn("paused", out)

    def test_resume(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "resume"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.only_request(), {"cmd": "resume", "args": {}})
        self.assertIn("resumed", out)


class PomodoroTests(CliTestBase):
    def test_pomodoro_start_defaults(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "pomodoro", "start"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(),
            {
                "cmd": "pomodoro_start",
                "args": {
                    "work_minutes": 25.0,
                    "break_minutes": 5.0,
                    "cycles": 4,
                },
            },
        )
        self.assertIn("work · cycle 2/4 · 12:34 remaining", out)
        self.assertIn("Work interval started", out)

    def test_pomodoro_start_custom_values(self) -> None:
        code, out, err = self.run_cli(
            "--socket",
            str(self.socket_path),
            "pomodoro",
            "start",
            "--work",
            "50",
            "--break",
            "10",
            "--cycles",
            "2",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request()["args"],
            {"work_minutes": 50.0, "break_minutes": 10.0, "cycles": 2},
        )

    def test_pomodoro_stop(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "pomodoro", "stop"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(), {"cmd": "pomodoro_stop", "args": {}}
        )
        self.assertIn("Pomodoro stopped", out)
        self.assertIn("Pomodoro: idle", out)

    def test_pomodoro_status_human(self) -> None:
        code, out, err = self.run_cli(
            "--socket", str(self.socket_path), "pomodoro", "status"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.only_request(), {"cmd": "pomodoro_status", "args": {}}
        )
        self.assertIn("Pomodoro: work · cycle 2/4 · 12:34 remaining", out)

    def test_pomodoro_status_json(self) -> None:
        code, out, err = self.run_cli(
            "--socket",
            str(self.socket_path),
            "pomodoro",
            "status",
            "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out), {"pomodoro": STATUS_RESULT["pomodoro"]}
        )


class RunTests(CliTestBase):
    def test_run_success_preserves_stdout_and_notifies_ok(self) -> None:
        proc = self.run_cli_process(
            "--socket",
            str(self.socket_path),
            "run",
            "--",
            sys.executable,
            "-c",
            "print('hi')",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "hi\n")
        request = self.only_request()
        self.assertEqual(request["cmd"], "notify")
        self.assertEqual(request["args"]["title"], "OK")
        self.assertEqual(request["args"]["app_type"], 2)
        self.assertIn("print", request["args"]["message"])
        self.assertIn("(0.", request["args"]["message"])

    def test_run_nonzero_exit_preserves_code_and_notifies_erro(self) -> None:
        proc = self.run_cli_process(
            "--socket",
            str(self.socket_path),
            "run",
            "--",
            sys.executable,
            "-c",
            "import sys; sys.exit(42)",
        )
        self.assertEqual(proc.returncode, 42, proc.stderr)
        self.assertEqual(self.only_request()["args"]["title"], "ERRO (42)")

    def test_run_custom_title(self) -> None:
        proc = self.run_cli_process(
            "--socket",
            str(self.socket_path),
            "run",
            "--title",
            "Build",
            "--",
            sys.executable,
            "-c",
            "print('built')",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "built\n")
        self.assertEqual(self.only_request()["args"]["title"], "Build")

    def test_run_missing_socket_still_returns_wrapped_exit_code(self) -> None:
        missing = self.tmpdir / "missing-watchd.sock"
        proc = self.run_cli_process(
            "--socket",
            str(missing),
            "run",
            "--",
            sys.executable,
            "-c",
            "print('still here'); import sys; sys.exit(42)",
        )
        self.assertEqual(proc.returncode, 42, proc.stderr)
        self.assertEqual(proc.stdout, "still here\n")
        self.assertIn("watchd", proc.stderr)
        self.assertIn("warning", proc.stderr)


class DurationFormattingTests(unittest.TestCase):
    def test_sub_minute(self) -> None:
        self.assertEqual(format_duration(3.24), "3.2s")

    def test_minutes(self) -> None:
        self.assertEqual(format_duration(72.0), "1m 12s")

    def test_hours(self) -> None:
        self.assertEqual(format_duration(3720.0), "1h 02m")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
