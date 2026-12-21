"""Zone 1 updater — ``basketguard``: ``basketlock`` plus a 13:00 risk limiter.

A variant of ``basketlock`` (:mod:`src.exit.zones.basketlock`). Until the switch
hour (13:00 Paris) nothing differs: the book runs for its +1 ATR15 target and
locks there. A book that has **not** locked by then has had its morning and did
not pay; from that hour each leg is judged **once**, on its own, to bound what
the afternoon can still cost. The book target stays in force afterwards: a book
that turns green enough still locks exactly as ``basketlock`` does.

**The judgement.** A leg is read in quarter-hour ATRs of its own market (the
opening stop sits :data:`~src.stops.stop_far.FAR_STOP_ATR_K` of them away), from
three figures: its close-out value now, and the lowest and highest value it has
had since the open (``Position.euro_min`` / ``euro_max``).

- **Positive, flat or coming back** — value at or above −0.5 ATR15, or below
  that but more than a third of its range above its low. The far stop is
  replaced by a stop 0.25 ATR15 **under the leg's low since the open**
  (:data:`GUARD_STOP`). The level is frozen at the judgement and persisted: it
  is re-sent on later ticks only until the stop rests on it, never trailed.
- **Only losing** — value below −0.5 ATR15 and in the bottom third of its range.
  The leg is judged on the market's **five-day trend** (mid at 10:00 today
  against 10:00 one week earlier — a day or two more when the bot recorded
  nothing that day): against the position, the leg is
  closed at once (:data:`GUARD_CUT`, ``reason_close`` ``basket_guard``); with
  the position, or unknown, it keeps its far stop (:data:`GUARD_KEEP` /
  :data:`GUARD_UNKNOWN`).

Each decision is returned in :attr:`GroupPlanReport.guard_marks` (the frozen
stop level in :attr:`GroupPlanReport.guard_stops`) and persisted on
``Position.basket_guard`` / ``basket_guard_stop`` by the scheduler, so a leg is
judged once and the verdict survives a restart. A leg opened after the switch
hour is never judged, nor is a position adopted from the broker: its stop was
not placed by ``stop_far``, so it says nothing of the market's ATR.

**The lock is read without the limiter's stops.** ``basketlock`` recognises a
book already locked in trail mode by a floor that is positive at the resting
stops. A stop placed here is far closer than the opening stop, so with a gain
already banked that floor could turn positive on a book that never reached its
target, and every leg would be trailed out. A leg still resting on the stop the
limiter gave it is therefore shown to ``basketlock`` on its opening stop.

The trend needs a price the exit domain cannot read off the live buffer (it is
a week old), so the scheduler looks it up in the candle store and hands it over
in :attr:`GroupMember.trend`; :func:`trend_references` and :func:`market_trend`
keep the definition here.

Measured on the replay (2026-12-03, production 10:00 basket, 73 days, legs
marked at 17:30, against the plain ``basket`` exit): +24.8 EUR per day (t 2.85),
days below −300 EUR 8 → 6; drift-free estimate +20.7 EUR per day (t 3.07, both
halves positive). The one-day trend carries nothing (+1.6, t 0.33) and closing
the legs whose trend agrees with them is a placebo (−6.6). 13:00 is the best of
five switch hours tried (11:00–15:00: +1 to +12 EUR per day elsewhere) and about
150 variants were tested, so the figure is an upper bound, not a proven edge:
the rule is meant to be judged forward. It was measured over ``basket``, not
over ``basketlock``; the two are not distinguishable on that sample.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta

from src.exit.zones.basket import PARIS, BasketParams
from src.exit.zones.basketlock import (
    LOCK_BANK_REASONS,
    BasketLockParams,
    BasketLockStop,
    explain_basket_lock,
)
from src.exit.zones.smartgroup import GroupMember, GroupPlanReport, _tightens

#: ``reason_close`` of an only-losing leg closed against its five-day trend.
BASKET_GUARD_REASON = "basket_guard"

#: ``Position.basket_guard`` values — what the limiter decided for a leg.
GUARD_STOP = "stop"
GUARD_CUT = "cut"
GUARD_KEEP = "keep"
GUARD_UNKNOWN = "unknown"

#: :attr:`GroupPlanReport.phase` on a tick where the limiter acts.
PHASE_GUARD = "guard"

#: Leg classes at the switch hour (see the module docstring).
LEG_POSITIVE = "positive"
LEG_FLAT = "flat"
LEG_RECOVERING = "recovering"
LEG_LOSING = "losing"


@dataclass(frozen=True)
class BasketGuardParams:
    """Shaping constants for :func:`explain_basket_guard`."""

    #: Paris time from which a book that has not locked is judged leg by leg.
    switch_at: time = time(13, 0)
    #: Half-width of the "flat" band around zero, in quarter-hour ATRs.
    flat_atr: float = 0.5
    #: Share of its since-open range a leg under the flat band must have
    #: regained from its low to count as coming back.
    recover_share: float = 1.0 / 3.0
    #: Since-open range, in quarter-hour ATRs, under which a leg has not moved.
    min_range_atr: float = 0.01
    #: Distance of the tightened stop under the leg's low, in quarter-hour ATRs.
    stop_buffer_atr: float = 0.25
    #: A follower within this many quarter-hour ATRs above the frozen level is
    #: still the limiter's stop, not one a lock placed behind the market.
    stop_match_atr: float = 0.05
    #: Paris time of the two prices the trend compares (the basket's open).
    trend_clock: time = time(10, 0)
    #: Calendar days between them: one week is five trading days.
    trend_days: int = 7
    #: Furthest the earlier price may be taken when that day has no candle (the
    #: bot was not running): the day before, then the one before that.
    trend_max_days: int = 9
    #: A candle counts for ``trend_clock`` when it closed within this long before.
    trend_tolerance: timedelta = timedelta(minutes=30)
    #: A weekly move larger than this is a data fault (a price-scale change in
    #: the stored candles), not a trend: it reads as unknown.
    max_trend: float = 0.5


def parse_switch_time(value: str | None) -> time | None:
    """``"13:00"`` as a time; ``None`` when ``value`` is empty.

    Raises:
        ValueError: when ``value`` is set but is not a valid ``HH:MM`` time.
    """
    text = (value or "").strip()
    if not text:
        return None
    try:
        return time.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"BASKET_GUARD_SWITCH must be a HH:MM Paris time, got {value!r}"
        ) from exc


def leg_atr(member: GroupMember, params: BasketParams) -> float:
    """One quarter-hour ATR of the leg's market in price units, 0 when unknown.

    The opening stop distance divided by its ATR multiple; when that distance is
    not on record, the euro risk gives the same figure, a spread too wide.
    """
    if params.stop_atr_k <= 0:
        return 0.0
    if member.open_stop_distance > 0:
        return member.open_stop_distance / params.stop_atr_k
    if member.euro_risk > 0 and member.euro_per_point > 0:
        return member.euro_risk / params.stop_atr_k / member.euro_per_point
    return 0.0


def leg_range(member: GroupMember, atr: float) -> tuple[float, float, float]:
    """``(value, low, high)`` of the leg's close-out P&L since the open, in ATRs."""
    value = member.sign * (member.current_price - member.level_open) / atr
    scale = member.euro_per_point * atr
    low = high = value
    if member.euro_min is not None:
        low = min(low, member.euro_min / scale)
    if member.euro_max is not None:
        high = max(high, member.euro_max / scale)
    return value, low, high


