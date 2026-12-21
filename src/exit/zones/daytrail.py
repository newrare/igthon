"""Day trailing stop — one fixed distance behind the best price, out at day's end.

The simplest exit a day trade can have, and the one the ``open_morningline``
rule was measured with:

1. **Trail from the first tick.** The stop follows the best close-out price
   reached since the open (highest bid for a BUY, lowest offer for a SELL) at a
   **fixed** distance: the one the position opened with
   (:attr:`~src.exit.zones.base.StopContext.open_stop_distance`, 2 ATR15 under
   ``stop_day``). No target, no break-even step, no tightening: the stop only
   moves when the market makes a new best price.
2. **Out at the day's end.** At :attr:`DayTrailParams.day_end_utc` (20:00 UTC)
   on the day of the open the position is closed, whatever its result.

The same updater is registered in **all four** zones: the rule does not depend
on where the price sits relative to break-even, so the four ``CLOSE_ZONE*``
selectors take ``daytrail`` together.

The distance is **frozen at open**, not re-measured on the live ATR. Replayed on
the archive (2026-12-02, W24–W48, 161 trades), re-measuring it every minute
halves the result (+0.07 R per trade against +0.15): the ATR swells exactly
when the market runs, which gives the gain back. A position with no recorded
opening stop (adopted, legacy) falls back on
:data:`~src.stops.stop_day.DAY_STOP_ATR_K` live quarter-hour ATRs.

The stop is pushed to the broker in steps of :attr:`DayTrailParams.step_ratio`
of the distance (0.1 ATR15 under ``stop_day``), so a slow drift does not send
one order a minute. Measured on the same replay: no difference (+0.146 R
against +0.149 R).

.. warning::

   **Not an edge on its own.** With a random side the same exit loses the cost
   of the trade (−0.04 R per trade, 972 market days). It reshapes the day —
   small losses, a few large gains — without moving the mean; see
   ``docs/strategies/open_morningline.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

from src.core.indicators import estimated_timeframe_atr
from src.exit.zones.base import StopContext, StopUpdater, ZoneDecision
from src.stops.stop_day import DAY_STOP_ATR_K
from src.stops.stop_far import FAR_STOP_BAR_MINUTES

#: ``reason_close`` written when the day's end closes the position.
DAY_END_CLOSE_REASON = "day_end"


@dataclass(frozen=True)
class DayTrailParams:
    """Shaping constants of the day trailing stop."""

    #: Smallest advance worth an order, as a fraction of the trailing distance.
    step_ratio: float = 0.05
    #: UTC time at which the position is closed, on the day it opened.
    day_end_utc: time = time(20, 0)
    #: Fallback distance, in live quarter-hour ATRs, for a position whose
    #: opening stop distance is unknown.
    fallback_atr_k: float = DAY_STOP_ATR_K
    bar_minutes: int = FAR_STOP_BAR_MINUTES
    atr_period: int = 14


def _as_utc(moment: datetime) -> datetime:
    """``moment`` in UTC; a naive value is read as already being UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


@dataclass
class DayTrailStop(StopUpdater):
    """Trail the best price at the opening stop distance; close at day's end."""

    name = "daytrail"

    params: DayTrailParams = field(default_factory=DayTrailParams)

    def day_is_over(self, ctx: StopContext) -> bool:
        """True once the market has printed the day-end minute.

        The clock is the feed's own: a one-minute candle stamped ``t`` is
        complete at ``t + 1 min``, so the replay engine and the live bot read the
        same instant. The day is the one the position opened on; a position
        opened after that day's end runs until the next one.
        """
        buf = ctx.full_buf if ctx.full_buf is not None else ctx.buf
        last = buf.last
        if last is None:
            return False
        now = _as_utc(last.timestamp) + timedelta(minutes=1)
        opened = _as_utc(ctx.opened_at) if ctx.opened_at is not None else None
        day = (opened or now).date()
        end = datetime.combine(day, self.params.day_end_utc, tzinfo=UTC)
        if opened is not None and opened >= end:
            end += timedelta(days=1)
        return now >= end

    def trailing_distance(self, ctx: StopContext) -> float:
        """Distance kept behind the best price, in price units (0 = unknown)."""
        if ctx.open_stop_distance > 0:
            return ctx.open_stop_distance
        buf = ctx.full_buf if ctx.full_buf is not None else ctx.buf
        atr15 = estimated_timeframe_atr(
            list(buf.candles), self.params.bar_minutes, self.params.atr_period
        )
        return self.params.fallback_atr_k * atr15

    def propose(self, ctx: StopContext) -> float | None:
        distance = self.trailing_distance(ctx)
        if distance <= 0:
            return None
        # Best close-out price since the open, in favourable space (rising =
        # profit on either side): the live price and the extreme of every candle
        # recorded since the open — the bid high for a BUY, the offer low for a
        # SELL. ``ctx.buf`` is already bounded to the open by the close profile.
        best = ctx.favourable(ctx.current_price)
        for candle in ctx.buf.candles:
            extreme = candle.offer_low if ctx.sign < 0 else candle.bid_high
            best = max(best, ctx.favourable(extreme))
        level = best - distance
        if ctx.level_follower > 0:
            follower = ctx.favourable(ctx.level_follower)
            if level < follower + self.params.step_ratio * distance:
                return None  # not a new best, or not yet worth an order
        return ctx.absolute(level)

    def decide(self, ctx: StopContext) -> ZoneDecision:
        if self.day_is_over(ctx):
            return ZoneDecision(close_reason=DAY_END_CLOSE_REASON)
        return ZoneDecision(stop_level=self.propose(ctx))
