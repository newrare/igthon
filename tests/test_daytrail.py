"""Tests for the ``daytrail`` zone updater (src/exit/zones/daytrail.py).

``daytrail`` keeps the stop one fixed distance — the one the position opened
with — behind the best close-out price since the open, on either side, and
closes the position at 20:00 UTC on the day it opened. It is registered in all
four zones.
"""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from src.exit import get_close_profile
from src.exit.base import ACTION_CLOSE, ACTION_UPDATE_STOP
from src.exit.zones import (
    DAY_END_CLOSE_REASON,
    ZONEMARGE_UPDATERS,
    ZONEPROFIT_UPDATERS,
    ZONESECURE_UPDATERS,
    ZONESTART_UPDATERS,
    DayTrailStop,
    StopContext,
    build_zone_updater,
)
from src.feed.price_buffer import Candle, EpicBuffer

_OPEN = datetime(2026, 12, 2, 8, 46, tzinfo=UTC)  # 09:46 Paris
_SPREAD = 0.5


def _buffer(
    closes: list[float], *, start: datetime = _OPEN, wick: float = 0.0
) -> EpicBuffer:
    """One 1-minute candle per close from ``start``; ``wick`` widens the range."""
    buf = EpicBuffer(epic="TEST.EPIC", max_candles=len(closes) + 10)
    prev = closes[0]
    for i, close in enumerate(closes):
        high = max(prev, close) + wick
        low = min(prev, close) - wick
        buf.add(
            Candle(
                timestamp=start + timedelta(minutes=i),
                bid_open=prev,
                bid_close=close,
                bid_high=high,
                bid_low=low,
                offer_open=prev + _SPREAD,
                offer_close=close + _SPREAD,
                offer_high=high + _SPREAD,
                offer_low=low + _SPREAD,
            )
        )
        prev = close
    return buf


def _ctx(
    buf: EpicBuffer,
    *,
    current_price: float,
    level_follower: float,
    direction: str = "BUY",
    open_stop_distance: float = 4.0,
    opened_at: datetime | None = _OPEN,
    full_buf: EpicBuffer | None = None,
) -> StopContext:
    return StopContext(
        current_price=current_price,
        level_open=100.0,
        level_zero=100.0,
        level_margin=101.0,
        level_follower=level_follower,
        atr_value=1.0,
        spread=_SPREAD,
        euro_per_point=1.0,
        buf=buf,
        full_buf=full_buf,
        direction=direction,
        opened_at=opened_at,
        open_stop_distance=open_stop_distance,
    )


class TestRegistration:
    def test_registered_in_the_four_zones(self):
        for registry in (
            ZONESTART_UPDATERS,
            ZONEMARGE_UPDATERS,
            ZONESECURE_UPDATERS,
            ZONEPROFIT_UPDATERS,
        ):
            assert registry["daytrail"] is DayTrailStop
            assert isinstance(
                build_zone_updater(registry, "daytrail", object()), DayTrailStop
            )


