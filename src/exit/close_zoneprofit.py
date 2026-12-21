"""The close profile — composes a stop-distance policy with four zone updaters.

``CloseZoneProfit`` is the project's single close profile. It owns nothing
about *where* the initial stop is placed nor *how* it moves; it **composes** those
decoupled responsibilities and wires them to the persisted position:

- at open, it delegates the initial protective stop to a
  :class:`~src.stops.base.StopDistance` (selected by ``STOP_STRATEGY``;
  defaults to the recency-weighted support distance), and freezes the break-even
  (``level_zero``) and margin (break-even + one noise margin **towards profit**)
  references;
- on every tick, it classifies the live close-out price into one of four zones
  (see :mod:`src.exit.zones`) using break-even, the margin line and the *profit
  trigger* (a second symmetric band past the margin), and delegates to the matching
  :class:`~src.exit.zones.base.StopUpdater`:
    * :class:`~src.exit.zones.underwater.UnderwaterStop` — short of break-even;
    * :class:`~src.exit.zones.breakeven_band.BreakevenBandStop` — break-even →
      margin;
    * :class:`~src.exit.zones.secure.SecureHoldStop` — margin → profit trigger;
    * :class:`~src.exit.zones.trailing_ratchet.TrailingRatchetStop` — past the
      profit trigger (real profit).

The close-only concerns it keeps for itself are the two hard triggers: the
end-of-day force close and the software backstop aligned with the live stop. That
backstop is not a bare comparison: a touch of the follower goes through the **touch
watcher** (:mod:`src.exit.stop_watch`), which grants a graze one minute to be
disowned while capping what a wrong bet can cost.

**BUY and SELL share this one profile.** Direction enters in exactly three
places — the side of break-even the margin is frozen on, the close-out price the
zones are judged against (bid for a long, offer for a short), and the ``sign``
threaded into :class:`~src.exit.zones.base.StopContext` — so every zone updater,
and every ``CLOSE_ZONE*`` selector, applies unchanged to a short. Shorts used to
bypass all of this through a separate profile that had no zones at all, which is
why a short's stop never moved inside the margin band.

This composition preserves the previous ``close_zoneprofit`` behaviour exactly:
the support-anchored initial stop, and the profit-gated ATR chandelier trailing
that only engages once price clears the profit trigger (zones 1 and 2 hold or
lock the stop short of the margin, zone 3 ratchets it in steps beyond it).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from src.core.indicators import adverse_tick_noise, atr
from src.exit.base import (
    ACTION_CLOSE,
    ACTION_HOLD,
    ACTION_UPDATE_STOP,
    CloseDecision,
    CloseProfile,
    OpenPlan,
    noise_margin,
)
from src.exit.stop_watch import TouchWatchParams, touch_closes_position
from src.exit.zones import (
    ZONEMARGE_UPDATERS,
    ZONEPROFIT_UPDATERS,
    ZONESECURE_UPDATERS,
    ZONESTART_UPDATERS,
    build_zone_updater,
)
from src.exit.zones.base import (
    DayBook,
    StopContext,
    StopUpdater,
    StopZone,
    classify_zone,
)
from src.exit.zones.basket import BasketCloseStop
from src.exit.zones.basketguard import (
    BasketGuardStop,
    market_trend,
    trend_references,
)
from src.exit.zones.basketlock import BasketLockStop
from src.exit.zones.breakeven_band import BreakevenBandStop
from src.exit.zones.secure import SecureHoldStop
from src.exit.zones.smartgroup import GroupMember, GroupPlanReport, SmartGroupStop
from src.exit.zones.trailing_ratchet import TrailingRatchetStop
from src.exit.zones.underwater import UnderwaterStop
from src.feed.price_buffer import EpicBuffer
from src.stops import StopDistance, get_stop_distance
from src.stops.stop_support import StopSupport


def _sign(direction: str | None) -> float:
    """``+1`` when profit is up (BUY), ``−1`` when profit is down (SELL)."""
    return -1.0 if direction == "SELL" else 1.0


def _float_or_none(value: object) -> float | None:
    """``value`` as a float, ``None`` when it is unset (a NULL column)."""
    return None if value is None else float(value)  # type: ignore[arg-type]


def _close_out_price(current_bid: float, spread: float, sign: float) -> float:
    """The price a close would be filled at, from the monitor's live bid.

    A BUY is closed by selling at the **bid**; a SELL is closed by buying at the
    **offer**, one spread higher. Every level the zones reason about (break-even,
    margin, follower) is in these same terms, so the comparison is like-for-like on
    both sides — using the bid for a short would read the position as one spread
    more profitable than it is, and the software backstop would fire late.
    """
    return current_bid + spread if sign < 0 else current_bid


def _opened_at(position) -> datetime | None:
    """Reconstruct the position's open instant (UTC) from its persisted columns.

    ``time_open`` is stored as a naive time-of-day captured from
    ``datetime.now(UTC)`` at open (see ``src/execution/trading.py``), so it is
    combined with ``date`` and stamped UTC to match the buffer's UTC-aware candle
    timestamps. Returns ``None`` when either column is absent (e.g. a bare test
    stub), which callers treat as "do not slice".
    """
    day = getattr(position, "date", None)
    opened = getattr(position, "time_open", None)
    if day is None or opened is None:
        return None
    return datetime.combine(day, opened, tzinfo=UTC)


def _open_stop_distance(position, sign: float) -> float:
    """Distance between the close-out price at open and the opening stop.

    ``level_zero`` is the break-even in close-out terms and ``level_loose`` the
    stop the position opened with (it never ratchets), so their gap is the whole
    opening risk: the stop distance plus the spread paid at the open
    (``pip_spread``). Taking the spread off leaves the distance the stop policy
    chose. Returns 0.0 when a column is missing (adopted or legacy rows, bare
    test stubs), which the readers treat as "unknown".
    """
    level_zero = float(getattr(position, "level_zero", 0) or 0)
    opening_stop = float(getattr(position, "level_loose", 0) or 0)
    if level_zero <= 0 or opening_stop <= 0:
        return 0.0
    spread = float(getattr(position, "pip_spread", 0) or 0)
    return max(0.0, sign * (level_zero - opening_stop) - spread)


#: ``reason_open`` of a position opened outside the bot and adopted from IG.
_ADOPTED_REASON = "adopted"


def _judged_since(position) -> datetime | None:
    """Open instant ``basketguard`` judges a leg from, ``None`` to never judge it.

    A position adopted from the broker was not sized by the bot: its stop is
    the user's, so its distance is no measure of the market's ATR and the
    limiter must leave the position alone.
    """
    if getattr(position, "reason_open", None) == _ADOPTED_REASON:
        return None
    return _opened_at(position)


def _buffer_since(buf: EpicBuffer, opened_at: datetime | None) -> EpicBuffer:
    """Return a view of ``buf`` holding only candles from ``opened_at`` onward.

    The zone updaters read price *levels* (swing lows, rising streaks, recent
    range) from the buffer and judge them against references frozen at open
    (``level_zero`` / ``level_margin``). The live ``EpicBuffer`` is a rolling
    window fed continuously by the market feed, so it also holds candles recorded
    **before this position opened** — an intraday rally that happened to clear
    where the margin was later frozen would arm a break-even lock retroactively,
    even though nothing since the open ever approached it (observed live). Bounding
    the buffer to the open removes that pre-entry history for every updater at once.

    ``opened_at`` of ``None`` (columns absent) returns the buffer unchanged.
    """
    return buf.since(opened_at)


@dataclass
class CloseZoneProfit(CloseProfile):
    """Composes a stop-distance policy with the four per-zone stop updaters."""

    name = "close_zoneprofit"

    atr_period: int = 14
    noise_k: float = 1.5  # noise margin = noise_k × ATR (spread is not a factor)

    # Touch watcher: a graze of the follower gets one minute to be disowned, at the
    # risk of a capped share of the gain already locked (see src/exit/stop_watch.py).
    # ``TouchWatchParams(band_noise_k=0)`` restores the close-on-first-touch backstop.
    touch_watch: TouchWatchParams = field(default_factory=TouchWatchParams)

    # Initial-stop placement (swappable via STOP_STRATEGY). Defaults to the
    # support distance so ``CloseZoneProfit()`` keeps its historical
    # behaviour when built directly (tests, simulator helpers).
    stop_distance: StopDistance = field(default_factory=StopSupport)

    # The four per-zone stop updaters, composed on each tick. Each is selected
    # independently from ``.env`` (see ``from_settings``); the defaults keep the
    # historical behaviour when the profile is built directly (tests, helpers).
    underwater: StopUpdater = field(default_factory=UnderwaterStop)
    breakeven_band: StopUpdater = field(default_factory=BreakevenBandStop)
    secure: StopUpdater = field(default_factory=SecureHoldStop)
    trailing: StopUpdater = field(default_factory=TrailingRatchetStop)

    @classmethod
    def from_settings(cls, settings) -> CloseZoneProfit:
        # The close profile is a constant-shaped composer: the initial stop
        # distance is selected by STOP_STRATEGY, and each of the four zones by its
        # own CLOSE_ZONESTART / CLOSE_ZONEMARGE / CLOSE_ZONESECURE /
        # CLOSE_ZONEPROFIT selector.
        distance_name = getattr(settings, "stop_strategy", "stop_support")
        return cls(
            stop_distance=get_stop_distance(distance_name, settings),
            underwater=build_zone_updater(
                ZONESTART_UPDATERS, settings.close_zonestart, settings
            ),
            breakeven_band=build_zone_updater(
                ZONEMARGE_UPDATERS, settings.close_zonemarge, settings
            ),
            secure=build_zone_updater(
                ZONESECURE_UPDATERS, settings.close_zonesecure, settings
            ),
            trailing=build_zone_updater(
                ZONEPROFIT_UPDATERS, settings.close_zoneprofit, settings
            ),
        )

    def _noise_margin(self, atr_value: float) -> float:
        """Noise margin (see :func:`~src.exit.base.noise_margin`)."""
        return noise_margin(self.noise_k, atr_value)

    def _touch_closes(
        self,
        position,
        price: float,
        buf: EpicBuffer,
        level_follower: float,
        sign: float,
    ) -> bool:
        """Whether a touch of the follower closes the position now — see
        :func:`~src.exit.stop_watch.touch_closes_position`.

        Everything the rule needs is measured here from the live candle: the noise
        band on the **unsliced** buffer (an amplitude measure, like the ATR), the
        spread, and IG's minimum stop distance. Returns ``True`` on anything
        missing, so a degraded input can only make the backstop *more* eager.
        """
        last = buf.last
        level_zero = float(position.level_zero or 0)
        if last is None or level_zero <= 0:
            return True
        params = self.touch_watch
        closes = buf.offer_closes if sign < 0 else buf.bid_closes
        noise = adverse_tick_noise(
            [sign * c for c in closes], params.noise_window, params.noise_std_k
        )
        return touch_closes_position(
            price=price,
            level_follower=level_follower,
            level_zero=level_zero,
            # Only *completed* candles reach the buffer, so this is the last minute
            # close — the graze's one-minute deadline.
            last_close_out=self._bar_close_out(last, sign),
            spread=float(last.spread or 0),
            min_stop_distance=float(getattr(position, "min_stop_distance", 0) or 0),
            noise=noise,
            sign=sign,
            params=params,
        )

    @staticmethod
    def _bar_close_out(candle, sign: float) -> float:
        """The candle's close-out close: its bid close (BUY) / offer close (SELL)."""
        return candle.offer_close if sign < 0 else candle.bid_close

    def initial_plan(
        self,
        *,
        entry_level: float,
        direction: str,
        buf: EpicBuffer,
        day_extreme: float | None = None,
    ) -> OpenPlan:
        """Delegate the initial stop to the distance policy; freeze the references.

        ``level_zero`` (break-even) and ``level_margin`` (break-even + one noise
        margin **towards profit**) are computed once here and persisted, so the
        dead band the stop must clear is fixed for the position's whole life and
        never drifts as ATR later breathes.

        Break-even is always expressed in **close-out terms** — the price at which
        closing returns exactly the entry cost. ``entry_level`` is the live bid, so
        a BUY (filled at the offer, closed on the bid) breaks even at the entry
        offer, while a SELL (filled at the bid, closed on the offer) breaks even at
        that same bid.

        ``day_extreme`` is passed straight through to the distance policy — this
        profile makes no use of it and never inspects it.
        """
        last = buf.last
        atr_value = atr(list(buf.candles), self.atr_period)
        stop_level = self.stop_distance.initial_stop(
            entry_level=entry_level,
            direction=direction,
            buf=buf,
            day_extreme=day_extreme,
        )
        sign = _sign(direction)
        if direction == "SELL":
            level_zero = entry_level
        else:
            level_zero = last.offer_close if last else entry_level
        return OpenPlan(
            stop_level=stop_level,
            level_zero=level_zero,
            target_level=0.0,
            level_margin=level_zero + sign * self._noise_margin(atr_value),
            profile=self.name,
        )

    def _references(self, position, buf: EpicBuffer, atr_value: float):
        """The open-frozen references this position is managed against.

        Returns ``(sign, level_zero, level_margin, level_profit)``. The margin falls
        back to a per-tick computation for rows opened before it was persisted, and
        the profit trigger is derived (``2 × margin − zero``) rather than stored —
        that formula mirrors itself, so it lands one further noise margin *towards
        profit* on either side.
        """
        sign = _sign(getattr(position, "direction", "BUY"))
        level_zero = float(position.level_zero or 0)
        level_margin = float(getattr(position, "level_margin", 0) or 0)
        if level_margin <= 0:
            level_margin = level_zero + sign * self._noise_margin(atr_value)
        return (
            sign,
            level_zero,
            level_margin,
            level_margin + (level_margin - level_zero),
        )

    def current_zone(
        self, position, current_bid: float, buf: EpicBuffer
    ) -> StopZone | None:
        """Classify the live price into a :class:`StopZone` for this position.

        Uses the same open-frozen references and profit-trigger derivation as
        :meth:`evaluate` so the manual stop-raise "hold" sees exactly the zones
        the automatic management does. Returns ``None`` when there is no candle to
        read a spread/ATR fallback from.
        """
        last = buf.last if buf is not None else None
        if last is None:
            return None
        sign, level_zero, level_margin, level_profit = self._references(
            position, buf, atr(list(buf.candles), self.atr_period)
        )
        price = _close_out_price(current_bid, last.spread, sign)
        return classify_zone(price, level_zero, level_margin, level_profit, sign)

    @property
    def is_group_aware(self) -> bool:
        """True when the zone-1 updater manages the book as a whole.

        ``smartgroup`` (a whole-book stop tightening), ``basket`` (a whole-book
        close), ``basketlock`` or ``basketguard`` (both, leg by leg). Selected in
        zone 1, but the decision is applied in **all four** zones (see
        :meth:`evaluate`): the rule is about the book's total, so the winners are
        handled alongside the losers.
        """
        return isinstance(self.underwater, (SmartGroupStop, BasketCloseStop))

    @property
    def has_basket_target(self) -> bool:
        """True when zone 1 closes the book on a euro target (``basket*``)."""
        return isinstance(self.underwater, BasketCloseStop)

    def wants_trend(self, position, now: datetime) -> bool:
        """True when this position's market trend is needed by the pre-pass.

        Only ``basketguard`` reads a trend, and only for a leg it is about to
        judge (see :mod:`src.exit.zones.basketguard`): the figure costs the
        caller a lookup in the candle store, so it is asked for by name.
        """
        if not isinstance(self.underwater, BasketGuardStop):
            return False
        return self.underwater.wants_trend(
            _judged_since(position), getattr(position, "basket_guard", None), now
        )

    def trend_lookup(
        self, now: datetime
    ) -> tuple[datetime, tuple[datetime, ...], timedelta] | None:
        """What to read to know that trend: the instants and a tolerance.

        The trend is the move between two mid prices, each from the last candle
        closed within the tolerance before its instant: the recent one, and the
        first of the earlier candidates that has a candle. ``None`` when no
        trend is read.
        """
        if not isinstance(self.underwater, BasketGuardStop):
            return None
        guard = self.underwater.guard
        return (*trend_references(now, guard), guard.trend_tolerance)

    def market_trend(
        self, recent_mid: float | None, earlier_mid: float | None
    ) -> float | None:
        """The trend those two mids make (positive = up), ``None`` if unknown."""
        if not isinstance(self.underwater, BasketGuardStop):
            return None
        return market_trend(recent_mid, earlier_mid, self.underwater.guard)

    def group_member(
        self,
        position,
        current_bid: float,
        buf: EpicBuffer,
        *,
        trend: float | None = None,
    ) -> GroupMember | None:
        """Build the group pre-pass scalars for this position, or ``None``.

        Built for **every** open position, whichever zone it sits in — the group
        rule values winners and losers alike (see :mod:`src.exit.zones.smartgroup`).
        Reads the same live measures (spread, adverse-tick noise) that
        :meth:`evaluate` uses, so the group planner and the per-tick management
        agree on the numbers — including the close-out price and the sign, so longs
        and shorts are valued in one pass, and the execution haircut the book is
        valued net of. Returns ``None`` when the profile is not group-aware or
        there is no candle to read a spread from.

        ``trend`` is the market's five-day trend when the caller looked it up
        (see :meth:`wants_trend`); it is passed through to the member.
        """
        if not self.is_group_aware:
            return None
        last = buf.last if buf is not None else None
        if last is None:
            return None
        sign = _sign(getattr(position, "direction", "BUY"))
        spread = float(last.spread or 0)
        min_stop_distance = float(getattr(position, "min_stop_distance", 0) or 0)
        # The adverse direction is a down-move for a long and an up-move for a
        # short: measure the band on the sign-normalised close-out series.
        closes = buf.offer_closes if sign < 0 else buf.bid_closes
        if isinstance(self.underwater, BasketCloseStop):
            # The basket values each leg at its live close-out price and sizes
            # its target on the euro risk frozen at open. The plain ``basket``
            # never moves a stop, so it needs no noise band and no haircut;
            # ``basketlock`` places stops behind the market and values the book
            # at their fills, exactly as ``smartgroup`` does below.
            noise = exec_slip = 0.0
            if isinstance(self.underwater, BasketLockStop):
                lock = self.underwater.lock
                noise = adverse_tick_noise(
                    [sign * c for c in closes], lock.noise_window, lock.noise_std_k
                )
                exec_slip = lock.exec_slip_k * (spread + max(noise, min_stop_distance))
            return GroupMember(
                position_id=int(position.id),
                level_open=float(position.level_open or 0),
                level_follower=float(position.level_follower or 0),
                euro_per_point=float(position.euro_per_point or 0),
                current_price=_close_out_price(current_bid, spread, sign),
                min_stop_distance=min_stop_distance,
                noise=noise,
                sign=sign,
                exec_slip=exec_slip,
                euro_risk=float(getattr(position, "euro_stop", 0) or 0),
                target_override=_float_or_none(
                    getattr(position, "basket_target_euro", None)
                ),
                # What ``basketguard`` judges a leg on: how far it has been
                # since the open, how wide its market breathes, and what was
                # already decided for it.
                open_stop_distance=_open_stop_distance(position, sign),
                euro_min=_float_or_none(getattr(position, "euro_min", None)),
                euro_max=_float_or_none(getattr(position, "euro_max", None)),
                opened_at=_judged_since(position),
                trend=trend,
                guard=getattr(position, "basket_guard", None),
                guard_stop=_float_or_none(getattr(position, "basket_guard_stop", None)),
            )
        smart: SmartGroupStop = self.underwater  # type: ignore[assignment]
        noise = adverse_tick_noise(
            [sign * c for c in closes],
            smart.params.noise_window,
            smart.params.noise_std_k,
        )
        # Execution haircut — how far past its stop the exit is assumed to fill.
        # Scaled on the gap the ratchet itself opens between the software follower
        # and the broker order (one spread plus a noise cushion, see
        # ``TradingService._broker_stop_level``): the fill lands somewhere inside
        # that gap, never on the follower. Measured here from the same live
        # spread + noise the candidate is built on, so no execution-layer state
        # leaks into the exit domain.
        exec_slip = smart.params.exec_slip_k * (spread + max(noise, min_stop_distance))
        return GroupMember(
            position_id=int(position.id),
            level_open=float(position.level_open or 0),
            level_follower=float(position.level_follower or 0),
            euro_per_point=float(position.euro_per_point or 0),
            current_price=_close_out_price(current_bid, spread, sign),
            min_stop_distance=min_stop_distance,
            noise=noise,
            sign=sign,
            exec_slip=exec_slip,
        )

    def plan_group(self, members: list[GroupMember]) -> dict[int, float]:
        """Delegate the whole-book tightening plan to the smartgroup updater."""
        if not isinstance(self.underwater, SmartGroupStop):
            return {}
        smart: SmartGroupStop = self.underwater  # type: ignore[assignment]
        return smart.plan(members)

    def explain_group(
        self,
        members: list[GroupMember],
        *,
        now: datetime | None = None,
        day_book: DayBook | None = None,
    ) -> GroupPlanReport | None:
        """The group plan **and** the book arithmetic behind it, or ``None``.

        ``None`` when the profile is not group-aware (nothing decided the book). The
        monitor logs this so a tick where no stop moves is distinguishable from the
        pre-pass not running: the report carries the estimated book total, the gate
        it had to clear, and how each position was valued.

        ``now`` and ``day_book`` are read by the ``basket`` closes only (the 11:00
        review and 17:30 alert, the day's banked legs and, for ``basketlock``,
        the close reasons that prove the book already locked); ``smartgroup``
        ignores them.
        """
        if isinstance(self.underwater, BasketCloseStop):
            return self.underwater.explain(
                members,
                now=now,
                banked_euro=day_book.realized_euro if day_book is not None else 0.0,
                closed_reasons=(
                    day_book.reasons if day_book is not None else frozenset()
                ),
            )
        if not self.is_group_aware:
            return None
        smart: SmartGroupStop = self.underwater  # type: ignore[assignment]
        return smart.explain(members)

    def evaluate(
        self,
        position,
        current_bid: float,
        buf: EpicBuffer,
        *,
        is_close_hour: bool,
        group_tighten: float | None = None,
        group_close: str | None = None,
        day_book: DayBook | None = None,
    ) -> CloseDecision:
        """End-of-day / backstop first, then classify the zone and delegate.

        ``group_tighten`` carries the pre-resolved stop level from the group
        pre-pass (``smartgroup`` only); it is threaded into the per-tick
        :class:`~src.exit.zones.base.StopContext` and left ``None`` otherwise. It
        is a **whole-book** decision, so it is honoured in every zone, not only in
        the zone-1 slot it is selected from.

        ``day_book`` is the day's running result and flat-cut bill (see
        :class:`~src.exit.zones.base.DayBook`); it is threaded into the same context
        for the updaters that price an exit against the day's result (``adaptive``)
        and ignored by every other one.

        ``group_close`` is the close decided for this position by the group
        pre-pass (``basket`` for the whole book, ``basketlock`` leg by leg): when
        set, the position closes now with that reason, whatever its zone.
        """
        if is_close_hour:
            return CloseDecision(action=ACTION_CLOSE, reason="end_of_day")
        if group_close and self.is_group_aware:
            return CloseDecision(action=ACTION_CLOSE, reason=group_close)

        last = buf.last
        if last is None:
            return CloseDecision(action=ACTION_HOLD)
        spread = last.spread
        direction = getattr(position, "direction", "BUY")
        sign = _sign(direction)
        # The price a close would be filled at: the bid for a long, the offer for a
        # short (see ``_close_out_price``). Every level below is in these terms.
        price = _close_out_price(current_bid, spread, sign)

        # Software backstop aligned with the current real stop (the follower): the
        # broker fills the pushed stop, this only guarantees a close if that ever
        # fails. The stop is never loosened, so this is also the initial stop. It
        # runs BEFORE the ATR warm-up guard below — otherwise a restart with fewer
        # than ``atr_period`` candles (``atr`` returns 0) would disable the only
        # software close for ~atr_period minutes while the follower is live. (#9)
        level_follower = float(position.level_follower or 0)
        if level_follower > 0 and sign * (price - level_follower) <= 0:
            # A touch is not always a turn: the watcher grants a graze one minute
            # to be disowned, bounded by a share of the gain the follower already
            # locks (see :mod:`src.exit.stop_watch`). It never defers a touch on a
            # stop that locks nothing, and never past the order resting at IG.
            if self._touch_closes(position, price, buf, level_follower, sign):
                return CloseDecision(action=ACTION_CLOSE, reason="stop")
            # Graze: hold the position AND the stop — nothing is decided on a tick
            # spent under the follower.
            return CloseDecision(action=ACTION_HOLD)

        atr_value = atr(list(buf.candles), self.atr_period)
        if atr_value <= 0:
            return CloseDecision(action=ACTION_HOLD)

        level_open = float(position.level_open or 0)
        # Break-even, the margin frozen at open, and the derived profit trigger —
        # one further noise margin past the margin line, i.e. a second symmetric
        # band stacked on the first. Together they cut the price axis into the four
        # zones: break-even→margin is the margin zone, margin→trigger the secure
        # zone, and past the trigger the profit trailing takes over.
        sign, level_zero, level_margin, level_profit = self._references(
            position, buf, atr_value
        )

        # Bound the buffer the updaters scan to candles recorded from the open
        # onward. ATR above intentionally keeps the full rolling history (a
        # volatility estimate wants pre-open data and must stay warm right after
        # open), but the stop-tightening gates read price levels against references
        # frozen at open, so pre-entry candles must not count (see
        # ``_buffer_since``).
        ctx = StopContext(
            current_price=price,
            level_open=level_open,
            level_zero=level_zero,
            level_margin=level_margin,
            level_follower=level_follower,
            atr_value=atr_value,
            spread=spread,
            euro_per_point=float(position.euro_per_point or 0),
            buf=_buffer_since(buf, _opened_at(position)),
            # The unsliced buffer, for amplitude measures only (same rationale as
            # the ATR above): see ``StopContext.full_buf``.
            full_buf=buf,
            direction=direction,
            min_stop_distance=float(getattr(position, "min_stop_distance", 0) or 0),
            group_tighten=group_tighten,
            # The open instant and the day's banked result: neither is derivable
            # from the curve, and both are what a reading-driven updater needs to
            # judge the position rather than the price (see
            # :mod:`src.exit.zones.adaptive`).
            opened_at=_opened_at(position),
            open_stop_distance=_open_stop_distance(position, sign),
            day_book=day_book if day_book is not None else DayBook(),
        )

        zone = classify_zone(price, level_zero, level_margin, level_profit, sign)
        if zone is StopZone.PROFIT:
            updater = self.trailing
        elif zone is StopZone.SECURE:
            updater = self.secure
        elif zone is StopZone.BREAKEVEN_BAND:
            updater = self.breakeven_band
        else:
            updater = self.underwater

        decision = updater.decide(ctx)

        # A zone may conclude that the *position*, not the stop, is what should go
        # (see :class:`~src.exit.zones.base.ZoneDecision`). That verdict is taken
        # before any stop arithmetic: it is a decision about whether the trade is
        # still worth holding, so a group tightening — which only ever moves a
        # stop — has nothing to add to it.
        if decision.close_reason is not None:
            return CloseDecision(action=ACTION_CLOSE, reason=decision.close_reason)

        new_stop = decision.stop_level

        # A group-aware zone-1 updater (``smartgroup``) decides for the WHOLE book,
        # not just for the positions still under water: once the group is green net
        # of noise, the winners' stops must be pulled up too — possibly past the
        # margin or profit line. So its pre-resolved level applies in every zone,
        # and wins whenever it is tighter than what the zone's own updater proposed
        # (the zone keeps governing when it is already ahead of the group level, so
        # the profit trailing is never traded away for a looser group stop).
        if group_tighten is not None and self.is_group_aware:
            if new_stop is None or sign * (group_tighten - new_stop) > 0:
                new_stop = group_tighten

        if new_stop is None:
            return CloseDecision(action=ACTION_HOLD)
        return CloseDecision(action=ACTION_UPDATE_STOP, new_stop_level=new_stop)
