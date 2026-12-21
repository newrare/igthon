"""Day stop — a working stop two quarter-hour ATRs from the market.

Same construction as :class:`~src.stops.stop_far.StopFar` (the ATR is measured
on **15-minute bars**, :func:`~src.core.indicators.estimated_timeframe_atr`),
at a quarter of its distance: 2 ATR15 instead of 8. Where the far stop only caps
a market that runs away, this one is the stop the trade is managed with — it is
the distance the ``daytrail`` zone updater then keeps behind the best price
(:mod:`src.exit.zones.daytrail`).

The distance is measured from the **close-out price**: under the bid for a BUY,
above the offer for a SELL, so the spread is not part of it on either side.

Measured with the ``open_morningline`` replay (2026-12-02, archive W24–W48):
the 2 ATR15 stop is the one the rule was simulated with; no other distance was
tuned for it. See ``docs/strategies/open_morningline.md``.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.stops.stop_far import StopFar

#: Distance of the day stop, in quarter-hour ATRs. ``daytrail`` falls back on
#: this figure for a position whose opening stop is unknown: keep the two in step.
DAY_STOP_ATR_K = 2.0


@dataclass
class StopDay(StopFar):
    """Initial stop ``stop_atr_k`` quarter-hour ATRs from the close-out price."""

    name = "stop_day"

    stop_atr_k: float = DAY_STOP_ATR_K

    @classmethod
    def from_settings(cls, settings) -> StopDay:
        # Parameters are constants of this class (the field defaults), so the
        # policy builds from those and ignores ``settings``.
        return cls()