def classify_leg(
    value: float, low: float, high: float, guard: BasketGuardParams
) -> str:
    """The class of a leg from its value and since-open range, all in ATRs."""
    if value >= guard.flat_atr:
        return LEG_POSITIVE
    if value >= -guard.flat_atr:
        return LEG_FLAT
    # A leg that has not moved has regained nothing: its "range" is then only
    # the rounding between the live value and the recorded extremes.
    span = high - low
    regained = (value - low) / span if span > guard.min_range_atr else 0.0
    return LEG_RECOVERING if regained > guard.recover_share else LEG_LOSING


def judge_leg(member: GroupMember, atr: float, guard: BasketGuardParams) -> str:
    """The limiter's decision for one leg (a ``GUARD_*`` value)."""
    if classify_leg(*leg_range(member, atr), guard) != LEG_LOSING:
        return GUARD_STOP
    if member.trend is None or member.trend == 0:
        return GUARD_UNKNOWN
    return GUARD_CUT if member.trend * member.sign < 0 else GUARD_KEEP


def guard_stop_level(
    member: GroupMember, atr: float, guard: BasketGuardParams
) -> float:
    """The stop under the leg's low since the open, in close-out terms.

    Computed once, at the judgement, and frozen: the low it is built on keeps
    moving afterwards.
    """
    _value, low, _high = leg_range(member, atr)
    return member.level_open + member.sign * (low - guard.stop_buffer_atr) * atr


