"""Zone 1 updater — ``basketlock``: lock the green book instead of closing it all.

A variant of ``basket`` (:mod:`src.exit.zones.basket`). Same book, same target,
same instant: the moment the open legs plus what the day has banked exceed
+1 ATR15. What changes is what happens at that instant. ``basket`` closes every
leg; ``basketlock`` keeps what the book has earned behind stops and lets the legs
that can still pay keep running.

**The floor.** Everything below rests on one figure: what the day books if every
stop that is resting (or about to be placed) gets hit —

    floor = banked today + legs closed this tick + every other leg at its stop

A leg is valued where its stop would really *fill* (one execution haircut past
the level, as in ``smartgroup``), shaved by the reconciliation margin, and a leg
that would lose there counts :attr:`BasketLockParams.loss_cover` times: the
banked figures are IG's, the open legs are our ``euro_per_point`` estimate, and
that estimate runs short of what IG finally books. The lock is only taken while
the floor is **strictly positive**; when it cannot be, the whole book is closed
exactly as ``basket`` does (``basket_win``).

**At the lock instant** (book > target, nothing locked yet):

- *Some legs are losing* — the **bank** mode. Every winning leg is closed at once
  (``basket_bank``). Each losing leg gets its stop pulled right behind the market
  (live price minus one noise band, floored at IG's minimum stop distance) and is
  closed as soon as it turns positive (``basket_recover``). That stop is placed
  once: a stop that followed the price up would be hit long before the leg got
  back to zero.
- *Every leg is winning* — the **trail** mode. Nothing is closed. Every stop is
  pulled right behind the market and keeps following it, tick after tick, so each
  leg runs until its own stop takes it out.

**After the lock**, the mode is read back from facts that survive a restart, so
nothing is held in memory: a ``basket_bank`` / ``basket_recover`` close recorded
today means the bank mode; otherwise a floor that is already positive at the
stops the legs rest on means the trail mode. Stops only ever tighten and closes
only ever add to the banked figure, so once positive the floor stays positive.

One corner is not the bank mode it looks like: the book clears its target with
only losing legs open (the user closed the winner by hand earlier). There is
nothing to bank, so no ``basket_bank`` row is written; the stops are tightened
and, from the next tick, the positive floor reads as the trail mode.

The 11:00 review is skipped once the book is locked (the day is decided); the
17:30 alert still fires while a leg is open, since nothing closes by the clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite

from src.exit.zones.base import StopContext
from src.exit.zones.basket import (
    BASKET_WIN_REASON,
    PARIS,
    BasketCloseStop,
    BasketParams,
    _member_euro,
    basket_target_euro,
)
from src.exit.zones.smartgroup import (
    GroupMember,
    GroupPlanReport,
    MemberValuation,
    _euro_at,
    _fill_level,
    _haircut,
    _tightens,
    candidate_stop,
)

#: ``reason_close`` of a winning leg closed when the book locks (bank mode).
BASKET_BANK_REASON = "basket_bank"
#: ``reason_close`` of a locked losing leg closed as soon as it turned positive.
BASKET_RECOVER_REASON = "basket_recover"
#: Today's close reasons that prove the book locked in the bank mode.
LOCK_BANK_REASONS = frozenset({BASKET_BANK_REASON, BASKET_RECOVER_REASON})

#: :attr:`GroupPlanReport.phase` values.
PHASE_BANK = "bank"
PHASE_TRAIL = "trail"


@dataclass(frozen=True)
class BasketLockParams:
    """Shaping constants for :func:`explain_basket_lock`."""

    #: Adverse-tick-noise band the tight stop is stepped back from the live price
    #: (same measure and defaults as ``smartgroup``). Read by the composer when it
    #: builds each :class:`~src.exit.zones.smartgroup.GroupMember`.
    noise_window: int = 20
    noise_std_k: float = 2.0
    #: Share of the follower→broker-stop gap assumed lost on a stop fill (see
    #: :attr:`~src.exit.zones.smartgroup.SmartGroupParams.exec_slip_k`).
    exec_slip_k: float = 0.5
    #: Multiplier on a leg that loses at its stop. Banked legs are IG's figures,
    #: open legs our estimate, and realised losses ran 1.3–1.5 times that estimate
    #: (2026-09-29, 1032 positions): the floor must not owe its sign to that gap.
    loss_cover: float = 1.5
    #: Euros the floor must **exceed** for the lock to be taken or kept.
    min_floor_euro: float = 0.0


def _stop_value(
    member: GroupMember, level: float, pct: float, lock: BasketLockParams
) -> float:
    """Euros ``member`` books if a stop resting at ``level`` is hit, pessimistic."""
    euro = _haircut(_euro_at(member, _fill_level(member, level)), pct)
    return euro * lock.loss_cover if euro < 0 else euro


def explain_basket_lock(
    members: list[GroupMember],
    *,
    now: datetime,
    banked_euro: float = 0.0,
    lock_banked: bool = False,
    params: BasketParams | None = None,
    lock: BasketLockParams | None = None,
) -> GroupPlanReport:
    """Decide, for the whole book, what closes and which stops move this tick.

    Pure function — see the module docstring for the rule. ``banked_euro`` is the
    day's realised result (``DayBook.realized_euro``) and ``lock_banked`` whether
    one of today's closes carries a :data:`LOCK_BANK_REASONS` reason.

    The report carries the stop moves in ``plan``, the per-leg closes in
    ``close_plan``, the whole-book fallback in ``close_reason``, and the lock
    arithmetic in ``floor_euro`` / ``phase`` (both ``None`` while nothing is
    locked).
    """
    params = params or BasketParams()
    lock = lock or BasketLockParams()
    pct = params.reconcile_margin_pct
    local = now.astimezone(PARIS).time()

    unpriceable = [
        m.position_id for m in members if m.euro_per_point <= 0 or m.level_open <= 0
    ]
    priced = [m for m in members if m.position_id not in unpriceable]
    live = {m.position_id: _member_euro(m, pct) for m in priced}
    book = banked_euro + sum(live.values())
    target = basket_target_euro(members, params)

    candidates = {m.position_id: candidate_stop(m) for m in priced}
    winners = [m for m in priced if live[m.position_id] > 0]
    losers = [m for m in priced if live[m.position_id] <= 0]

    def tightened(legs: list[GroupMember]) -> dict[int, float]:
        """The legs of ``legs`` that may legally move onto their candidate."""
        return {
            m.position_id: candidates[m.position_id]
            for m in legs
            if _tightens(m, candidates[m.position_id])
        }

    def floor_with(closing: list[GroupMember], moved: dict[int, float]) -> float:
        """The day's result if ``closing`` close now and every stop is then hit."""
        closing_ids = {m.position_id for m in closing}
        total = banked_euro
        for m in priced:
            if m.position_id in closing_ids:
                total += live[m.position_id]
            elif m.position_id in moved:
                total += _stop_value(m, moved[m.position_id], pct, lock)
            elif m.level_follower > 0:
                total += _stop_value(m, m.level_follower, pct, lock)
            else:
                # No stop and none can be placed: unbounded downside, no floor.
                return float("-inf")
        return total

    plan: dict[int, float] = {}
    closing: list[GroupMember] = []
    leg_reason = BASKET_BANK_REASON
    close_reason: str | None = None
    phase: str | None = None
    floor: float | None = None
    floor_now = floor_with([], {})

    if unpriceable or not priced:
        # A leg that cannot be valued voids every claim about the book.
        pass
    elif lock_banked:
        # Bank mode, already locked: a leg back in profit is closed; a losing leg
        # keeps the stop it was given, re-placed only if the floor was lost.
        phase = PHASE_BANK
        closing, leg_reason = winners, BASKET_RECOVER_REASON
        if floor_now <= lock.min_floor_euro:
            plan = tightened(losers)
        floor = floor_with(closing, plan)
    elif floor_now > lock.min_floor_euro:
        # Trail mode, already locked: every stop keeps following its market.
        phase = PHASE_TRAIL
        plan = tightened(priced)
        floor = floor_with([], plan)
    elif target is not None and book > target:
        # The lock instant: bank the winners if a leg is losing, else trail all.
        banking = winners if losers else []
        moved = tightened(losers or priced)
        floor = floor_with(banking, moved)
        if floor > lock.min_floor_euro:
            phase = PHASE_BANK if losers else PHASE_TRAIL
            closing, plan = banking, moved
        else:
            # The stops cannot guarantee a green day: take the book as it is.
            close_reason = BASKET_WIN_REASON

    close_plan = {m.position_id: leg_reason for m in closing}
    valuations = [
        MemberValuation(
            position_id=m.position_id,
            candidate=candidates[m.position_id],
            level_follower=m.level_follower,
            tightens=m.position_id in plan,
            valued_at=m.current_price,
            euro=live[m.position_id],
        )
        for m in priced
    ]
    closing_all = close_reason is not None
    decided = closing_all or phase is not None
    leg_stays_open = not closing_all and len(close_plan) < len(members)
    return GroupPlanReport(
        plan=plan,
        total_euro=book,
        gate_euro=target if target is not None else 0.0,
        armed=decided,
        valuations=valuations,
        unpriceable=unpriceable,
        close_reason=close_reason,
        review_due=not decided and local >= params.review_at,
        close_alert_due=leg_stays_open and local >= params.alert_at,
        close_only=phase is None,
        close_plan=close_plan,
        floor_euro=floor if phase is not None and isfinite(floor) else None,
        phase=phase,
    )


@dataclass
class BasketLockStop(BasketCloseStop):
    """Zone-1 updater that locks the green book rather than closing all of it.

    Selected in zone 1 (``CLOSE_ZONESTART=basketlock``), with
    ``CLOSE_ZONEPROFIT=basket`` so no leg is trailed by its own zone. See the
    module docstring for the rule.
    """

    name = "basketlock"

    lock: BasketLockParams = BasketLockParams()

    def explain(
        self,
        members: list[GroupMember],
        *,
        now: datetime | None = None,
        banked_euro: float = 0.0,
        closed_reasons: frozenset[str] = frozenset(),
    ) -> GroupPlanReport:
        """The whole-book decision for this tick (delegates to the pure fn)."""
        return explain_basket_lock(
            members,
            now=now or datetime.now(UTC),
            banked_euro=banked_euro,
            lock_banked=bool(LOCK_BANK_REASONS & closed_reasons),
            params=self.params,
            lock=self.lock,
        )

    def propose(self, ctx: StopContext) -> float | None:
        # The group pre-pass already resolved this leg's stop (or None to hold).
        return ctx.group_tighten
