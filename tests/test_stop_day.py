"""Tests for the 2 ATR15 day stop (src/stops/stop_day.py)."""

from datetime import UTC, datetime, timedelta

import pytest

from src.feed.price_buffer import Candle, EpicBuffer
from src.stops import STOP_DISTANCES, StopDay, StopFar, get_stop_distance
from src.stops.stop_day import DAY_STOP_ATR_K

_START = datetime(2026, 10, 22, 7, 0, tzinfo=UTC)


def _buffer(count: int, *, swing: float = 1.0, spread: float = 0.5) -> EpicBuffer:
    """A saw-tooth: each quarter-hour bar spans exactly ``swing`` points."""
    buf = EpicBuffer(epic="TEST.EPIC", max_candles=count + 10)
    for i in range(count):
        bid = 100.0 + (swing if (i // 15) % 2 else 0.0)
        buf.add(
            Candle(
                timestamp=_START + timedelta(minutes=i),
                bid_open=bid,
                bid_close=bid,
                bid_high=bid,
                bid_low=bid,
                offer_open=bid + spread,
                offer_close=bid + spread,
                offer_high=bid + spread,
                offer_low=bid + spread,
            )
        )
    return buf


class TestStopDay:
    def test_registered(self):
        assert STOP_DISTANCES["stop_day"] is StopDay
        assert isinstance(get_stop_distance("stop_day", object()), StopDay)

    def test_is_a_quarter_of_the_far_stop(self):
        assert StopDay().stop_atr_k == DAY_STOP_ATR_K == 2.0
        assert StopFar().stop_atr_k == 8.0  # the parent keeps its own distance

    def test_buy_sits_two_atr15_below_the_bid(self):
        buf = _buffer(16 * 15)  # ATR15 = 1 point

        stop = StopDay().initial_stop(entry_level=100.0, direction="BUY", buf=buf)

        assert stop == pytest.approx(98.0)

    def test_sell_sits_two_atr15_above_the_offer(self):
        buf = _buffer(16 * 15, spread=0.5)
        offer = buf.last.offer_close

        stop = StopDay().initial_stop(
            entry_level=buf.last.bid_close, direction="SELL", buf=buf
        )

        assert stop == pytest.approx(offer + 2.0)

    def test_scales_with_the_market(self):
        buf = _buffer(16 * 15, swing=3.0)

        stop = StopDay().initial_stop(entry_level=100.0, direction="BUY", buf=buf)

        assert stop == pytest.approx(94.0)
