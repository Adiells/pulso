"""Deterministic unit tests for :mod:`watchctl.pomodoro`.

The suite uses an injected fake clock, so no test sleeps or depends on wall
time.  Run with either runner::

    python3 -m unittest tests/test_pomodoro.py -v
    pytest tests/test_pomodoro.py
"""

from __future__ import annotations

import json
import unittest

from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
)
from watchctl.pomodoro import PomodoroEvent, PomodoroPhase, PomodoroTimer


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class PomodoroTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.timer = PomodoroTimer(clock=self.clock)

    def assert_event(
        self,
        event: PomodoroEvent,
        *,
        kind: str,
        phase: PomodoroPhase,
        cycle: int,
        total_cycles: int,
        title: str,
        message: str,
    ) -> None:
        self.assertEqual(event.kind, kind)
        self.assertIs(event.phase, phase)
        self.assertEqual(event.cycle, cycle)
        self.assertEqual(event.total_cycles, total_cycles)
        self.assertEqual(event.title, title)
        self.assertEqual(event.message, message)


class InitialStateTests(PomodoroTestBase):
    def test_starts_idle_with_defaults(self) -> None:
        self.assertFalse(self.timer.active)
        self.assertIs(self.timer.phase, PomodoroPhase.IDLE)
        self.assertEqual(self.timer.cycle, 0)
        self.assertEqual(self.timer.total_cycles, DEFAULT_POMODORO_CYCLES)
        self.assertEqual(self.timer.work_minutes, float(DEFAULT_POMODORO_WORK_MIN))
        self.assertEqual(self.timer.break_minutes, float(DEFAULT_POMODORO_BREAK_MIN))
        self.assertIsNone(self.timer.next_deadline())
        self.assertEqual(self.timer.seconds_remaining(), 0.0)
        self.assertIsNone(self.timer.last_completed_at)
        self.assertIsNone(self.timer.last_summary)
        self.assertEqual(self.timer.tick(), [])

    def test_idle_status_schema(self) -> None:
        status = self.timer.status()
        self.assertEqual(
            set(status),
            {
                "active",
                "phase",
                "cycle",
                "total_cycles",
                "work_minutes",
                "break_minutes",
                "remaining_seconds",
                "next_transition_in_seconds",
            },
        )
        self.assertEqual(
            status,
            {
                "active": False,
                "phase": "idle",
                "cycle": 0,
                "total_cycles": DEFAULT_POMODORO_CYCLES,
                "work_minutes": float(DEFAULT_POMODORO_WORK_MIN),
                "break_minutes": float(DEFAULT_POMODORO_BREAK_MIN),
                "remaining_seconds": 0.0,
                "next_transition_in_seconds": None,
            },
        )

    def test_stop_when_idle_returns_none(self) -> None:
        self.assertIsNone(self.timer.stop())
        self.assertFalse(self.timer.active)


class ValidationTests(PomodoroTestBase):
    def test_rejects_non_positive_work(self) -> None:
        for value in (0, -1, 0.0, -0.5):
            with self.subTest(work=value), self.assertRaises(ValueError):
                self.timer.start(work_minutes=value)

    def test_rejects_negative_break(self) -> None:
        for value in (-1, -0.001):
            with self.subTest(break_minutes=value), self.assertRaises(ValueError):
                self.timer.start(break_minutes=value)

    def test_rejects_bad_cycle_counts(self) -> None:
        for value in (0, -1, 1.5, "4", True):
            with self.subTest(cycles=value), self.assertRaises(ValueError):
                self.timer.start(cycles=value)

    def test_rejects_non_finite_values(self) -> None:
        for value in (float("nan"), float("inf")):
            with self.subTest(work=value), self.assertRaises(ValueError):
                self.timer.start(work_minutes=value)
            with self.subTest(break_minutes=value), self.assertRaises(ValueError):
                self.timer.start(break_minutes=value)

    def test_failed_start_leaves_timer_idle(self) -> None:
        with self.assertRaises(ValueError):
            self.timer.start(work_minutes=0)
        self.assertFalse(self.timer.active)
        self.assertIsNone(self.timer.next_deadline())

    def test_zero_break_is_allowed(self) -> None:
        event = self.timer.start(work_minutes=1, break_minutes=0, cycles=2)
        self.assertEqual(event.kind, "started")
        self.assertTrue(self.timer.active)


