"""Cross-epic ranker — at 09:45 Paris, follow the straightest morning lines.

The "plan A" day trade: once a day, at 09:45 Paris, look at the last 105 minutes
of every market (08:00 → 09:45), keep the ones that traced a **straight line**,
open the three straightest in the direction of their line, and let the
``daytrail`` close profile follow them with a fixed trailing stop until 20:00
UTC. Quality over quantity: three trades a day at most, none on a day with no
clean line.

1. **One instant.** :meth:`evaluate` is silent outside the
   :attr:`open_start`–:attr:`open_end` window (the candles stamped 09:44 to
   09:46 Paris). Like the 10:00 basket, the choice waits one minute for the
   candle wave to land (:attr:`settle_minutes`), so the orders go out at about
   09:46.
2. **A straight line.** The mid closes of the last :attr:`line_minutes` are
   fitted with a least-squares line; the market qualifies when the fit explains
   at least :attr:`min_r2` of the variance (R² ≥ 0.6). The side follows the
   slope: BUY a rising line, SELL a falling one. R² is the score, so the
   ranking is "straightest first".
3. **A cheap market.** The spread must be at most :attr:`max_spread_atr`
   quarter-hour ATRs. A hard gate, not a preference: a dear market is not
   opened even when nothing else qualifies.
4. **Three at most.** ``concurrent_positions`` caps the day at the three
   straightest lines, and ``one_series_per_day`` keeps the selector shut once
   anything has been opened today.
5. **Equal weights.** :meth:`filter_by_risk` prices every candidate in euros
   (its ``stop_day`` stop at the minimum deal size) and sets the quantity
   multiplier that brings the trade to :attr:`trade_risk_eur`.

Pair it with ``STOP_STRATEGY=stop_day`` and ``daytrail`` in the four
``CLOSE_ZONE*`` selectors, and with ``ALLOW_RECOVERY_REVERT=false`` (reversing
a stopped trade was measured at −0.19 ATR15 per reversal).

.. warning::

   **Not a proven edge.** Replayed on the archive (2026-12-02, W24–W48, 119
   business days) in the form the bot can run — entry at 09:46, no knowledge of
   the afternoon, three trades a day: 143 trades, +0.11 R per trade, day-clustered
   t 1.23 (p 0.09). Two days (2026-11-03 and 11-04) carry 9 of the 16 R, and the
   same rule opened one minute earlier or later gives +0.15 to +0.11 R. With a
   random side the same exit loses 0.04 R per trade. This module exists to
   measure the rule on new data, in demo.

Documented in ``docs/strategies/open_morningline.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from src.core.indicators import estimated_timeframe_atr, linear_regression
from src.entry.base import EntryIntent, EntryStrategy
from src.feed.price_buffer import Candle, EpicBuffer
from src.stops.stop_far import FAR_STOP_BAR_MINUTES

logger = logging.getLogger(__name__)

PARIS = ZoneInfo("Europe/Paris")


@dataclass
class OpenMorningLine(EntryStrategy):
    """At 09:45 Paris, open the three straightest morning lines, their way."""

    name = "open_morningline"
    cross_epic_selection = True
    emits_shorts = True  # a falling line is sold, a rising one bought

    # Rolling-selection constants (read by the scheduler). One decision a day,
    # three trades at most; the book need not be flat (a position left from the
    # day before only takes one of the three slots).
    concurrent_positions = 3
    wallet_bounded = False
    open_cooldown_minutes = 0
    require_flat_book = False
    one_series_per_day = True
    wallet_reserve = 0.10
    # "The three straightest" needs a pool to choose from.
    min_participation_ratio = 0.5
    min_participation_count = 10
    # Opt into the money-side hook (:meth:`filter_by_risk`).
    uses_risk_ladder = True

    # --- Timing (Europe/Paris wall clock, read on the candle stamps) ----------
    # A candle stamped 09:44 is complete at 09:45: it is the first one the rule
    # may be read on. The window stays open two more minutes for a pass that ran
    # late; past it the day is skipped.
    open_start: time = time(9, 44)
    open_end: time = time(9, 47)
    # Same wait as the 10:00 basket: the choice is made once a candidate holds
    # the next minute, so every market has delivered its in-window candle.
    settle_minutes: int = 1

    # --- The line -------------------------------------------------------------
    line_minutes: int = 105  # 08:00 → 09:45
    min_line_candles: int = 61  # a market quoted < 1 h in the window is skipped
    min_r2: float = 0.6

    # --- Scale and cost -------------------------------------------------------
    bar_minutes: int = FAR_STOP_BAR_MINUTES  # ATR15, the unit of ``stop_day``
    atr_period: int = 14
    max_spread_atr: float = 0.25  # spread ceiling, in quarter-hour ATRs

    # --- Weight (see :meth:`filter_by_risk`) ----------------------------------
    # Euro risk each trade is brought to, measured at its ``stop_day`` stop. At
    # the minimum deal size that stop costs 10 € (gold) to 630 € (Nikkei), 98 €
    # at the median (archive W24–W48, 234 trades): 200 € is the smallest target
    # that fits 97 % of them.
    trade_risk_eur: float = 200.0
    # A trade can only be scaled up, by whole multiples of the minimum deal
    # size: a market already above this multiple of the target is left out.
    max_trade_risk_ratio: float = 1.5
    # Largest multiple of the minimum deal size a trade may take (gold needs 13
    # at its usual 15 € of risk).
    max_size_multiple: int = 20

    @property
    def max_position_risk_eur(self) -> float:
        """Order-time ceiling: twice the target, spread and cushion included."""
        return 2.0 * self.trade_risk_eur

    @property
    def warmup(self) -> int:
        return self.min_line_candles + 1

    @classmethod
    def from_settings(cls, settings) -> OpenMorningLine:
        # All parameters are constants of this class (the dataclass field
        # defaults above), so the strategy builds from those and ignores
        # ``settings``.
        return cls()

    def in_open_window(self, moment: datetime) -> bool:
        """True when a candle stamped ``moment`` belongs to the decision window."""
        local = moment.astimezone(PARIS).time()
        return self.open_start <= local < self.open_end

    def is_settled(self, ranked: list[tuple[EntryIntent, EpicBuffer]]) -> bool:
        """True once a candidate holds the candle after the first of the window."""
        stamps = [buf.candles[-1].timestamp for _, buf in ranked if buf.candles]
        if not stamps:
            return False
        newest = max(stamps).astimezone(PARIS)
        opening = datetime.combine(newest.date(), self.open_start, tzinfo=PARIS)
        return newest >= opening + timedelta(minutes=self.settle_minutes)

    def _line(self, candles: list[Candle]) -> list[Candle]:
        """The candles of the last :attr:`line_minutes`, the last one included."""
        start = candles[-1].timestamp - timedelta(minutes=self.line_minutes)
        return [c for c in candles if c.timestamp > start]

    def evaluate(self, epic: str, buf: EpicBuffer) -> EntryIntent | None:
        candles = list(buf.candles)
        if len(candles) < self.warmup:
            return None
        last = candles[-1]
        if not self.in_open_window(last.timestamp):
            return None  # the day is decided at 09:45 and at no other time

        line = self._line(candles)
        if len(line) < self.min_line_candles:
            return None

        atr15 = estimated_timeframe_atr(candles, self.bar_minutes, self.atr_period)
        if atr15 <= 0 or last.bid_close <= 0 or last.spread <= 0:
            return None  # no volatility or no price: no stop can be sized
        cost = last.spread / atr15
        if cost > self.max_spread_atr:
            logger.debug(
                "Morning line %s rejected: spread %.2f ATR15 > %.2f",
                epic,
                cost,
                self.max_spread_atr,
            )
            return None

        fit = linear_regression([c.mid_close for c in line])
        if fit.slope == 0 or fit.r_squared < self.min_r2:
            logger.debug(
                "Morning line %s rejected: R²=%.2f < %.2f",
                epic,
                fit.r_squared,
                self.min_r2,
            )
            return None
        direction = "BUY" if fit.slope > 0 else "SELL"
        logger.debug(
            "Morning line %s: %s R²=%.2f (move %+.2f ATR15, spread %.2f ATR15, "
            "%d candles)",
            epic,
            direction,
            fit.r_squared,
            fit.slope * (len(line) - 1) / atr15,
            cost,
            len(line),
        )
        return EntryIntent(epic=epic, direction=direction, score=fit.r_squared)

    def filter_ranked(
        self, ranked: list[tuple[EntryIntent, EpicBuffer]]
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Keep the ranking (straightest first) once the candle wave has landed.

        Nothing is kept while the newest candidate candle is still the first of
        the window (:meth:`is_settled`): the ranking would only see the markets
        whose candle happened to land before the selection tick, and the day's
        single decision would be taken on a partial pool.
        """
        if not self.is_settled(ranked):
            logger.info(
                "Morning line: %d candidate(s) on the first in-window candle — "
                "waiting for the candle wave to land before choosing",
                len(ranked),
            )
            return []
        logger.info(
            "Morning line ranking: %d straight line(s) (R² ≥ %.2f, spread ≤ %.2f "
            "ATR15), best %s R²=%.2f",
            len(ranked),
            self.min_r2,
            self.max_spread_atr,
            ranked[0][0].epic,
            ranked[0][0].score,
        )
        return ranked

    def filter_by_risk(
        self,
        ranked: list[tuple[EntryIntent, EpicBuffer]],
        *,
        risks: Mapping[str, float | None],
        realised_today: float,
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Weigh every candidate: equal euro risk per trade, or left out.

        ``risks`` gives each candidate's euro loss at its stop for one minimum
        deal size. The trade is brought to :attr:`trade_risk_eur` by a whole
        quantity multiplier (``EntryIntent.size_hint``), the nearest one, never
        below one. A candidate is dropped when no multiplier can put it level
        with the others: its risk is unknown, it is above
        :attr:`max_trade_risk_ratio` times the target at the minimum size, or it
        would need more than :attr:`max_size_multiple` minimum sizes.

        The order of ``ranked`` is preserved; ``realised_today`` is not used.
        """
        ceiling = self.max_trade_risk_ratio * self.trade_risk_eur
        kept: list[tuple[EntryIntent, EpicBuffer]] = []
        for item in ranked:
            intent = item[0]
            risk = risks.get(intent.epic)
            if not risk or risk <= 0:
                logger.info(
                    "Morning line: skipping %s — euro risk unknown", intent.epic
                )
                continue
            if risk > ceiling:
                logger.info(
                    "Morning line: skipping %s — %.0f € at the minimum size, "
                    "above the %.0f € a trade may weigh",
                    intent.epic,
                    risk,
                    ceiling,
                )
                continue
            multiple = max(1, round(self.trade_risk_eur / risk))
            if multiple > self.max_size_multiple:
                logger.info(
                    "Morning line: skipping %s — %.0f € at the minimum size would "
                    "need x%d, above the x%d a trade may take",
                    intent.epic,
                    risk,
                    multiple,
                    self.max_size_multiple,
                )
                continue
            intent.size_hint = float(multiple)
            kept.append(item)
        return kept
