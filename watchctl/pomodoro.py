"""Pure, clock-driven Pomodoro state machine for the host daemon.

The module is deliberately free of I/O, threads and blocking sleeps: the GLib
main loop in ``watchd`` owns the clock, calls :meth:`PomodoroTimer.tick` when a
wakeup fires and schedules the next wakeup from
:meth:`PomodoroTimer.next_deadline`.  A monotonic clock is injected so the
whole machine can be exercised deterministically in tests.

Typical daemon use::

    timer = PomodoroTimer()
    events = timer.start()                 # announce the first event
    timer.next_deadline()                  # -> timeout_add_seconds() deadline
    events += timer.tick()                 # on each wakeup

Transitions emit :class:`PomodoroEvent` values carrying a short title and
message that can be pushed to the watch as-is.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable, Literal

from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
)

__all__ = [
    "PomodoroPhase",
    "PomodoroEvent",
    "PomodoroTimer",
]


class PomodoroPhase(StrEnum):
    """Phase of a Pomodoro session.

    ``COMPLETED`` is reported by the final event but is never retained as the
    timer's phase: once the last work interval ends the timer returns to
    ``IDLE`` and records the completion in :attr:`PomodoroTimer.last_summary`.
    """

    IDLE = "idle"
    WORK = "work"
    BREAK = "break"
    COMPLETED = "completed"


EventKind = Literal["started", "work_done", "break_done", "completed", "stopped"]


@dataclass(frozen=True, slots=True)
class PomodoroEvent:
    """A single state transition, ready to be shown on the watch.

    ``phase`` is the phase the timer is in *after* the transition, except for
    ``"completed"`` (which reports :attr:`PomodoroPhase.COMPLETED`) and
    ``"stopped"`` (which reports :attr:`PomodoroPhase.IDLE`).
    """

    kind: EventKind
    phase: PomodoroPhase
    cycle: int
    total_cycles: int
    title: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of the event."""
        return {
            "kind": self.kind,
            "phase": self.phase.value,
            "cycle": self.cycle,
            "total_cycles": self.total_cycles,
            "title": self.title,
            "message": self.message,
        }


