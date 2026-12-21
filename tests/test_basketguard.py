"""Tests for the ``basketguard`` close (src/exit/zones/basketguard.py).

The decision is the pure :func:`explain_basket_guard`: ``basketlock`` until the
switch hour, then each leg of a book that has not locked is judged once — a stop
under its low when it holds, a close when it has only lost and its market's
five-day trend goes against it. The composer wiring is covered in
``tests/test_close_zoneprofit.py``, the persistence of the decisions in
``tests/test_scheduler.py``.
"""

from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.exit.zones import (
    BASKET_GUARD_REASON,
    ZONESTART_UPDATERS,
    BasketGuardParams,
    BasketGuardStop,
    BasketLockParams,
    BasketParams,
    GroupMember,
    explain_basket_guard,
    explain_basket_lock,
)
from src.exit.zones.basketguard import (
    GUARD_CUT,
    GUARD_KEEP,
    GUARD_STOP,
    GUARD_UNKNOWN,
    LEG_FLAT,
    LEG_LOSING,
    LEG_POSITIVE,
    LEG_RECOVERING,
    classify_leg,
    judgement_due,
    leg_atr,
    market_trend,
    parse_switch_time,
    trend_references,
)

PARIS = ZoneInfo("Europe/Paris")
# Haircuts off so the expected euros are the raw (level − open) × €/point.
_P = BasketParams(reconcile_margin_pct=0.0)
_L = BasketLockParams(loss_cover=1.0)
_G = BasketGuardParams()


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=PARIS)


def _leg(
    position_id: int,
    *,
    price: float,
    low: float | None = None,
    high: float | None = None,
    trend: float | None = None,
    guard: str | None = None,
    guard_stop: float | None = None,
    follower: float | None = None,
    sign: float = 1.0,
    opened_at: datetime | None = None,
    min_stop_distance: float = 0.0,
    open_stop_distance: float = 40.0,
    target: float | None = None,
) -> GroupMember:
    """A 1 €/point leg opened at 100 at 10:02, far stop 40 points away.

    One ATR15 is 5 points (40 / 8), so ``low`` and ``high`` — the running euro
    extremes since the open — read as euros / 5 in ATRs.
    """
    return GroupMember(
        position_id=position_id,
        level_open=100.0,
        level_follower=100.0 - sign * 40.0 if follower is None else follower,
        euro_per_point=1.0,
        current_price=price,
        min_stop_distance=min_stop_distance,
        noise=1.0,
        sign=sign,
        euro_risk=40.0,
        open_stop_distance=open_stop_distance,
        euro_min=low,
        euro_max=high,
        opened_at=_at(10, 2) if opened_at is None else opened_at,
        trend=trend,
        guard=guard,
        guard_stop=guard_stop,
        target_override=target,
    )


def _explain(legs, **kwargs):
    kwargs.setdefault("now", _at(13, 0))
    kwargs.setdefault("params", _P)
    kwargs.setdefault("lock", _L)
    return explain_basket_guard(legs, **kwargs)


class TestRegistry:
    def test_registered_in_zone_one(self):
        assert ZONESTART_UPDATERS["basketguard"] is BasketGuardStop

    def test_switch_hour_comes_from_the_settings(self):
        stop = BasketGuardStop.from_settings(
            SimpleNamespace(basket_guard_switch="14:30")
        )

        assert stop.guard.switch_at == time(14, 30)
        assert BasketGuardStop.from_settings(SimpleNamespace()).guard == _G

    def test_a_malformed_switch_hour_stops_the_startup(self):
        with pytest.raises(ValueError, match="BASKET_GUARD_SWITCH"):
            parse_switch_time("1 pm")

    def test_the_updater_delegates_to_the_pure_function(self):
        legs = [_leg(1, price=99.0, low=-10.0, high=0.0)]

        report = BasketGuardStop().explain(legs, now=_at(13, 0))

        assert report.guard_marks == {1: GUARD_STOP}


class TestBeforeTheSwitch:
    def test_nothing_is_judged_before_thirteen(self):
        legs = [_leg(1, price=90.0, low=-10.0, high=0.0, trend=-0.02)]

        report = _explain(legs, now=_at(12, 59))

        assert report.guard_marks == {}
        assert report.plan == {} and report.close_plan == {}
        assert report.phase is None
        assert report.close_only

    def test_a_leg_opened_after_the_switch_is_never_judged(self):
        legs = [_leg(1, price=90.0, low=-10.0, trend=-0.02, opened_at=_at(13, 30))]

        report = _explain(legs, now=_at(16, 0))

        assert report.guard_marks == {}

    def test_a_leg_carried_overnight_is_judged_on_its_opening_day_switch(self):
        assert judgement_due(_at(10, 2), _at(13, 0) + timedelta(days=1), _G)
        assert not judgement_due(_at(10, 2), _at(12, 59), _G)
        assert not judgement_due(None, _at(15, 0), _G)


