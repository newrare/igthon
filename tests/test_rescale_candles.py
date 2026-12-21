"""Tests for the stored-candle rescale tool (src/scripts/rescale_candles.py)."""

from src.models.candle import CandleRecord
from src.scripts.rescale_candles import PRICE_COLUMNS, day_divisor


class TestDayDivisor:
    def test_a_day_quoted_in_points_is_divided_by_the_scaling_factor(self):
        # GBP/USD stored 13098.7–13250.0 against a dealing price of 1.30997.
        assert day_divisor(13098.7, 13250.0, 1.30997) == 10_000.0
        assert day_divisor(15871.0, 16005.6, 158.805) == 100.0

    def test_a_day_quoted_below_the_dealing_price_is_multiplied(self):
        # ICE natural gas stored near 216 for a dealing price of 2163.
        assert day_divisor(198.4, 216.3, 2163.0) == 0.1

    def test_a_day_on_the_dealing_scale_is_left_alone(self):
        assert day_divisor(1.09573, 1.10672, 1.09581) == 1.0

    def test_a_day_holding_both_scales_is_not_touched(self):
        assert day_divisor(1.30987, 13250.0, 1.30997) is None


def test_every_price_column_of_the_model_is_rescaled():
    prices = {
        name
        for name in CandleRecord.__table__.columns.keys()
        if name.startswith(("bid_", "offer_"))
    }

    assert set(PRICE_COLUMNS) == prices