class PomodoroTimer:
    """A Pomodoro state machine driven by an injectable monotonic clock.

    The timer never blocks: :meth:`tick` advances as many phases as the
    elapsed time requires, so a late wakeup (or a suspended daemon) catches up
    cleanly.  Each phase starts exactly when the previous one was scheduled to
    end, keeping long-term drift at zero.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._clock = clock
        self._phase = PomodoroPhase.IDLE
        self._cycle = 0
        self._total_cycles = int(DEFAULT_POMODORO_CYCLES)
        self._work_minutes = float(DEFAULT_POMODORO_WORK_MIN)
        self._break_minutes = float(DEFAULT_POMODORO_BREAK_MIN)
        self._phase_started_at: float | None = None
        self._phase_seconds = 0.0
        self._last_completed_at: float | None = None
        self._last_summary: str | None = None

    # -- read-only state -------------------------------------------------

    @property
    def active(self) -> bool:
        """Whether a work or break interval is currently running."""
        return self._phase in (PomodoroPhase.WORK, PomodoroPhase.BREAK)

    @property
    def phase(self) -> PomodoroPhase:
        """Current phase (never :attr:`PomodoroPhase.COMPLETED`)."""
        return self._phase

    @property
    def cycle(self) -> int:
        """1-based index of the running cycle, or ``0`` when idle."""
        return self._cycle

    @property
    def total_cycles(self) -> int:
        """Number of cycles in the current (or last) configuration."""
        return self._total_cycles

    @property
    def work_minutes(self) -> float:
        """Configured length of one work interval, in minutes."""
        return self._work_minutes

    @property
    def break_minutes(self) -> float:
        """Configured length of one break interval, in minutes."""
        return self._break_minutes

    @property
    def last_completed_at(self) -> float | None:
        """Monotonic timestamp of the last completed session, if any."""
        return self._last_completed_at

    @property
    def last_summary(self) -> str | None:
        """Watch-friendly message of the last completed session, if any."""
        return self._last_summary

    # -- control ---------------------------------------------------------

    def start(
        self,
        work_minutes: float = DEFAULT_POMODORO_WORK_MIN,
        break_minutes: float = DEFAULT_POMODORO_BREAK_MIN,
        cycles: int = DEFAULT_POMODORO_CYCLES,
    ) -> PomodoroEvent:
        """Start (or restart) a session at cycle 1, phase ``WORK``.

        Raises:
            ValueError: if ``work_minutes`` is not positive, ``break_minutes``
                is negative, or ``cycles`` is not an integer ``>= 1``.
        """
        work = _finite_number("work_minutes", work_minutes)
        pause = _finite_number("break_minutes", break_minutes)
        if work <= 0:
            raise ValueError("work_minutes must be positive")
        if pause < 0:
            raise ValueError("break_minutes must be non-negative")
        if isinstance(cycles, bool) or not isinstance(cycles, int):
            raise ValueError("cycles must be an integer")
        if cycles < 1:
            raise ValueError("cycles must be at least 1")

        self._work_minutes = work
        self._break_minutes = pause
        self._total_cycles = cycles
        self._phase = PomodoroPhase.WORK
        self._cycle = 1
        self._phase_started_at = self._clock()
        self._phase_seconds = work * 60.0

        return PomodoroEvent(
            kind="started",
            phase=PomodoroPhase.WORK,
            cycle=1,
            total_cycles=cycles,
            title="Pomodoro",
            message=f"Foco 1/{cycles}: {_format_minutes(work)}",
        )

    def stop(self) -> PomodoroEvent | None:
        """Stop the running timer and return to ``IDLE``.

        Returns ``None`` when no session is active.
        """
        if not self.active:
            return None

        cycle = self._cycle
        total = self._total_cycles
        self._reset()
        return PomodoroEvent(
            kind="stopped",
            phase=PomodoroPhase.IDLE,
            cycle=cycle,
            total_cycles=total,
            title="Parado",
            message="Pomodoro parado",
        )

    # -- clock-driven advancement ---------------------------------------

    def tick(self, now: float | None = None) -> list[PomodoroEvent]:
        """Advance the state machine to ``now`` (defaults to the clock).

        Zero or more events are returned in chronological order.  When several
        phases elapsed since the previous call they are all emitted, and each
        new phase is anchored to the previous phase's scheduled end rather
        than to ``now``.
        """
        current = self._now(now)
        events: list[PomodoroEvent] = []
        while self.active:
            deadline = self.next_deadline()
            if deadline is None or current < deadline:
                break
            if self._phase is PomodoroPhase.WORK:
                events.append(self._finish_work(deadline))
            else:
                events.append(self._finish_break(deadline))
        return events

    def next_deadline(self) -> float | None:
        """Monotonic timestamp of the next transition, or ``None`` if idle."""
        if not self.active or self._phase_started_at is None:
            return None
        return self._phase_started_at + self._phase_seconds

    def seconds_remaining(self, now: float | None = None) -> float:
        """Seconds left in the current phase; ``0.0`` when idle."""
        deadline = self.next_deadline()
        if deadline is None:
            return 0.0
        return max(0.0, deadline - self._now(now))

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot for ``watchd``/``watch``.

        Keys: ``active``, ``phase``, ``cycle``, ``total_cycles``,
        ``work_minutes``, ``break_minutes``, ``remaining_seconds`` and
        ``next_transition_in_seconds`` (``None`` when idle).
        """
        current = self._now(now)
        deadline = self.next_deadline()
        return {
            "active": self.active,
            "phase": self._phase.value,
            "cycle": self._cycle,
            "total_cycles": self._total_cycles,
            "work_minutes": self._work_minutes,
            "break_minutes": self._break_minutes,
            "remaining_seconds": round(self.seconds_remaining(current), 3),
            "next_transition_in_seconds": (
                None if deadline is None else round(max(0.0, deadline - current), 3)
            ),
        }

    # -- internals -------------------------------------------------------

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    def _reset(self) -> None:
        self._phase = PomodoroPhase.IDLE
        self._cycle = 0
        self._phase_started_at = None
        self._phase_seconds = 0.0

    def _start_work(self, cycle: int, at: float) -> None:
        self._phase = PomodoroPhase.WORK
        self._cycle = cycle
        self._phase_started_at = at
        self._phase_seconds = self._work_minutes * 60.0

    def _start_break(self, cycle: int, at: float) -> None:
        self._phase = PomodoroPhase.BREAK
        self._cycle = cycle
        self._phase_started_at = at
        self._phase_seconds = self._break_minutes * 60.0

    def _finish_work(self, at: float) -> PomodoroEvent:
        cycle = self._cycle
        total = self._total_cycles

        if cycle < total:
            if self._break_minutes > 0:
                self._start_break(cycle, at)
                return PomodoroEvent(
                    kind="work_done",
                    phase=PomodoroPhase.BREAK,
                    cycle=cycle,
                    total_cycles=total,
                    title="Foco Fim",
                    message=(
                        f"Pausa {cycle}/{total}: "
                        f"{_format_minutes(self._break_minutes)}"
                    ),
                )
            # A zero-length break is skipped entirely.
            self._start_work(cycle + 1, at)
            return PomodoroEvent(
                kind="work_done",
                phase=PomodoroPhase.WORK,
                cycle=cycle + 1,
                total_cycles=total,
                title="Foco Fim",
                message=f"Foco {cycle + 1}/{total}: {_format_minutes(self._work_minutes)}",
            )

        summary = _completion_summary(total)
        self._reset()
        self._last_completed_at = at
        self._last_summary = summary
        return PomodoroEvent(
            kind="completed",
            phase=PomodoroPhase.COMPLETED,
            cycle=cycle,
            total_cycles=total,
            title="Concluido",
            message=summary,
        )

    def _finish_break(self, at: float) -> PomodoroEvent:
        next_cycle = self._cycle + 1
        total = self._total_cycles
        self._start_work(next_cycle, at)
        return PomodoroEvent(
            kind="break_done",
            phase=PomodoroPhase.WORK,
            cycle=next_cycle,
            total_cycles=total,
            title="Pausa Fim",
            message=f"Foco {next_cycle}/{total}: {_format_minutes(self._work_minutes)}",
        )


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _finite_number(name: str, value: float) -> float:
    """Coerce ``value`` to a finite float, raising ``ValueError`` otherwise."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _format_minutes(minutes: float) -> str:
    """Format a duration compactly for the watch (``25m``, ``30s``, ``1m30s``)."""
    if minutes <= 0:
        return "0s"
    total_seconds = max(1, round(minutes * 60.0))
    if total_seconds < 60:
        return f"{total_seconds}s"
    if total_seconds % 60 == 0:
        return f"{total_seconds // 60}m"
    return f"{total_seconds // 60}m{total_seconds % 60}s"


def _completion_summary(cycles: int) -> str:
    """Portuguese completion message, singular for a single cycle."""
    if cycles == 1:
        return "1 ciclo feito!"
    return f"{cycles} ciclos feitos!"