class TestTrailing:
    def test_buy_follows_the_best_bid_at_the_opening_distance(self):
        # Bid ran 100 → 106 then came back to 104: the best is the 106 high.
        buf = _buffer([100.0, 103.0, 106.0, 104.0])

        level = DayTrailStop().propose(
            _ctx(buf, current_price=104.0, level_follower=96.0)
        )

        assert level == pytest.approx(102.0)  # 106 − 4

    def test_sell_follows_the_lowest_offer(self):
        # Offer = bid + 0.5: it fell 100.5 → 94.5 then came back to 96.5.
        buf = _buffer([100.0, 97.0, 94.0, 96.0])

        level = DayTrailStop().propose(
            _ctx(buf, current_price=96.5, level_follower=104.5, direction="SELL")
        )

        assert level == pytest.approx(98.5)  # 94.5 + 4

    def test_reads_the_wicks_not_only_the_closes(self):
        buf = _buffer([100.0, 102.0], wick=1.0)  # bid high 103

        level = DayTrailStop().propose(
            _ctx(buf, current_price=102.0, level_follower=96.0)
        )

        assert level == pytest.approx(99.0)

    def test_the_live_price_counts_before_its_candle_lands(self):
        buf = _buffer([100.0])

        level = DayTrailStop().propose(
            _ctx(buf, current_price=105.0, level_follower=96.0)
        )

        assert level == pytest.approx(101.0)

    def test_holds_when_the_market_made_no_new_best(self):
        buf = _buffer([100.0, 106.0, 103.0])

        assert (
            DayTrailStop().propose(_ctx(buf, current_price=103.0, level_follower=102.0))
            is None
        )

    def test_holds_below_the_step(self):
        # New best 106.1 → stop 102.1, only 0.1 above the follower: the step is
        # 5 % of the 4-point distance (0.2), so no order is sent.
        buf = _buffer([100.0, 106.1])

        assert (
            DayTrailStop().propose(_ctx(buf, current_price=106.1, level_follower=102.0))
            is None
        )

    def test_moves_once_the_step_is_covered(self):
        buf = _buffer([100.0, 106.3])

        level = DayTrailStop().propose(
            _ctx(buf, current_price=106.3, level_follower=102.0)
        )

        assert level == pytest.approx(102.3)

    def test_the_distance_is_the_opening_one_not_the_live_atr(self):
        # A wild pre-open history would give a huge live ATR15; the frozen
        # opening distance (1 point) is what the stop keeps.
        history = _buffer(
            [100.0 + (10.0 if (i // 15) % 2 else 0.0) for i in range(120)],
            start=_OPEN - timedelta(minutes=120),
        )
        buf = _buffer([100.0, 105.0])

        level = DayTrailStop().propose(
            _ctx(
                buf,
                current_price=105.0,
                level_follower=99.0,
                open_stop_distance=1.0,
                full_buf=history,
            )
        )

        assert level == pytest.approx(104.0)

    def test_unknown_opening_distance_falls_back_on_two_live_atr15(self):
        # Quarter-hour bars alternate 100 / 101 (aligned on the clock, 04:45 →
        # 08:45): ATR15 = 1 point → distance 2.
        history = _buffer(
            [100.0 + (1.0 if (i // 15) % 2 else 0.0) for i in range(16 * 15)],
            start=_OPEN - timedelta(minutes=16 * 15 + 1),
        )
        buf = _buffer([100.0, 105.0])

        level = DayTrailStop().propose(
            _ctx(
                buf,
                current_price=105.0,
                level_follower=96.0,
                open_stop_distance=0.0,
                full_buf=history,
            )
        )

        assert level == pytest.approx(103.0)


class TestDayEnd:
    def test_closes_once_the_2000_utc_minute_is_printed(self):
        # The candle stamped 19:59 is complete at 20:00.
        buf = _buffer([100.0], start=datetime(2026, 12, 2, 19, 59, tzinfo=UTC))

        decision = DayTrailStop().decide(
            _ctx(buf, current_price=100.0, level_follower=96.0)
        )

        assert decision.is_close
        assert decision.close_reason == DAY_END_CLOSE_REASON == "day_end"

    def test_still_trailing_one_minute_before(self):
        buf = _buffer([100.0, 106.0], start=datetime(2026, 12, 2, 19, 57, tzinfo=UTC))

        decision = DayTrailStop().decide(
            _ctx(buf, current_price=106.0, level_follower=96.0)
        )

        assert not decision.is_close
        assert decision.stop_level == pytest.approx(102.0)

    def test_a_position_opened_after_the_day_end_runs_to_the_next_one(self):
        opened = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
        updater = DayTrailStop()

        tonight = _buffer([100.0], start=opened + timedelta(minutes=5))
        tomorrow = _buffer([100.0], start=datetime(2026, 12, 3, 19, 59, tzinfo=UTC))

        assert not updater.decide(
            _ctx(tonight, current_price=100.0, level_follower=96.0, opened_at=opened)
        ).is_close
        assert updater.decide(
            _ctx(tomorrow, current_price=100.0, level_follower=96.0, opened_at=opened)
        ).is_close

    def test_unknown_open_instant_uses_the_candle_day(self):
        buf = _buffer([100.0], start=datetime(2026, 12, 2, 20, 30, tzinfo=UTC))

        assert (
            DayTrailStop()
            .decide(_ctx(buf, current_price=100.0, level_follower=96.0, opened_at=None))
            .is_close
        )


class TestComposed:
    """``daytrail`` in the four zones of ``close_zoneprofit``."""

    @staticmethod
    def _profile():
        return get_close_profile(
            SimpleNamespace(
                stop_strategy="stop_day",
                close_zonestart="daytrail",
                close_zonemarge="daytrail",
                close_zonesecure="daytrail",
                close_zoneprofit="daytrail",
            )
        )

    @staticmethod
    def _position(**overrides):
        base = {
            "id": 1,
            "direction": "BUY",
            "date": date(2026, 12, 2),
            "time_open": time(8, 46),
            # Opened on bid 100 / offer 100.5 with a stop 4 points under the bid.
            "level_open": 100.5,
            "level_zero": 100.5,
            "level_margin": 101.5,
            "level_loose": 96.0,
            "level_follower": 96.0,
            "pip_spread": 0.5,
            "euro_per_point": 1.0,
            "min_stop_distance": 0.0,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    @staticmethod
    def _history(closes: list[float]) -> EpicBuffer:
        """Thirty pre-open minutes (a live ATR) followed by ``closes``."""
        pre = [100.0 + 0.2 * (i % 2) for i in range(30)]
        return _buffer(pre + closes, start=_OPEN - timedelta(minutes=30))

    def test_trails_under_water_at_the_opening_distance(self):
        # Never above break-even (100.5): zone 1 still trails.
        buf = self._history([100.0, 100.3])

        decision = self._profile().evaluate(
            self._position(), 100.3, buf, is_close_hour=False
        )

        assert decision.action == ACTION_UPDATE_STOP
        # Best bid 100.3, opening distance 100.5 − 96 − 0.5 = 4.
        assert decision.new_stop_level == pytest.approx(96.3)

    def test_trails_the_same_way_deep_in_profit(self):
        buf = self._history([100.0, 104.0, 110.0])

        decision = self._profile().evaluate(
            self._position(), 110.0, buf, is_close_hour=False
        )

        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == pytest.approx(106.0)

    def test_sell_trails_above_the_lowest_offer(self):
        # Short opened on bid 100 / offer 100.5, stop 4 points above the offer.
        position = self._position(
            direction="SELL",
            level_open=100.0,
            level_zero=100.0,
            level_margin=99.0,
            level_loose=104.5,
            level_follower=104.5,
        )
        buf = self._history([100.0, 97.0, 95.0])

        decision = self._profile().evaluate(position, 95.0, buf, is_close_hour=False)

        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == pytest.approx(99.5)  # offer 95.5 + 4

    def test_closes_at_the_day_end(self):
        buf = _buffer(
            [100.0 + 0.2 * (i % 2) for i in range(30)],
            start=datetime(2026, 12, 2, 19, 30, tzinfo=UTC),
        )

        decision = self._profile().evaluate(
            self._position(), 100.0, buf, is_close_hour=False
        )

        assert decision.action == ACTION_CLOSE
        assert decision.reason == "day_end"
