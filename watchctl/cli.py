"""``watchctl`` command-line entry point.

The CLI is a thin JSON-line client for the host ``watchd`` daemon.  It never
talks to Bluetooth itself: every command is a single request over an
``AF_UNIX``/``SOCK_STREAM`` socket, answered by exactly one JSON line.

Request/response contract::

    {"cmd": "<command>", "args": {...}}\\n
    {"ok": true, "result": {...}}\\n
    {"ok": false, "error": "<message>"}\\n

``watchctl run`` is the one exception to the "fail fast" rule: the wrapped
command owns the terminal and its exit code is always preserved, even when
``watchd`` is unreachable.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from watchctl import __version__
from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
    default_socket_path,
)
from watchctl.protocol import DEFAULT_NOTIFY_APP_TYPE

__all__ = [
    "DEFAULT_APP_TYPE",
    "DEFAULT_TIMEOUT",
    "EXIT_ERROR",
    "WatchdError",
    "build_parser",
    "format_duration",
    "format_pomodoro",
    "format_status",
    "main",
    "send_request",
]

#: ``app_type`` used by ``watchctl notify`` when ``--app-type`` is omitted.
DEFAULT_APP_TYPE = DEFAULT_NOTIFY_APP_TYPE

#: Default socket timeout in seconds.
DEFAULT_TIMEOUT = 5.0

#: Exit code used for CLI/daemon communication problems.
EXIT_ERROR = 2


class WatchdError(RuntimeError):
    """Raised when ``watchd`` replies with ``{"ok": false, ...}``."""


# ---------------------------------------------------------------------------
# Socket client
# ---------------------------------------------------------------------------


def send_request(
    socket_path: str | os.PathLike[str],
    payload: dict[str, Any],
    timeout: float | None = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Send one JSON-line request to ``watchd`` and return its ``result``.

    Raises :class:`WatchdError` for protocol/daemon errors and the usual
    :class:`OSError` subclasses (``FileNotFoundError``,
    ``ConnectionRefusedError``, ``socket.timeout``) for transport problems.
    """
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(os.fspath(socket_path))
        sock.sendall(data)
        with sock.makefile("rb") as reader:
            line = reader.readline()

    if not line:
        raise WatchdError("watchd closed the connection without replying")

    try:
        response = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WatchdError(f"invalid response from watchd: {exc}") from exc

    if not isinstance(response, dict):
        raise WatchdError("invalid response from watchd (not a JSON object)")
    if not response.get("ok"):
        raise WatchdError(str(response.get("error") or "unknown error"))

    result = response.get("result", {})
    return result if isinstance(result, dict) else {}


def _connection_error(
    socket_path: str | os.PathLike[str], exc: BaseException
) -> str:
    """Return a friendly, actionable description of a transport failure."""
    path = os.fspath(socket_path)
    if isinstance(exc, FileNotFoundError):
        return (
            f"cannot reach watchd at {path}: socket not found "
            "(is watchd running?)"
        )
    if isinstance(exc, ConnectionRefusedError):
        return (
            f"cannot reach watchd at {path}: connection refused "
            "(is watchd running?)"
        )
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"timed out talking to watchd at {path}"
    return f"cannot talk to watchd at {path}: {exc}"


def _fail(message: str) -> int:
    print(f"watchctl: {message}", file=sys.stderr)
    return EXIT_ERROR


# ---------------------------------------------------------------------------
# Human-readable formatting
# ---------------------------------------------------------------------------