class MultiCycleRunTests(PomodoroTestBase):
    """Two cycles of 1 minute work / 30 seconds break."""

    def setUp(self) -> None:
        super().setUp()
        self.t0 = self.clock.now
        self.started = self.timer.start(
            work_minutes=1,
            break_minutes=0.5,
            cycles=2,
        )

    def test_start_event_and_deadline(self) -> None:
        self.assert_event(
            self.started,
            kind="started",
            phase=PomodoroPhase.WORK,
            cycle=1,
            total_cycles=2,
            title="Pomodoro",
            message="Foco 1/2: 1m",
        )
        self.assertTrue(self.timer.active)
        self.assertEqual(self.timer.next_deadline(), self.t0 + 60)
        self.assertEqual(self.timer.seconds_remaining(), 60.0)
        self.assertEqual(
            self.timer.status()["next_transition_in_seconds"],
            60.0,
        )

    def test_no_events_before_deadline(self) -> None:
        self.clock.advance(59.999)
        self.assertEqual(self.timer.tick(), [])
        self.assertIs(self.timer.phase, PomodoroPhase.WORK)
        self.assertAlmostEqual(self.timer.seconds_remaining(), 0.001)

    def test_full_two_cycle_flow(self) -> None:
        # Work 1 ends exactly at t0 + 60 -> break 1.
        self.clock.now = self.t0 + 60
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="work_done",
            phase=PomodoroPhase.BREAK,
            cycle=1,
            total_cycles=2,
            title="Foco Fim",
            message="Pausa 1/2: 30s",
        )
        self.assertEqual(self.timer.next_deadline(), self.t0 + 90)
        self.assertEqual(self.timer.seconds_remaining(), 30.0)

        # Ticking again without time passing must be a no-op.
        self.assertEqual(self.timer.tick(), [])

        # Break 1 ends -> work 2.
        self.clock.now = self.t0 + 90
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="break_done",
            phase=PomodoroPhase.WORK,
            cycle=2,
            total_cycles=2,
            title="Pausa Fim",
            message="Foco 2/2: 1m",
        )
        self.assertEqual(self.timer.next_deadline(), self.t0 + 150)

        # Work 2 (the last one) ends -> completed, no trailing break.
        self.clock.now = self.t0 + 150
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="completed",
            phase=PomodoroPhase.COMPLETED,
            cycle=2,
            total_cycles=2,
            title="Concluido",
            message="2 ciclos feitos!",
        )
        self.assertFalse(self.timer.active)
        self.assertIs(self.timer.phase, PomodoroPhase.IDLE)
        self.assertIsNone(self.timer.next_deadline())
        self.assertEqual(self.timer.seconds_remaining(), 0.0)
        self.assertEqual(self.timer.last_completed_at, self.t0 + 150)
        self.assertEqual(self.timer.last_summary, "2 ciclos feitos!")
        self.assertEqual(self.timer.tick(), [])

    def test_catches_up_through_multiple_phases(self) -> None:
        # A single late wakeup far past every deadline must replay every
        # transition, anchored to the scheduled ends (60 / 120 / 180).
        self.clock.now = self.t0 + 1_000
        events = self.timer.tick()
        self.assertEqual(
            [(e.kind, e.phase, e.cycle) for e in events],
            [
                ("work_done", PomodoroPhase.BREAK, 1),
                ("break_done", PomodoroPhase.WORK, 2),
                ("completed", PomodoroPhase.COMPLETED, 2),
            ],
        )
        self.assertEqual(self.timer.last_completed_at, self.t0 + 150)
        self.assertFalse(self.timer.active)

    def test_status_while_active(self) -> None:
        self.clock.advance(15)
        status = self.timer.status()
        self.assertEqual(status["active"], True)
        self.assertEqual(status["phase"], "work")
        self.assertEqual(status["cycle"], 1)
        self.assertEqual(status["total_cycles"], 2)
        self.assertEqual(status["work_minutes"], 1.0)
        self.assertEqual(status["break_minutes"], 0.5)
        self.assertEqual(status["remaining_seconds"], 45.0)
        self.assertEqual(status["next_transition_in_seconds"], 45.0)
        json.dumps(status)  # must not raise

    def test_status_after_completion(self) -> None:
        self.clock.now = self.t0 + 150
        self.timer.tick()
        status = self.timer.status()
        self.assertEqual(status["active"], False)
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["cycle"], 0)
        self.assertEqual(status["total_cycles"], 2)
        self.assertEqual(status["remaining_seconds"], 0.0)
        self.assertIsNone(status["next_transition_in_seconds"])
        json.dumps(status)

    def test_event_as_dict(self) -> None:
        self.assertEqual(
            self.started.as_dict(),
            {
                "kind": "started",
                "phase": "work",
                "cycle": 1,
                "total_cycles": 2,
                "title": "Pomodoro",
                "message": "Foco 1/2: 1m",
            },
        )
        json.dumps(self.started.as_dict())


