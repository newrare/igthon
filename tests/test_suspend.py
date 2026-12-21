"""Tests for the host-suspend detector (src/core/suspend.py)."""

from __future__ import annotations

import pytest

from src.core.suspend import SuspendWatch, format_duration


class _Clocks:
    """Hand-driven wall and monotonic clocks."""

    def __init__(self) -> None:
        self.wall = 1_000_000.0
        self.monotonic = 500.0

    def run(self, seconds: float) -> None:
        """The process runs: both clocks advance."""
        self.wall += seconds
        self.monotonic += seconds

    def suspend(self, seconds: float) -> None:
        """The host sleeps: only the wall clock advances."""
        self.wall += seconds

    def watch(self, **kwargs: float) -> SuspendWatch:
        return SuspendWatch(
            wall_clock=lambda: self.wall,
            monotonic_clock=lambda: self.monotonic,
            **kwargs,
        )


def test_no_suspend_reports_zero() -> None:
    clocks = _Clocks()
    watch = clocks.watch()
    clocks.run(60)
    assert watch.check() == 0.0


def test_suspend_is_measured_without_the_running_time() -> None:
    clocks = _Clocks()
    watch = clocks.watch()
    clocks.run(20)
    clocks.suspend(234)
    clocks.run(40)
    assert watch.check() == pytest.approx(234)


def test_consecutive_suspends_add_up_until_the_next_check() -> None:
    clocks = _Clocks()
    watch = clocks.watch()
    for _ in range(3):
        clocks.suspend(900)
        clocks.run(3)  # a DarkWake: the process thaws for a few seconds
    assert watch.check() == pytest.approx(2700)


def test_check_restarts_the_measure() -> None:
    clocks = _Clocks()
    watch = clocks.watch()
    clocks.suspend(120)
    assert watch.check() == pytest.approx(120)
    clocks.run(60)
    assert watch.check() == 0.0


def test_gap_below_the_threshold_is_ignored() -> None:
    clocks = _Clocks()
    watch = clocks.watch(min_gap_seconds=30.0)
    clocks.run(60)
    clocks.suspend(5)  # NTP step or scheduling jitter
    assert watch.check() == 0.0


def test_wall_clock_stepping_back_is_ignored() -> None:
    clocks = _Clocks()
    watch = clocks.watch()
    clocks.run(60)
    clocks.wall -= 3600
    assert watch.check() == 0.0


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0s"), (45, "45s"), (234, "3m54s"), (3600, "1h00m"), (7620, "2h07m")],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected
