"""Host-suspend detection.

The bot runs on a laptop. When the machine sleeps (lid closed, battery) the whole
process is frozen: no job runs, no stop is trailed, and the open positions are
protected only by their broker-side stops. On resume the first calls find no
network yet, so the only trace used to be a burst of DNS errors that said nothing
about the cause.

The monotonic clock does not tick while the host is suspended (``mach_absolute_time``
on macOS, ``CLOCK_MONOTONIC`` on Linux) but the wall clock does. The gap between
the two, measured from one check to the next, is the time spent frozen.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class SuspendWatch:
    """Measures how long the process was frozen between two checks."""

    def __init__(
        self,
        *,
        min_gap_seconds: float = 30.0,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start watching from now.

        Args:
            min_gap_seconds: Shortest freeze worth reporting. Smaller gaps are
                clock adjustments (NTP) or scheduling jitter, not a suspend.
            wall_clock: Source of wall-clock seconds (injectable for tests).
            monotonic_clock: Source of monotonic seconds (injectable for tests).
        """
        self._min_gap = min_gap_seconds
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._wall = wall_clock()
        self._monotonic = monotonic_clock()

    def check(self) -> float:
        """Seconds the host was suspended since the previous check.

        Returns ``0.0`` when the gap is below ``min_gap_seconds``. Each call
        restarts the measure, so consecutive suspends add up until the next
        check and are then reported once.
        """
        wall = self._wall_clock()
        monotonic = self._monotonic_clock()
        gap = (wall - self._wall) - (monotonic - self._monotonic)
        self._wall = wall
        self._monotonic = monotonic
        return gap if gap >= self._min_gap else 0.0


def format_duration(seconds: float) -> str:
    """Compact human duration: ``45s``, ``3m54s``, ``2h07m``."""
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"