def reachable_stop(member: GroupMember, level: float) -> float:
    """``level``, or IG's minimum stop distance when the market sits closer.

    A stop the broker would reject is not a stop. The proposal then follows the
    market back up to ``level`` and stops there, never beyond it.
    """
    nearest = member.current_price - member.sign * max(member.min_stop_distance, 0.0)
    return level if member.sign * (nearest - level) >= 0 else nearest


def rests_on_guard_stop(
    member: GroupMember, atr: float, guard: BasketGuardParams
) -> bool:
    """True while the leg's stop is the limiter's, or still its opening one."""
    if member.guard != GUARD_STOP or member.guard_stop is None or atr <= 0:
        return False
    ahead = member.sign * (member.level_follower - member.guard_stop)
    return member.level_follower > 0 and ahead <= guard.stop_match_atr * atr


def _on_opening_stop(member: GroupMember, atr: float, params: BasketParams):
    """``member`` as ``basketlock`` must see it: resting on its opening stop."""
    opening = member.level_open - member.sign * params.stop_atr_k * atr
    return replace(member, level_follower=opening)


def judgement_due(
    opened_at: datetime | None, now: datetime, guard: BasketGuardParams
) -> bool:
    """True once ``now`` is past the switch hour of the day the leg was opened.

    A leg opened at or after the switch hour is never judged: it has had no
    morning to be read on.
    """
    if opened_at is None:
        return False
    opened = opened_at.astimezone(PARIS)
    switch = datetime.combine(opened.date(), guard.switch_at, tzinfo=PARIS)
    return opened < switch <= now


def trend_references(
    now: datetime, guard: BasketGuardParams | None = None
) -> tuple[datetime, tuple[datetime, ...]]:
    """The instants whose mid prices make the trend: today's, and last week's.

    The earlier one comes as candidates in order of preference: one week back,
    then the day before and the one before that, for the weeks where the bot
    recorded nothing on the first.
    """
    guard = guard or BasketGuardParams()
    today = now.astimezone(PARIS).date()
    recent = datetime.combine(today, guard.trend_clock, tzinfo=PARIS)
    earlier = tuple(
        datetime.combine(today - timedelta(days=back), guard.trend_clock, tzinfo=PARIS)
        for back in range(
            guard.trend_days, max(guard.trend_max_days, guard.trend_days) + 1
        )
    )
    return recent, earlier


def market_trend(
    recent_mid: float | None,
    earlier_mid: float | None,
    guard: BasketGuardParams | None = None,
) -> float | None:
    """Relative move between the two mids (positive = up), ``None`` if unknown."""
    guard = guard or BasketGuardParams()
    if not recent_mid or not earlier_mid or recent_mid <= 0 or earlier_mid <= 0:
        return None
    move = (recent_mid - earlier_mid) / earlier_mid
    return move if abs(move) <= guard.max_trend else None


