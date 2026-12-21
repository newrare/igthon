"""Cross-epic ranker — one basket of three unrelated markets, opened from 10:00.

The daily-basket idea: once a day, from 10:00 Paris, pick the three markets
whose morning looks the most promising, keep them as unrelated as the day
allows, open them together behind a far stop (``stop_far``) and let the
``basket`` close profile take the whole book off as soon as it is green enough
— with a review notification at 11:00 when the morning did not pay, and a
close alert at 17:30 if it is still open (the clock never closes it).

The basket is a **ranking, not a pass/fail test on the move**: as long as three
markets can be scored, three are opened. The preferences below decide the order,
not whether the basket happens. The one hard refusal is the cost (rule 2): a
market whose spread is too large to be earned back is not a candidate at all.

1. **Score the morning** — :meth:`evaluate` reads the epic's candles since
   :attr:`morning_start` and scores the move by ``ER × |move| / ATR15``: the
   Kaufman efficiency of the morning path times the size of the move since the
   morning open, in quarter-hour ATRs. A large *and* clean move ranks first; the
   side follows the move (BUY a rising morning, SELL a falling one). Outside the
   :attr:`open_start`–:attr:`open_end` window every epic stays flat.
2. **Cheap markets first, expensive ones never** — a market whose spread is at
   most :attr:`max_spread_atr` quarter-hour ATRs (the measured variant) is
   preferred; a dearer one is only taken when there are not enough cheap ones.
   Above :attr:`max_candidate_spread_atr` the market is not scored at all, not
   even as a spare: the book closes around one ATR15 of gain, so a leg that
   starts more than one ATR15 under water is closed at a loss even when its
   side was right (2026-12-14: Crypto 10 sold, spread 2.6 ATR15, the market fell
   21 points and the leg lost 55 EUR on its 80-point spread).
3. **Variety first** — :meth:`next_pick` fills the basket one market at a
   time, each graded against the markets already in it
   (:func:`~src.core.exposure.relation`). Two markets that are the *same* bet
   are never taken together: a shared currency, two indices, two metals, two
   energies. A new asset class with no known link comes first; an index beside
   a metal, or gold beside a dollar pair, only when nothing better is left; a
   second currency pair or a second agricultural market only when no other
   class has anything left. On top, the morning one-minute returns must
   correlate at most :attr:`max_abs_correlation` (absolute) with every market
   kept, relaxed to :attr:`fallback_abs_correlation` only to fill a short
   basket. A hedge (two correlated markets traded opposite ways) is as
   unwelcome as a duplicate.
4. **Three, as far as the day allows** — the scheduler asks :meth:`next_pick`
   again after every order, so a market the broker or a gate refuses is replaced
   by the best one that still fits the two others.
5. **Equal weights** — :meth:`filter_by_risk` prices every candidate in euros
   (its far stop at the minimum deal size) and sets the quantity multiplier
   that brings the leg to :attr:`leg_risk_eur`. A market that already costs
   more than :attr:`max_leg_risk_ratio` times that at the minimum size cannot
   be matched by the others and is left out.
6. **Settled pool** — :meth:`filter_ranked` keeps nothing on the first
   in-window candle (:attr:`settle_minutes`): the 10:00 candle wave is still
   landing at that tick, so the ranking would only see the first few markets.
7. **One series a day** — ``require_flat_book`` opens the three in one pass and
   ``one_series_per_day`` keeps the selector shut for the rest of the day once
   anything has been opened, so a basket closed at 10:05 is not followed by a
   second one at 10:06.

The quarter-hour ATR comes from :func:`~src.core.indicators.estimated_timeframe_atr`:
the buffer only holds today's candles, so after a late start (or on a market that
opened at 09:00) there are too few 15-minute bars at 10:00 and the scaled
one-minute ATR stands in.

.. warning::

   **Not an edge.** Measured on the daily-basket replay (2026-10-23, W24–W42,
   54 usable days): no selection of this kind beats a coin flip on the same
   three markets (best z = +1.61 over 96 variants). Closing the book at +1 ATR15
   gave +0.14 ATR15 per day, not significant. The variety and weight rules
   were replayed on 2026-11-20 against the previous selection: no measurable
   difference in the result (see the strategy document).

Documented in ``docs/strategies/open_basket.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from src.core.exposure import ALIKE, LINKED, SAME, UNRELATED, exposure_of, relation
from src.core.indicators import efficiency_ratio, estimated_timeframe_atr
from src.core.similarity import shape_correlation, shape_signature
from src.entry.base import EntryIntent, EntryStrategy
from src.feed.price_buffer import Candle, EpicBuffer
from src.stops.stop_far import FAR_STOP_BAR_MINUTES

logger = logging.getLogger(__name__)

PARIS = ZoneInfo("Europe/Paris")


@dataclass
class OpenBasket(EntryStrategy):
    """From 10:00 Paris, open the three best-ranked unrelated morning moves."""

    name = "open_basket"
    cross_epic_selection = True
    emits_shorts = True  # a falling morning is sold, a rising one bought

    # Rolling-selection constants (read by the scheduler). The portfolio model is
    # "one basket of three a day": count-bounded at three, opened in one pass, no
    # new basket while one is open nor once the day has had one.
    concurrent_positions = 3
    wallet_bounded = False
    open_cooldown_minutes = 0
    require_flat_book = True
    one_series_per_day = True
    wallet_reserve = 0.10
    # A ranking of three needs a pool several times that size to choose from.
    min_participation_ratio = 0.5
    min_participation_count = 10
    # Opt into the money-side hook (:meth:`filter_by_risk`): the scheduler prices
    # every candidate's far stop in euros, which is what the weights are set on.
    uses_risk_ladder = True

    # --- Timing (Europe/Paris wall clock) ------------------------------------
    open_start: time = time(10, 0)  # first minute the basket may open
    # Last minute: a bot started late still opens the day's basket, up to the
    # basket close's 11:00 review — past it, the day is not worth starting.
    open_end: time = time(11, 0)
    # The basket is not chosen on the first in-window candle: at that tick the
    # 10:00 candle wave is still landing (2026-10-29: the 10:01:00 pass saw the
    # Nikkei's 10:00 candle and none of the 38 others, and opened a basket of
    # one). Waiting until a candidate holds the next minute gives every market a
    # full minute to deliver its first in-window candle.
    settle_minutes: int = 1
    morning_start: time = time(8, 0)  # the morning the move is measured on
    min_morning_candles: int = 60  # a market quoted < 1 h this morning is skipped

    # --- Scale and cost ------------------------------------------------------
    bar_minutes: int = FAR_STOP_BAR_MINUTES  # ATR15: the unit of the whole idea
    atr_period: int = 14
    max_spread_atr: float = 0.25  # preferred spread ceiling, in quarter-hour ATRs
    # Hard ceiling: above it the market is not a candidate, whatever its score
    # and however few markets are left. Variety is read before cost in
    # :meth:`next_pick`, so without it the dearest market of the day joins the
    # basket as soon as the cheap ones are the same bet as a leg already taken.
    max_candidate_spread_atr: float = 1.0

    # --- Independence (see :meth:`next_pick`) --------------------------------
    max_abs_correlation: float = 0.3  # first passes: unrelated
    fallback_abs_correlation: float = 0.6  # last pass, only to fill the basket
    correlation_min_overlap: int = 30  # shared minutes for a correlation to count
    max_skip_lines: int = 5  # "skipping" log lines per pick, best-placed first

    # --- Weight (see :meth:`filter_by_risk`) ---------------------------------
    # Euro risk each leg is brought to, measured at its far stop. Three legs at
    # 400 € carry what the live baskets carried on average at the minimum deal
    # size (1 174 € over the twelve three-leg days of 2026-10-23 → 11-20), split
    # evenly instead of 48 € on gold beside 980 € on USD/JPY.
    leg_risk_eur: float = 400.0
    # A leg can only be scaled up, by whole multiples of the minimum deal size:
    # a market already above this multiple of ``leg_risk_eur`` at the minimum
    # size would weigh more than the two others whatever they do. 1.5 is the
    # rounding band: every leg kept ends between 2/3 and 3/2 of the target.
    max_leg_risk_ratio: float = 1.5
    # Largest multiple of the minimum deal size a leg may take. Gold needs 8 at
    # its usual 50 € of risk; a market asking for more than this is either too
    # small to matter or priced wrong, and is left out rather than dealt large.
    max_size_multiple: int = 12

    @property
    def max_position_risk_eur(self) -> float:
        """Order-time ceiling: twice the target, spread and cushion included.

        A leg is chosen at up to 1.5 times :attr:`leg_risk_eur` on an estimate
        that leaves out the spread and the broker cushion; the order itself is
        refused by the execution layer above this figure.
        """
        return 2.0 * self.leg_risk_eur

    @property
    def warmup(self) -> int:
        return self.min_morning_candles + 1

    @classmethod
    def from_settings(cls, settings) -> OpenBasket:
        # All parameters are constants of this class (the dataclass field
        # defaults above), so the strategy builds from those and ignores
        # ``settings``.
        return cls()

    def _morning(self, candles: list[Candle]) -> list[Candle]:
        """The candles of the last candle's Paris day from :attr:`morning_start`."""
        if not candles:
            return []
        day = candles[-1].timestamp.astimezone(PARIS).date()
        start = datetime.combine(day, self.morning_start, tzinfo=PARIS)
        return [c for c in candles if c.timestamp >= start]

    def _atr15(self, candles: list[Candle]) -> float:
        return estimated_timeframe_atr(candles, self.bar_minutes, self.atr_period)

    def in_open_window(self, moment: datetime) -> bool:
        """True when ``moment`` falls in the Paris opening window."""
        local = moment.astimezone(PARIS).time()
        return self.open_start <= local < self.open_end

    def is_cheap(self, buf: EpicBuffer) -> bool:
        """True when the live spread is within :attr:`max_spread_atr` ATR15."""
        candles = list(buf.candles)
        if not candles:
            return False
        atr15 = self._atr15(candles)
        return atr15 > 0 and candles[-1].spread <= self.max_spread_atr * atr15

    def is_settled(self, ranked: list[tuple[EntryIntent, EpicBuffer]]) -> bool:
        """True once a candidate holds a candle :attr:`settle_minutes` past the open.

        A late start (the window already running) is settled from its first pass.
        """
        stamps = [buf.candles[-1].timestamp for _, buf in ranked if buf.candles]
        if not stamps:
            return False
        newest = max(stamps).astimezone(PARIS)
        opening = datetime.combine(newest.date(), self.open_start, tzinfo=PARIS)
        return newest >= opening + timedelta(minutes=self.settle_minutes)

    def evaluate(self, epic: str, buf: EpicBuffer) -> EntryIntent | None:
        candles = list(buf.candles)
        if len(candles) < self.warmup:
            return None
        last = candles[-1]
        if not self.in_open_window(last.timestamp):
            return None  # the basket is chosen from 10:00 and at no other time

        morning = self._morning(candles)
        if len(morning) < self.min_morning_candles:
            return None

        atr15 = self._atr15(candles)
        if atr15 <= 0 or last.bid_close <= 0 or last.spread <= 0:
            return None  # no volatility or no price: no stop can be sized

        cost = last.spread / atr15
        if cost > self.max_candidate_spread_atr:
            logger.debug(
                "Basket %s rejected: spread %.2f ATR15 > %.2f",
                epic,
                cost,
                self.max_candidate_spread_atr,
            )
            return None  # the spread alone outweighs the book target

        bids = [c.bid_close for c in morning]
        move = (last.bid_close - morning[0].bid_open) / atr15
        if move == 0:
            return None
        er = efficiency_ratio(bids, len(bids) - 1)
        score = er * abs(move)
        direction = "BUY" if move > 0 else "SELL"
        logger.debug(
            "Basket %s: %s score=%.3f (ER=%.2f move=%+.2f ATR15, spread %.2f "
            "ATR15, %d morning candles)",
            epic,
            direction,
            score,
            er,
            move,
            cost,
            len(morning),
        )
        return EntryIntent(epic=epic, direction=direction, score=score)

    def filter_ranked(
        self, ranked: list[tuple[EntryIntent, EpicBuffer]]
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Order the ranking for the basket: cheap markets first, then score.

        ``ranked`` arrives best score first. Cheap markets (:meth:`is_cheap`) are
        moved ahead of dear ones, each group keeping its score order. Nothing is
        dropped here: which three are opened is decided one order at a time by
        :meth:`next_pick`, so every candidate stays available as a spare. (A
        market above :attr:`max_candidate_spread_atr` never reaches this point:
        :meth:`evaluate` does not score it.)

        Nothing is kept while the newest candidate candle is still within
        :attr:`settle_minutes` of :attr:`open_start` (:meth:`is_settled`): the
        ranking would only see the markets whose first in-window candle happened
        to land before the selection tick.
        """
        if not self.is_settled(ranked):
            logger.info(
                "Basket: %d candidate(s) on the first in-window candle — waiting "
                "for the candle wave to land before choosing",
                len(ranked),
            )
            return []
        cheap = [item for item in ranked if self.is_cheap(item[1])]
        dear = [item for item in ranked if not self.is_cheap(item[1])]
        logger.info(
            "Basket ranking: %d candidate(s), %d cheap (spread ≤ %.2f ATR15)",
            len(ranked),
            len(cheap),
            self.max_spread_atr,
        )
        return cheap + dear

    def filter_by_risk(
        self,
        ranked: list[tuple[EntryIntent, EpicBuffer]],
        *,
        risks: Mapping[str, float | None],
        realised_today: float,
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Weigh every candidate: equal euro risk per leg, or left out.

        ``risks`` gives each candidate's euro loss at its far stop for one
        minimum deal size. The leg is brought to :attr:`leg_risk_eur` by a whole
        quantity multiplier (``EntryIntent.size_hint``), the nearest one, never
        below one. Two kinds of candidate are dropped, because no multiplier can
        put them level with the others:

        - a market whose risk is unknown (it cannot be weighed);
        - a market above :attr:`max_leg_risk_ratio` × :attr:`leg_risk_eur` at the
          minimum size — it can only be scaled up;
        - a market that would need more than :attr:`max_size_multiple` minimum
          sizes — an estimate that small is not one to multiply on.

        Every leg kept therefore weighs between 2/3 and 3/2 of the target. The
        order of ``ranked`` is preserved; ``realised_today`` is not used (the
        basket does not escalate with the day's gains).
        """
        ceiling = self.max_leg_risk_ratio * self.leg_risk_eur
        kept: list[tuple[EntryIntent, EpicBuffer]] = []
        for item in ranked:
            intent = item[0]
            risk = risks.get(intent.epic)
            if not risk or risk <= 0:
                logger.info("Basket: skipping %s — euro risk unknown", intent.epic)
                continue
            if risk > ceiling:
                logger.info(
                    "Basket: skipping %s — %.0f € at the minimum size, above the "
                    "%.0f € a leg may weigh",
                    intent.epic,
                    risk,
                    ceiling,
                )
                continue
            multiple = max(1, round(self.leg_risk_eur / risk))
            if multiple > self.max_size_multiple:
                logger.info(
                    "Basket: skipping %s — %.0f € at the minimum size would need "
                    "x%d, above the x%d a leg may take",
                    intent.epic,
                    risk,
                    multiple,
                    self.max_size_multiple,
                )
                continue
            intent.size_hint = float(multiple)
            kept.append(item)
        return kept

    def _refusal(
        self,
        item: tuple[EntryIntent, EpicBuffer],
        taken: list[tuple[EntryIntent, EpicBuffer]],
        *,
        allowed: frozenset[str],
        ceiling: float,
    ) -> str | None:
        """Why ``item`` cannot join ``taken`` at this pass, or ``None``."""
        mine = exposure_of(item[0].epic)
        signature = None
        for other in taken:
            grade = relation(mine, exposure_of(other[0].epic))
            if grade not in allowed:
                return f"{grade} bet as {other[0].epic}"
            if signature is None:
                signature = self._signature(item)
            theirs = self._signature(other)
            if signature is None or theirs is None:
                continue  # a data gap must not shrink the basket
            corr = shape_correlation(
                signature, theirs, min_overlap=self.correlation_min_overlap
            )
            if corr is not None and abs(corr) > ceiling:
                return f"morning correlated with {other[0].epic} ({corr:.2f})"
        return None

    def _signature(self, item: tuple[EntryIntent, EpicBuffer]):
        morning = self._morning(list(item[1].candles))
        if not morning:
            return None
        return shape_signature(item[0].epic, morning, len(morning))

    def next_pick(
        self,
        remaining: list[tuple[EntryIntent, EpicBuffer]],
        taken: list[tuple[EntryIntent, EpicBuffer]],
    ) -> tuple[EntryIntent, EpicBuffer] | None:
        """The best candidate that fits the markets already in the basket.

        ``remaining`` is in basket order (cheap first, then score). It is read in
        five passes, the first that yields a candidate wins:

        1. unrelated to every market taken, morning returns correlated at most
           :attr:`max_abs_correlation`;
        2. same, a *linked* market allowed (an index beside a metal, gold or
           silver beside a dollar pair);
        3. same, the correlation allowed up to :attr:`fallback_abs_correlation`;
        4. an *alike* market allowed (a second currency pair with no shared
           currency, a second agricultural commodity), correlated at most
           :attr:`max_abs_correlation`;
        5. same, up to :attr:`fallback_abs_correlation`.

        A second market of a class is thus only taken when no other class has
        anything left to offer: variety comes before the morning correlation.

        A market that is the *same* bet as one taken — a shared currency, a
        second index, metal or energy — is never returned, whatever its morning
        correlation happened to be. A candidate whose morning cannot be turned
        into a signature, or a pair that cannot be compared, counts as
        uncorrelated.

        The grades are those of :func:`~src.core.exposure.relation`. Asked again
        after each order, so a refused market is replaced by the best one that
        fits what was really opened.
        """
        if len(taken) >= self.concurrent_positions:
            return None
        other_class = frozenset({UNRELATED, LINKED})
        any_class = other_class | {ALIKE}
        passes = (
            (frozenset({UNRELATED}), self.max_abs_correlation),
            (other_class, self.max_abs_correlation),
            (other_class, self.fallback_abs_correlation),
            (any_class, self.max_abs_correlation),
            (any_class, self.fallback_abs_correlation),
        )
        why: dict[str, str] = {}
        for allowed, ceiling in passes:
            for item in remaining:
                reason = self._refusal(item, taken, allowed=allowed, ceiling=ceiling)
                if reason is None:
                    self._log_pick(item, remaining, taken, why)
                    return item
                why[item[0].epic] = reason
        logger.info(
            "Basket: none of the %d candidate(s) left fits beside %s",
            len(remaining),
            ", ".join(other[0].epic for other in taken) or "—",
        )
        return None

    def _log_pick(self, item, remaining, taken, why: dict[str, str]) -> None:
        """One line for the pick, one per better-placed market it passed over."""
        logged = 0
        for other in remaining:
            if other is item or logged >= self.max_skip_lines:
                break
            reason = why.get(other[0].epic)
            if reason is None or reason.startswith(SAME):
                continue  # the same bet as a leg: expected, not worth a line
            logger.info("Basket: skipping %s — %s", other[0].epic, reason)
            logged += 1
        intent = item[0]
        logger.info(
            "Basket pick %d/%d: %s %s (%s, score %.3f, x%d)",
            len(taken) + 1,
            self.concurrent_positions,
            intent.direction,
            intent.epic,
            exposure_of(intent.epic).asset_class,
            intent.score,
            max(1, round(intent.size_hint)),
        )

    def plan(
        self, ordered: list[tuple[EntryIntent, EpicBuffer]]
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """The basket :meth:`next_pick` builds when every order is accepted."""
        remaining = list(ordered)
        taken: list[tuple[EntryIntent, EpicBuffer]] = []
        while (item := self.next_pick(remaining, taken)) is not None:
            taken.append(item)
            remaining = [other for other in remaining if other is not item]
        return taken
