"""Tests for the ``basketlock`` close (src/exit/zones/basketlock.py).

The decision is the pure :func:`explain_basket_lock`: at the instant the book
clears its +1 ATR15 target it banks the winners and locks the losers behind a
tight stop (bank mode), or trails every leg when all are winning (trail mode),
and closes the whole book when no stop can keep the day green. The composer
wiring is covered in ``tests/test_close_zoneprofit.py``.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.exit.zones import (
    BASKET_BANK_REASON,
    BASKET_RECOVER_REASON,
    BASKET_WIN_REASON,
    ZONESTART_UPDATERS,
    BasketLockParams,
    BasketLockStop,
    BasketParams,
    GroupMember,
    explain_basket_lock,
)
from src.exit.zones.base import DayBook

PARIS = ZoneInfo("Europe/Paris")
# Haircuts off so the expected euros are the raw (level − open) × €/point.
_P = BasketParams(reconcile_margin_pct=0.0)
_L = BasketLockParams(loss_cover=1.0)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=PARIS)


def _leg(
    position_id: int,
    *,
    price: float,
    follower: float | None = None,
    level_open: float = 100.0,
    sign: float = 1.0,
    noise: float = 1.0,
    exec_slip: float = 0.0,
    euro_risk: float = 80.0,
) -> GroupMember:
    """A 1 €/point leg opened at 100, far stop 40 points away unless given."""
    return GroupMember(
        position_id=position_id,
        level_open=level_open,
        level_follower=level_open - sign * 40.0 if follower is None else follower,
        euro_per_point=1.0,
        current_price=price,
        min_stop_distance=0.0,
        noise=noise,
        sign=sign,
        exec_slip=exec_slip,
        euro_risk=euro_risk,
    )


def _explain(legs, **kwargs):
    kwargs.setdefault("now", _at(10, 20))
    kwargs.setdefault("params", _P)
    kwargs.setdefault("lock", _L)
    return explain_basket_lock(legs, **kwargs)


class TestRegistry:
    def test_registered_in_zone_one(self):
        assert ZONESTART_UPDATERS["basketlock"] is BasketLockStop

    def test_reads_the_closes_of_the_day(self):
        legs = [_leg(1, price=97, follower=96.0)]
        book = DayBook.from_closes([(BASKET_BANK_REASON, 30.0)])

        report = BasketLockStop().explain(
            legs,
            now=_at(10, 30),
            banked_euro=book.realized_euro,
            closed_reasons=book.reasons,
        )

        assert report.phase == "bank"


class TestBeforeTheLock:
    def test_holds_below_the_target(self):
        # Book +9 € against a 10 € target (80 € risk over 8 ATR15).
        legs = [_leg(1, price=112), _leg(2, price=97), _leg(3, price=100)]

        report = _explain(legs)

        assert report.total_euro == 9.0
        assert report.gate_euro == 10.0
        assert not report.armed
        assert report.phase is None
        assert report.plan == {} and report.close_plan == {}
        assert report.close_reason is None
        assert report.close_only

    def test_review_is_due_at_eleven_while_unlocked(self):
        legs = [_leg(1, price=95)]

        assert not _explain(legs, now=_at(10, 59)).review_due
        assert _explain(legs, now=_at(11, 0)).review_due

    def test_unpriceable_leg_blocks_the_lock(self):
        broken = _leg(2, price=100)
        broken.euro_per_point = 0.0

        report = _explain([_leg(1, price=150), broken])

        assert report.unpriceable == [2]
        assert report.phase is None and report.close_reason is None


class TestBankMode:
    """A leg is losing when the book clears its target."""

    def test_winners_close_and_the_loser_gets_a_tight_stop(self):
        # The 2026-11-20 shape: two winners, one small loser.
        legs = [_leg(1, price=112), _leg(2, price=108), _leg(3, price=97)]

        report = _explain(legs)

        assert report.phase == "bank"
        assert report.close_plan == {1: BASKET_BANK_REASON, 2: BASKET_BANK_REASON}
        # The loser's stop sits one noise band behind its live price.
        assert report.plan == {3: 96.0}
        assert report.close_reason is None
        # 12 + 8 banked, the loser stopped at 96: −4.
        assert report.floor_euro == 16.0
        assert not report.review_due

    def test_a_short_loser_is_stopped_above_its_price(self):
        legs = [_leg(1, price=115), _leg(2, price=103, sign=-1.0)]

        report = _explain(legs)

        assert report.close_plan == {1: BASKET_BANK_REASON}
        assert report.plan == {2: 104.0}
        assert report.floor_euro == 15.0 - 4.0

    def test_the_floor_is_valued_at_the_fill_and_covers_the_estimate(self):
        legs = [_leg(1, price=114), _leg(2, price=97, exec_slip=1.0)]

        report = _explain(legs, lock=BasketLockParams(loss_cover=1.5))

        # Stop 96, filled one slip lower at 95: −5 €, counted 1.5 times.
        assert report.floor_euro == 14.0 - 7.5

    def test_no_green_floor_closes_the_whole_book(self):
        # +30 / −18: the book is above target, but the loser's tight stop sits
        # 15 points away and would turn the day red.
        legs = [_leg(1, price=130), _leg(2, price=82, noise=15.0)]

        report = _explain(legs)

        assert report.close_reason == BASKET_WIN_REASON
        assert report.phase is None and report.floor_euro is None
        assert report.plan == {} and report.close_plan == {}

    def test_a_loser_that_cannot_be_tightened_closes_the_whole_book(self):
        # No noise band and no broker minimum: the stop would sit on the price.
        legs = [_leg(1, price=115), _leg(2, price=97, noise=0.0)]

        report = _explain(legs)

        assert report.close_reason == BASKET_WIN_REASON

    def test_locked_loser_keeps_its_stop(self):
        # Next tick: the winners are banked (+20), the loser rests on 96.
        legs = [_leg(3, price=98.5, follower=96.0)]

        report = _explain(legs, banked_euro=20.0, lock_banked=True)

        assert report.phase == "bank"
        # Not followed up: a trailed stop would be hit before the leg is back.
        assert report.plan == {} and report.close_plan == {}
        assert report.floor_euro == 16.0

    def test_locked_loser_closes_as_soon_as_it_is_positive(self):
        legs = [_leg(3, price=100.5, follower=96.0)]

        report = _explain(legs, banked_euro=20.0, lock_banked=True)

        assert report.close_plan == {3: BASKET_RECOVER_REASON}
        assert report.floor_euro == 20.5

    def test_a_lost_floor_places_the_stop_again(self):
        # The stop was never placed (far follower): the day is not guaranteed.
        legs = [_leg(3, price=97)]

        report = _explain(legs, banked_euro=20.0, lock_banked=True)

        assert report.plan == {3: 96.0}
        assert report.floor_euro == 16.0

    def test_no_review_once_locked_but_the_close_alert_stays(self):
        legs = [_leg(3, price=98, follower=96.0)]

        report = _explain(legs, now=_at(17, 30), banked_euro=20.0, lock_banked=True)

        assert not report.review_due
        assert report.close_alert_due


class TestTrailMode:
    """Every leg is winning when the book clears its target."""

    def test_nothing_closes_and_every_stop_is_pulled_in(self):
        legs = [_leg(1, price=106), _leg(2, price=105), _leg(3, price=104)]

        report = _explain(legs)

        assert report.phase == "trail"
        assert report.close_plan == {} and report.close_reason is None
        assert report.plan == {1: 105.0, 2: 104.0, 3: 103.0}
        assert report.floor_euro == 12.0

    def test_stops_keep_following_once_locked(self):
        # Book now below its target, but the floor at the resting stops is green.
        legs = [_leg(1, price=109, follower=105.0), _leg(2, price=104, follower=104.0)]

        report = _explain(legs)

        assert report.phase == "trail"
        # Leg 1 ran: its stop follows. Leg 2 sits on its stop: nothing to move.
        assert report.plan == {1: 108.0}
        assert report.floor_euro == 12.0

    def test_a_leg_turning_negative_does_not_bank_the_others(self):
        legs = [_leg(1, price=110, follower=108.0), _leg(2, price=99.5, follower=98.0)]

        report = _explain(legs)

        assert report.phase == "trail"
        assert report.close_plan == {}

    def test_no_green_floor_closes_the_whole_book(self):
        # +4 each, but every stop would fill 5 points back: the lock books −3.
        legs = [_leg(i, price=104, noise=5.0) for i in (1, 2, 3)]

        report = _explain(legs)

        assert report.close_reason == BASKET_WIN_REASON
        assert report.phase is None

    def test_a_stopped_leg_stays_in_the_floor(self):
        # One leg was stopped at +3 € (reason "stop"): the others keep trailing.
        legs = [_leg(2, price=107, follower=104.0)]

        report = _explain(legs, banked_euro=3.0)

        assert report.phase == "trail"
        assert report.plan == {2: 106.0}
        assert report.floor_euro == 9.0


class TestDayBookReasons:
    def test_reasons_are_collected_without_the_phantoms(self):
        book = DayBook.from_closes(
            [("basket_bank", 12.0), ("never_opened", 0.0), ("stop", -4.0)]
        )

        assert book.reasons == {"basket_bank", "stop"}
        assert book.realized_euro == 8.0

    def test_reasons_do_not_change_what_two_books_compare_on(self):
        assert DayBook.from_closes([("stop", 5.0)]) == DayBook(realized_euro=5.0)

    @pytest.mark.parametrize("reason", [BASKET_BANK_REASON, BASKET_RECOVER_REASON])
    def test_either_lock_close_latches_the_bank_mode(self, reason):
        legs = [_leg(3, price=98, follower=96.0)]
        book = DayBook.from_closes([(reason, 20.0)])

        report = BasketLockStop().explain(
            legs,
            now=_at(10, 30),
            banked_euro=book.realized_euro,
            closed_reasons=book.reasons,
        )

        assert report.phase == "bank"