def format_duration(seconds: float) -> str:
    """Format a wall-clock duration as ``3.2s``, ``1m 12s`` or ``1h 02m``."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m {secs:02d}s"
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return f"{hours}h {minutes:02d}m"


def format_pomodoro(pomodoro: dict[str, Any] | None) -> str:
    """Summarise a Pomodoro state dict in one line."""
    if not pomodoro or not pomodoro.get("active"):
        return "idle"
    remaining = max(int(round(float(pomodoro.get("remaining_seconds") or 0))), 0)
    minutes, seconds = divmod(remaining, 60)
    phase = pomodoro.get("phase") or "unknown"
    cycle = pomodoro.get("cycle")
    total = pomodoro.get("total_cycles")
    return (
        f"{phase} · cycle {cycle}/{total} · "
        f"{minutes:02d}:{seconds:02d} remaining"
    )


def format_status(result: dict[str, Any]) -> str:
    """Render a ``status`` result as a human-readable block."""
    if result.get("paused"):
        connection = "paused"
    elif result.get("connected"):
        connection = "connected"
    else:
        connection = "disconnected"

    rssi = result.get("rssi")
    rssi_text = f"{rssi} dBm" if rssi is not None else "-"

    battery = result.get("battery_percent")
    if battery is None:
        battery_text = "-"
    else:
        battery_text = f"{battery}%"
        if result.get("battery_charging"):
            battery_text += " (charging)"

    last_sync = result.get("last_sync_at") or "never"

    lines = [
        f"Connection:  {connection}",
        f"RSSI:        {rssi_text}",
        f"Battery:     {battery_text}",
        f"Last sync:   {last_sync}",
        f"Pomodoro:    {format_pomodoro(result.get('pomodoro'))}",
    ]
    last_error = result.get("last_error")
    if last_error:
        lines.append(f"Last error:  {last_error}")
    return "\n".join(lines)


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _short_command(command: Sequence[str], limit: int = 60) -> str:
    """Return a compact, shell-quoted rendering of the wrapped command."""
    text = " ".join(shlex.quote(part) for part in command)
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _connection_suffix(result: dict[str, Any]) -> str:
    return "" if result.get("connected", True) else " (watch disconnected)"


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _common_parser() -> argparse.ArgumentParser:
    """Options accepted both globally and after a subcommand."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--socket",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="watchd UNIX socket",
    )
    common.add_argument(
        "--timeout",
        metavar="SEC",
        type=float,
        default=argparse.SUPPRESS,
        help="socket timeout in seconds",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the raw JSON result",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    """Build the ``watchctl`` argument parser."""
    common = _common_parser()

    parser = argparse.ArgumentParser(
        prog="watchctl",
        description="Control the WearPro c63C2 smartwatch via watchd.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--socket",
        metavar="PATH",
        default=None,
        help="watchd UNIX socket (default: $XDG_RUNTIME_DIR/watchd.sock)",
    )
    parser.add_argument(
        "--timeout",
        metavar="SEC",
        type=float,
        default=None,
        help="socket timeout in seconds (default: 5.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="print the raw JSON result",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    subparsers.add_parser(
        "status",
        parents=[common],
        help="show connection, battery and Pomodoro status",
        description="Show connection, battery and Pomodoro status.",
    )

    notify = subparsers.add_parser(
        "notify",
        parents=[common],
        help="send a notification to the watch",
        description="Send a notification to the watch.",
    )
    notify.add_argument("title", help="notification title")
    notify.add_argument("message", help="notification body")
    notify.add_argument(
        "--app-type",
        type=int,
        default=DEFAULT_APP_TYPE,
        metavar="INT",
        help=f"watch app type (default: {DEFAULT_APP_TYPE})",
    )

    find = subparsers.add_parser(
        "find",
        parents=[common],
        help="ring the watch (Find Watch)",
        description="Trigger Find Watch on the watch.",
    )
    find.add_argument(
        "--off",
        action="store_true",
        help="stop an active Find Watch alert",
    )
    find.add_argument(
        "--alert",
        action="store_true",
        help="use the Immediate Alert characteristic (2a06) instead of 05/50",
    )

    run = subparsers.add_parser(
        "run",
        parents=[common],
        help="run a command and notify the watch when it finishes",
        description=(
            "Run a command with inherited stdio, then send a notification "
            "with its exit status and duration."
        ),
    )
    run.add_argument(
        "--title",
        default=None,
        metavar="STR",
        help="notification title (default: OK / ERRO (N))",
    )
    run.add_argument(
        "run_command",
        nargs=argparse.REMAINDER,
        metavar="COMMAND",
        help="command to run (use '--' before it)",
    )

    pomodoro = subparsers.add_parser(
        "pomodoro",
        parents=[common],
        help="control the Pomodoro timer",
        description="Control the Pomodoro timer.",
    )
    pomodoro_sub = pomodoro.add_subparsers(
        dest="pomodoro_command", metavar="<action>"
    )

    pomodoro_start = pomodoro_sub.add_parser(
        "start",
        parents=[common],
        help="start a Pomodoro session",
        description="Start a Pomodoro session.",
    )
    pomodoro_start.add_argument(
        "--work",
        dest="work_minutes",
        type=float,
        default=float(DEFAULT_POMODORO_WORK_MIN),
        metavar="MIN",
        help=f"work interval in minutes (default: {DEFAULT_POMODORO_WORK_MIN})",
    )
    pomodoro_start.add_argument(
        "--break",
        dest="break_minutes",
        type=float,
        default=float(DEFAULT_POMODORO_BREAK_MIN),
        metavar="MIN",
        help=f"break interval in minutes (default: {DEFAULT_POMODORO_BREAK_MIN})",
    )
    pomodoro_start.add_argument(
        "--cycles",
        type=int,
        default=DEFAULT_POMODORO_CYCLES,
        metavar="N",
        help=f"number of work cycles (default: {DEFAULT_POMODORO_CYCLES})",
    )

    pomodoro_sub.add_parser(
        "stop",
        parents=[common],
        help="stop the current Pomodoro session",
        description="Stop the current Pomodoro session.",
    )
    pomodoro_sub.add_parser(
        "status",
        parents=[common],
        help="show Pomodoro status",
        description="Show Pomodoro status.",
    )

    subparsers.add_parser(
        "sync-time",
        parents=[common],
        help="synchronise the watch clock with the host",
        description="Synchronise the watch clock with the host.",
    )
    subparsers.add_parser(
        "pause",
        parents=[common],
        help="pause watchd BLE activity",
        description="Pause watchd BLE activity.",
    )
    subparsers.add_parser(
        "resume",
        parents=[common],
        help="resume watchd BLE activity",
        description="Resume watchd BLE activity.",
    )

    return parser


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _handle_run(args: argparse.Namespace, socket_path: Path, timeout: float) -> int:
    command = list(args.run_command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print(
            "watchctl: run requires a command, e.g. 'watchctl run -- make test'",
            file=sys.stderr,
        )
        return EXIT_ERROR

    started = time.monotonic()
    try:
        completed = subprocess.run(command)
        exit_code = completed.returncode
    except FileNotFoundError:
        print(f"watchctl: command not found: {command[0]}", file=sys.stderr)
        return 127
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        return 130
    duration = time.monotonic() - started

    if args.title:
        title = args.title
    elif exit_code == 0:
        title = "OK"
    else:
        title = f"ERRO ({exit_code})"

    message = f"{_short_command(command)} ({format_duration(duration)})"
    try:
        send_request(
            socket_path,
            {
                "cmd": "notify",
                "args": {
                    "title": title,
                    "message": message,
                    "app_type": DEFAULT_APP_TYPE,
                },
            },
            timeout,
        )
    except (OSError, WatchdError) as exc:
        if isinstance(exc, WatchdError):
            reason = str(exc)
        else:
            reason = _connection_error(socket_path, exc)
        print(
            f"watchctl: warning: could not send notification: {reason}",
            file=sys.stderr,
        )

    # The wrapped command always owns the exit code.
    return exit_code


def _handle_pomodoro(
    args: argparse.Namespace, socket_path: Path, timeout: float
) -> int:
    action = getattr(args, "pomodoro_command", None)
    if action == "start":
        result = send_request(
            socket_path,
            {
                "cmd": "pomodoro_start",
                "args": {
                    "work_minutes": args.work_minutes,
                    "break_minutes": args.break_minutes,
                    "cycles": args.cycles,
                },
            },
            timeout,
        )
    elif action == "stop":
        result = send_request(
            socket_path, {"cmd": "pomodoro_stop", "args": {}}, timeout
        )
    elif action == "status":
        result = send_request(
            socket_path, {"cmd": "pomodoro_status", "args": {}}, timeout
        )
    else:
        print(
            "watchctl: pomodoro requires an action: start, stop or status",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if args.json:
        _print_json(result)
        return 0

    if action == "status":
        print(f"Pomodoro: {format_pomodoro(result.get('pomodoro'))}")
        return 0

    event = result.get("event")
    if action == "start":
        if isinstance(event, dict) and event.get("message"):
            print(event["message"])
        print(f"Pomodoro started: {format_pomodoro(result.get('pomodoro'))}")
    else:
        if isinstance(event, dict) and event.get("message"):
            print(event["message"])
        else:
            print("Pomodoro stopped.")
        print(f"Pomodoro: {format_pomodoro(result.get('pomodoro'))}")
    return 0


def _dispatch(args: argparse.Namespace, socket_path: Path, timeout: float) -> int:
    command = args.command

    if command == "run":
        return _handle_run(args, socket_path, timeout)

    if command == "status":
        result = send_request(socket_path, {"cmd": "status", "args": {}}, timeout)
        if args.json:
            _print_json(result)
        else:
            print(format_status(result))
        return 0

    if command == "notify":
        result = send_request(
            socket_path,
            {
                "cmd": "notify",
                "args": {
                    "title": args.title,
                    "message": args.message,
                    "app_type": args.app_type,
                },
            },
            timeout,
        )
        if args.json:
            _print_json(result)
        elif result.get("queued"):
            print(f"Notification queued{_connection_suffix(result)}.")
        else:
            print(f"Notification not queued{_connection_suffix(result)}.")
        return 0

    if command == "find":
        enabled = not args.off
        result = send_request(
            socket_path,
            {
                "cmd": "find",
                "args": {"enabled": enabled, "use_alert": args.alert},
            },
            timeout,
        )
        if args.json:
            _print_json(result)
        else:
            action = "Find Watch queued" if enabled else "Find Watch stopped"
            print(f"{action}{_connection_suffix(result)}.")
        return 0

    if command == "sync-time":
        result = send_request(
            socket_path, {"cmd": "sync_time", "args": {}}, timeout
        )
        if args.json:
            _print_json(result)
        else:
            timestamp = result.get("timestamp", "now")
            print(f"Time sync queued for {timestamp}{_connection_suffix(result)}.")
        return 0

    if command == "pause":
        result = send_request(socket_path, {"cmd": "pause", "args": {}}, timeout)
        if args.json:
            _print_json(result)
        else:
            print("watchd paused.")
        return 0

    if command == "resume":
        result = send_request(socket_path, {"cmd": "resume", "args": {}}, timeout)
        if args.json:
            _print_json(result)
        else:
            print("watchd resumed.")
        return 0

    if command == "pomodoro":
        return _handle_pomodoro(args, socket_path, timeout)

    print("watchctl: no command given; try 'watchctl --help'", file=sys.stderr)
    return EXIT_ERROR


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run the ``watchctl`` CLI and return its exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    socket_option = getattr(args, "socket", None)
    socket_path = Path(socket_option) if socket_option else default_socket_path()
    timeout = getattr(args, "timeout", None)
    if timeout is None:
        timeout = DEFAULT_TIMEOUT
    args.json = bool(getattr(args, "json", False))

    try:
        return _dispatch(args, socket_path, timeout)
    except WatchdError as exc:
        return _fail(str(exc))
    except OSError as exc:
        return _fail(_connection_error(socket_path, exc))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