class TestClasses:
    def test_classes_follow_the_value_and_the_range(self):
        assert classify_leg(0.5, -1.0, 0.8, _G) == LEG_POSITIVE
        assert classify_leg(-0.5, -1.0, 0.0, _G) == LEG_FLAT
        # Below the flat band, two thirds of the way back from its low.
        assert classify_leg(-1.0, -3.0, 0.0, _G) == LEG_RECOVERING
        # Below the flat band, in the bottom third of its range.
        assert classify_leg(-2.5, -3.0, 0.0, _G) == LEG_LOSING
        # No range at all: nothing was regained, whatever the rounding says.
        assert classify_leg(-1.0, -1.0, -1.0, _G) == LEG_LOSING
        assert classify_leg(-1.0, -1.0 - 1e-9, -1.0, _G) == LEG_LOSING

    def test_the_atr_comes_from_the_opening_stop_distance(self):
        assert leg_atr(_leg(1, price=100.0), _P) == 5.0
        # Without it, from the euro risk: 40 € over 8 ATRs at 1 €/point.
        assert leg_atr(_leg(1, price=100.0, open_stop_distance=0.0), _P) == 5.0


class TestStopUnderTheLow:
    def test_a_flat_leg_gets_a_stop_under_its_low(self):
        # Value −1 point (−0.2 ATR), low −10 € (−2 ATR): stop at −2.25 ATR.
        legs = [_leg(1, price=99.0, low=-10.0, high=2.0)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_STOP}
        assert report.plan == {1: pytest.approx(88.75)}
        # The level is handed over to be frozen on the leg.
        assert report.guard_stops == {1: pytest.approx(88.75)}
        assert report.close_plan == {}
        assert report.phase == "guard"
        assert not report.close_only

    def test_a_leg_coming_back_gets_the_same_stop(self):
        # −1 ATR now, −3 ATR at its low, 0 at its high: two thirds regained.
        legs = [_leg(1, price=95.0, low=-15.0, high=0.0, trend=-0.05)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_STOP}
        assert report.plan == {1: pytest.approx(83.75)}

    def test_a_short_gets_its_stop_above_its_worst_price(self):
        # SELL opened at 100: −0.5 point now, 10 points against it at the worst.
        legs = [_leg(1, price=100.5, low=-10.0, high=1.0, sign=-1.0)]

        report = _explain(legs)

        assert report.plan == {1: pytest.approx(111.25)}

    def test_the_live_price_is_the_low_when_none_is_on_record(self):
        legs = [_leg(1, price=99.0)]

        report = _explain(legs)

        # Low = −0.2 ATR (the live value): stop at −0.45 ATR.
        assert report.plan == {1: pytest.approx(97.75)}

    def test_the_stop_keeps_the_broker_minimum_distance(self):
        legs = [_leg(1, price=99.0, min_stop_distance=3.0)]

        report = _explain(legs)

        # Sent where the broker accepts it; the level frozen is the real one.
        assert report.plan == {1: pytest.approx(96.0)}
        assert report.guard_stops == {1: pytest.approx(97.75)}

    def test_a_stop_held_back_by_the_minimum_distance_ends_on_its_level(self):
        held = {"guard": GUARD_STOP, "guard_stop": 97.75, "min_stop_distance": 3.0}
        near = [_leg(1, price=100.0, follower=96.0, **held)]
        far = [_leg(1, price=105.0, follower=97.0, **held)]

        # It follows the market up to the frozen level, and stops there.
        assert _explain(near).plan == {1: pytest.approx(97.0)}
        assert _explain(far).plan == {1: pytest.approx(97.75)}

    def test_a_tighter_stop_already_resting_is_left_alone(self):
        legs = [_leg(1, price=99.0, low=-10.0, follower=95.0)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_STOP}
        assert report.plan == {}