class SingleCycleTests(PomodoroTestBase):
    def test_single_cycle_completes_without_trailing_break(self) -> None:
        t0 = self.clock.now
        event = self.timer.start(work_minutes=1, break_minutes=5, cycles=1)
        self.assert_event(
            event,
            kind="started",
            phase=PomodoroPhase.WORK,
            cycle=1,
            total_cycles=1,
            title="Pomodoro",
            message="Foco 1/1: 1m",
        )

        self.clock.now = t0 + 60
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="completed",
            phase=PomodoroPhase.COMPLETED,
            cycle=1,
            total_cycles=1,
            title="Concluido",
            message="1 ciclo feito!",
        )
        self.assertFalse(self.timer.active)
        self.assertIsNone(self.timer.next_deadline())


class ZeroBreakTests(PomodoroTestBase):
    def test_zero_break_jumps_straight_to_next_work(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, break_minutes=0, cycles=2)
        self.assertEqual(self.timer.next_deadline(), t0 + 60)

        self.clock.now = t0 + 60
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="work_done",
            phase=PomodoroPhase.WORK,
            cycle=2,
            total_cycles=2,
            title="Foco Fim",
            message="Foco 2/2: 1m",
        )
        self.assertIs(self.timer.phase, PomodoroPhase.WORK)
        self.assertEqual(self.timer.next_deadline(), t0 + 120)

        self.clock.now = t0 + 120
        events = self.timer.tick()
        self.assertEqual(len(events), 1)
        self.assert_event(
            events[0],
            kind="completed",
            phase=PomodoroPhase.COMPLETED,
            cycle=2,
            total_cycles=2,
            title="Concluido",
            message="2 ciclos feitos!",
        )

    def test_zero_break_catches_up_in_one_tick(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, break_minutes=0, cycles=3)
        self.clock.now = t0 + 60 * 3
        events = self.timer.tick()
        self.assertEqual(
            [(e.kind, e.phase, e.cycle) for e in events],
            [
                ("work_done", PomodoroPhase.WORK, 2),
                ("work_done", PomodoroPhase.WORK, 3),
                ("completed", PomodoroPhase.COMPLETED, 3),
            ],
        )
        self.assertEqual(self.timer.last_completed_at, t0 + 180)