def explain_basket_guard(
    members: list[GroupMember],
    *,
    now: datetime,
    banked_euro: float = 0.0,
    lock_banked: bool = False,
    params: BasketParams | None = None,
    lock: BasketLockParams | None = None,
    guard: BasketGuardParams | None = None,
) -> GroupPlanReport:
    """``basketlock``'s decision, plus the limiter on a book it left untouched.

    Pure function — see the module docstring for the rule. Whenever
    :func:`~src.exit.zones.basketlock.explain_basket_lock` closes or locks the
    book (or cannot value it), its report is returned as is. Otherwise each leg
    is handled from its recorded decision (:attr:`GroupMember.guard`), or judged
    now when it has none and its switch hour has passed:

    - a ``cut`` leg is in ``close_plan`` until it is closed;
    - a ``stop`` leg is in ``plan`` while its stop is not yet on its frozen level;
    - a leg judged this tick is in ``guard_marks`` (and its level in
      ``guard_stops``) for the caller to persist **before** acting on them.

    A tick where none of the three applies returns ``basketlock``'s report.
    """
    params = params or BasketParams()
    guard = guard or BasketGuardParams()
    atrs = {m.position_id: leg_atr(m, params) for m in members}
    # ``basketlock`` reads a locked book off the resting stops: it must not take
    # the limiter's own stops for a lock (see the module docstring).
    shown = [
        (
            _on_opening_stop(m, atrs[m.position_id], params)
            if rests_on_guard_stop(m, atrs[m.position_id], guard)
            else m
        )
        for m in members
    ]
    report = explain_basket_lock(
        shown,
        now=now,
        banked_euro=banked_euro,
        lock_banked=lock_banked,
        params=params,
        lock=lock,
    )
    if report.plan:
        # A level planned against the opening stop shown above may sit behind
        # the stop the leg really rests on: stops are never loosened.
        real = {m.position_id: m for m in members}
        kept = {
            pid: level
            for pid, level in report.plan.items()
            if _tightens(real[pid], level)
        }
        report = replace(report, plan=kept)
    if report.close_reason is not None or report.phase is not None:
        return report
    if report.unpriceable:
        return report

    plan: dict[int, float] = {}
    close_plan: dict[int, str] = {}
    marks: dict[int, str] = {}
    stops: dict[int, float] = {}
    for m in members:
        atr = atrs[m.position_id]
        decision, level = m.guard, m.guard_stop
        if decision is None:
            if atr <= 0 or not judgement_due(m.opened_at, now, guard):
                continue
            decision = judge_leg(m, atr, guard)
            marks[m.position_id] = decision
            if decision == GUARD_STOP:
                level = stops[m.position_id] = guard_stop_level(m, atr, guard)
        if decision == GUARD_CUT:
            close_plan[m.position_id] = BASKET_GUARD_REASON
        elif decision == GUARD_STOP and level is not None:
            proposal = reachable_stop(m, level)
            if _tightens(m, proposal):
                plan[m.position_id] = proposal

    if not plan and not close_plan and not marks:
        return report
    return replace(
        report,
        plan=plan,
        close_plan=close_plan,
        guard_marks=marks,
        guard_stops=stops,
        phase=PHASE_GUARD,
        close_only=False,
        close_alert_due=report.close_alert_due and len(close_plan) < len(members),
    )


@dataclass
class BasketGuardStop(BasketLockStop):
    """Zone-1 updater: ``basketlock`` until the switch hour, then the limiter.

    Selected in zone 1 (``CLOSE_ZONESTART=basketguard``), with
    ``CLOSE_ZONEPROFIT=basket`` so no leg is trailed by its own zone. See the
    module docstring for the rule.
    """

    name = "basketguard"

    guard: BasketGuardParams = BasketGuardParams()

    @classmethod
    def from_settings(cls, settings) -> BasketGuardStop:
        """Read the switch hour (``BASKET_GUARD_SWITCH``, Paris ``HH:MM``)."""
        switch_at = parse_switch_time(getattr(settings, "basket_guard_switch", None))
        if switch_at is None:
            return cls()
        return cls(guard=replace(BasketGuardParams(), switch_at=switch_at))

    def wants_trend(
        self, opened_at: datetime | None, mark: str | None, now: datetime
    ) -> bool:
        """True when a leg is about to be judged, so its trend must be known."""
        return mark is None and judgement_due(opened_at, now, self.guard)

    def explain(
        self,
        members: list[GroupMember],
        *,
        now: datetime | None = None,
        banked_euro: float = 0.0,
        closed_reasons: frozenset[str] = frozenset(),
    ) -> GroupPlanReport:
        """The whole-book decision for this tick (delegates to the pure fn)."""
        return explain_basket_guard(
            members,
            now=now or datetime.now(UTC),
            banked_euro=banked_euro,
            lock_banked=bool(LOCK_BANK_REASONS & closed_reasons),
            params=self.params,
            lock=self.lock,
            guard=self.guard,
        )