class TestOnlyLosingLegs:
    # −2.4 ATR now, −2.6 at the low, +0.2 at the high: bottom third.
    _LOSING = {"price": 88.0, "low": -13.0, "high": 1.0}

    def test_closed_when_the_trend_is_against_a_long(self):
        legs = [_leg(1, trend=-0.02, **self._LOSING)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_CUT}
        assert report.close_plan == {1: BASKET_GUARD_REASON}
        assert report.plan == {} and report.guard_stops == {}
        assert report.close_reason is None

    def test_kept_when_the_trend_is_with_the_position(self):
        legs = [_leg(1, trend=0.02, **self._LOSING)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_KEEP}
        assert report.plan == {} and report.close_plan == {}

    def test_kept_when_the_trend_is_unknown(self):
        legs = [_leg(1, trend=None, **self._LOSING)]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_UNKNOWN}
        assert report.plan == {} and report.close_plan == {}

    def test_a_rising_market_is_against_a_short(self):
        legs = [_leg(1, price=112.0, low=-13.0, high=1.0, sign=-1.0, trend=0.02)]

        report = _explain(legs)

        assert report.close_plan == {1: BASKET_GUARD_REASON}

    def test_each_leg_gets_its_own_decision(self):
        legs = [
            _leg(1, price=99.0, low=-10.0, high=2.0),
            _leg(2, trend=-0.02, **self._LOSING),
            _leg(3, trend=0.02, **self._LOSING),
        ]

        report = _explain(legs)

        assert report.guard_marks == {1: GUARD_STOP, 2: GUARD_CUT, 3: GUARD_KEEP}
        assert report.plan == {1: pytest.approx(88.75)}
        assert report.close_plan == {2: BASKET_GUARD_REASON}


class TestJudgedOnce:
    def test_a_kept_leg_is_not_judged_again(self):
        # It would be flat now — and get a stop — were it judged a second time.
        legs = [_leg(1, price=99.0, low=-13.0, trend=-0.02, guard=GUARD_KEEP)]

        report = _explain(legs, now=_at(15, 0))

        assert report.guard_marks == {}
        assert report.plan == {} and report.close_plan == {}
        assert report.phase is None

    def test_a_stop_not_yet_placed_is_sent_again(self):
        legs = [_leg(1, price=99.0, low=-10.0, guard=GUARD_STOP, guard_stop=88.75)]

        report = _explain(legs, now=_at(13, 1))

        assert report.guard_marks == {} and report.guard_stops == {}
        assert report.plan == {1: pytest.approx(88.75)}

    def test_a_stop_in_place_does_not_follow_a_new_low(self):
        # Placed at 88.75; the leg then made a lower low without reaching it.
        legs = [
            _leg(
                1,
                price=90.0,
                low=-11.0,
                guard=GUARD_STOP,
                guard_stop=88.75,
                follower=88.75,
            )
        ]

        report = _explain(legs, now=_at(14, 0))

        assert report.plan == {}
        assert report.phase is None

    def test_a_stop_in_place_does_not_rise_with_the_low_on_record(self):
        # Judged on a live low of −2 points the 20 s sync never recorded: the
        # low on record (−0.5) would put the stop at 98.25 were it recomputed.
        legs = [
            _leg(
                1,
                price=99.8,
                low=-0.5,
                guard=GUARD_STOP,
                guard_stop=96.75,
                follower=96.75,
            )
        ]

        report = _explain(legs, now=_at(13, 1))

        assert report.plan == {}

    def test_a_stop_decision_without_its_level_sends_nothing(self):
        legs = [_leg(1, price=99.0, low=-10.0, guard=GUARD_STOP)]

        report = _explain(legs, now=_at(13, 1))

        assert report.plan == {}

    def test_a_cut_the_broker_refused_is_retried(self):
        legs = [_leg(1, price=88.0, low=-13.0, guard=GUARD_CUT)]

        report = _explain(legs, now=_at(13, 1))

        assert report.guard_marks == {}
        assert report.close_plan == {1: BASKET_GUARD_REASON}