class StopTests(PomodoroTestBase):
    def test_stop_mid_work(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, break_minutes=1, cycles=2)
        self.clock.advance(10)

        event = self.timer.stop()
        assert event is not None
        self.assert_event(
            event,
            kind="stopped",
            phase=PomodoroPhase.IDLE,
            cycle=1,
            total_cycles=2,
            title="Parado",
            message="Pomodoro parado",
        )
        self.assertFalse(self.timer.active)
        self.assertIsNone(self.timer.next_deadline())
        self.assertEqual(self.timer.seconds_remaining(), 0.0)
        self.assertIsNone(self.timer.last_completed_at)
        # Nothing is emitted for a stopped timer, even long after t0.
        self.clock.now = t0 + 10_000
        self.assertEqual(self.timer.tick(), [])

    def test_stop_mid_break(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, break_minutes=1, cycles=2)
        self.clock.now = t0 + 60
        self.timer.tick()
        self.assertIs(self.timer.phase, PomodoroPhase.BREAK)

        self.clock.advance(5)
        event = self.timer.stop()
        assert event is not None
        self.assertEqual(event.kind, "stopped")
        self.assertIs(event.phase, PomodoroPhase.IDLE)
        self.assertEqual(event.cycle, 1)
        self.assertFalse(self.timer.active)

    def test_stop_twice_returns_none(self) -> None:
        self.timer.start(work_minutes=1)
        self.assertIsNotNone(self.timer.stop())
        self.assertIsNone(self.timer.stop())

    def test_stop_after_completion_returns_none(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, cycles=1)
        self.clock.now = t0 + 60
        self.timer.tick()
        self.assertIsNone(self.timer.stop())


class RestartTests(PomodoroTestBase):
    def test_restart_while_active_replaces_session(self) -> None:
        self.timer.start(work_minutes=1, break_minutes=1, cycles=2)
        self.clock.advance(30)

        event = self.timer.start(work_minutes=2, break_minutes=0.5, cycles=1)
        self.assert_event(
            event,
            kind="started",
            phase=PomodoroPhase.WORK,
            cycle=1,
            total_cycles=1,
            title="Pomodoro",
            message="Foco 1/1: 2m",
        )
        self.assertEqual(self.timer.cycle, 1)
        self.assertEqual(self.timer.total_cycles, 1)
        self.assertEqual(self.timer.work_minutes, 2.0)
        self.assertEqual(self.timer.break_minutes, 0.5)
        self.assertEqual(self.timer.next_deadline(), self.clock.now + 120)
        self.assertEqual(self.timer.seconds_remaining(), 120.0)

        self.clock.advance(120)
        events = self.timer.tick()
        self.assertEqual([e.kind for e in events], ["completed"])
        self.assertFalse(self.timer.active)

    def test_restart_preserves_completion_history(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, cycles=1)
        self.clock.now = t0 + 60
        self.timer.tick()
        self.assertEqual(self.timer.last_completed_at, t0 + 60)

        self.timer.start(work_minutes=1, cycles=1)
        self.assertEqual(self.timer.last_completed_at, t0 + 60)
        self.assertEqual(self.timer.last_summary, "1 ciclo feito!")


class ExplicitNowTests(PomodoroTestBase):
    def test_tick_and_status_accept_explicit_now(self) -> None:
        t0 = self.clock.now
        self.timer.start(work_minutes=1, cycles=1)

        self.assertEqual(self.timer.tick(now=t0 + 30), [])
        self.assertEqual(self.timer.seconds_remaining(now=t0 + 30), 30.0)
        self.assertEqual(self.timer.status(now=t0 + 30)["remaining_seconds"], 30.0)

        events = self.timer.tick(now=t0 + 60)
        self.assertEqual([e.kind for e in events], ["completed"])
        self.assertEqual(self.timer.last_completed_at, t0 + 60)
        # The injected clock itself never moved.
        self.assertEqual(self.clock.now, t0)


class FormattingTests(PomodoroTestBase):
    def test_sub_minute_work_is_formatted_in_seconds(self) -> None:
        event = self.timer.start(work_minutes=0.5, break_minutes=0, cycles=1)
        self.assertEqual(event.message, "Foco 1/1: 30s")

    def test_fractional_minutes_are_formatted(self) -> None:
        event = self.timer.start(work_minutes=1.5, break_minutes=0, cycles=2)
        self.assertEqual(event.message, "Foco 1/2: 1m30s")

    def test_tiny_positive_duration_never_shows_zero(self) -> None:
        event = self.timer.start(work_minutes=0.001, break_minutes=0, cycles=1)
        self.assertEqual(event.message, "Foco 1/1: 1s")


if __name__ == "__main__":
    unittest.main()