class TestTheLockComesFirst:
    def test_a_book_above_its_target_is_left_to_basketlock(self):
        # +9 € against a 5 € target: the lock instant, not a judgement.
        legs = [
            _leg(1, price=112.0, low=-1.0, high=12.0),
            _leg(2, price=97.0, low=-13.0, high=0.0, trend=-0.02),
        ]

        report = _explain(legs)

        assert report.guard_marks == {}
        assert report.phase in ("bank", "trail") or report.close_reason is not None

    # The production haircuts: a loss at a stop counts 1.5 times, 2 % margin.
    _LIVE = {"params": BasketParams(), "lock": BasketLockParams()}

    def test_the_limiter_stop_is_not_read_as_a_trail_lock(self):
        # 30 € banked, target 50 €: the book (28.5 €) never reached it. The
        # limiter's stop at 97.25 leaves a floor of +25.8 €, which ``basketlock``
        # alone takes for a book already locked in trail mode.
        leg = _leg(
            1,
            price=98.5,
            low=-2.0,
            guard=GUARD_STOP,
            guard_stop=97.25,
            follower=97.25,
            target=50.0,
        )
        alone = explain_basket_lock(
            [leg], now=_at(13, 1), banked_euro=30.0, **self._LIVE
        )
        assert alone.phase == "trail"

        report = _explain([leg], now=_at(13, 1), banked_euro=30.0, **self._LIVE)

        assert report.phase is None
        assert report.plan == {} and report.close_plan == {}

    def test_a_stop_a_lock_placed_is_still_read_as_a_lock(self):
        # The follower sits well ahead of the limiter's level: a lock put it there.
        leg = _leg(
            1,
            price=100.5,
            low=-2.0,
            guard=GUARD_STOP,
            guard_stop=97.25,
            follower=99.0,
            target=50.0,
        )

        report = _explain([leg], now=_at(13, 1), banked_euro=30.0, **self._LIVE)

        assert report.phase == "trail"

    def test_a_lock_never_loosens_the_limiter_stop(self):
        # Lock instant (book +11.5 € over a 5 € target), bank mode: the loser's
        # tight stop (98.5) would sit behind the limiter's stop it rests on (99).
        legs = [
            _leg(
                1,
                price=99.5,
                low=-0.6,
                guard=GUARD_STOP,
                guard_stop=99.0,
                follower=99.0,
            ),
            _leg(2, price=112.0, low=-1.0, high=12.0, guard=GUARD_KEEP),
        ]

        report = _explain(legs, now=_at(13, 30))

        assert report.phase == "bank"
        assert report.close_plan == {2: "basket_bank"}
        assert report.plan == {}

    def test_an_unpriceable_leg_blocks_the_judgement(self):
        blind = _leg(2, price=99.0)
        blind.euro_per_point = 0.0
        legs = [_leg(1, price=99.0, low=-10.0), blind]

        report = _explain(legs)

        assert report.unpriceable == [2]
        assert report.guard_marks == {}
        assert report.plan == {}

    def test_the_review_and_the_alert_are_kept(self):
        legs = [_leg(1, price=99.0, low=-10.0)]

        report = _explain(legs, now=_at(17, 30))

        assert report.review_due
        assert report.close_alert_due

    def test_no_alert_when_every_leg_is_cut(self):
        legs = [_leg(1, price=88.0, low=-13.0, high=1.0, trend=-0.02)]

        report = _explain(legs, now=_at(17, 30))

        assert report.close_plan == {1: BASKET_GUARD_REASON}
        assert not report.close_alert_due


class TestTrend:
    def test_references_are_the_same_paris_clock_a_week_apart(self):
        recent, earlier = trend_references(datetime(2026, 12, 3, 12, 5, tzinfo=UTC))

        assert recent == datetime(2026, 12, 3, 10, 0, tzinfo=PARIS)
        # One week back, then the two days before it as fallbacks.
        assert earlier == (
            datetime(2026, 11, 26, 10, 0, tzinfo=PARIS),
            datetime(2026, 11, 25, 10, 0, tzinfo=PARIS),
            datetime(2026, 11, 24, 10, 0, tzinfo=PARIS),
        )

    def test_references_follow_the_clock_change(self):
        # Winter time on 2026-10-28, summer time a week before: 10:00 Paris both.
        recent, earlier = trend_references(datetime(2026, 10, 28, 13, 0, tzinfo=UTC))

        assert recent.astimezone(UTC).hour == 9
        assert earlier[0].astimezone(UTC).hour == 8

    def test_trend_is_the_relative_move(self):
        assert market_trend(102.0, 100.0) == pytest.approx(0.02)
        assert market_trend(98.0, 100.0) == pytest.approx(-0.02)

    def test_trend_is_unknown_without_both_prices(self):
        assert market_trend(None, 100.0) is None
        assert market_trend(102.0, None) is None
        assert market_trend(102.0, 0.0) is None

    def test_a_price_scale_fault_is_not_a_trend(self):
        # One reference in points, the other in price: not a ×10 000 rally.
        assert market_trend(13098.7, 1.30987) is None
