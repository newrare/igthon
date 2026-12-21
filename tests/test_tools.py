"""Tests for utility helpers — focus on the euro P&L calculation."""

import pytest

from src.utils.tools import (
    conversion_rate,
    euro_per_point,
    funds_needed_for_one_buy,
    margin_factor_pct,
    parse_ig_pnl,
    stop_loss_eur_for_one_buy,
)


class TestParseIgPnl:
    """IG ``profitAndLoss`` strings are prefixed with a currency symbol."""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("E-2.73", -2.73),
            ("E21.82", 21.82),
            ("E+15.00", 15.0),
            ("-2.73", -2.73),
            ("E-1,234.50", -1234.50),  # thousands separator
            ("$1.50", 1.5),
            ("£-3.20", -3.2),
            (-2.73, -2.73),
            (5, 5.0),
        ],
    )
    def test_parses_signed_amount(self, raw, expected):
        assert parse_ig_pnl(raw) == pytest.approx(expected)

    @pytest.mark.parametrize("raw", [None, "", "  ", "E", "abc", "-"])
    def test_returns_none_when_unparseable(self, raw):
        assert parse_ig_pnl(raw) is None


class TestConversionRate:
    """The quote->EUR rate: 1 / baseExchangeRate, else exchangeRate."""

    def test_matches_currency_code(self):
        instrument = {
            "currencies": [
                {"code": "JPY", "exchangeRate": 0.005455, "isDefault": True},
                {"code": "USD", "exchangeRate": 0.92},
            ]
        }
        assert conversion_rate(instrument, "USD") == pytest.approx(0.92)

    def test_falls_back_to_default_then_first(self):
        instrument = {
            "currencies": [
                {"code": "JPY", "exchangeRate": 0.005455, "isDefault": True},
            ]
        }
        assert conversion_rate(instrument, "ZZZ") == pytest.approx(0.005455)

    def test_no_currencies_returns_one(self):
        assert conversion_rate({}, "EUR") == 1.0

    def test_base_exchange_rate_fallback(self):
        instrument = {"currencies": [{"code": "EUR", "baseExchangeRate": 1.0}]}
        assert conversion_rate(instrument, "EUR") == 1.0

    def test_placeholder_exchange_rate_inverts_base(self):
        # Real London Cocoa payload: exchangeRate is a 1.0 placeholder while the
        # true GBP->EUR rate is the reciprocal of baseExchangeRate. Trusting the
        # 1.0 under-states the euro risk by the whole conversion factor.
        instrument = {
            "currencies": [
                {"code": "GBP", "baseExchangeRate": 0.8540074, "exchangeRate": 1.0}
            ]
        }
        assert conversion_rate(instrument, "GBP") == pytest.approx(1.0 / 0.8540074)

    def test_base_exchange_rate_wins_over_a_stale_exchange_rate(self):
        # Real CC.D.CL.UEF.IP payload (2026-11-27, live): IG ships a coarse 0.77
        # exchangeRate for USD while 1 / baseExchangeRate gives 0.914, close to
        # the 0.919 IG settled the day's deal at ("converted at 0.918852984").
        instrument = {
            "currencies": [
                {"code": "USD", "baseExchangeRate": 1.0971035, "exchangeRate": 0.77}
            ]
        }
        assert conversion_rate(instrument, "USD") == pytest.approx(1.0 / 1.0971035)

    def test_jpy_uses_the_reciprocal_of_base(self):
        # Real CS.D.USDJPY.CFD.IP payload: exchangeRate 0.007 (+21 % too high)
        # against a settled 0.00577; 1 / 174.7318 = 0.00572.
        instrument = {
            "currencies": [
                {"code": "JPY", "baseExchangeRate": 174.7318, "exchangeRate": 0.007}
            ]
        }
        assert conversion_rate(instrument, "JPY") == pytest.approx(1.0 / 174.7318)

    def test_eur_one_is_not_a_placeholder(self):
        # A 1.0 rate on the account currency itself is a genuine 1:1, not a
        # placeholder — it must be kept even when baseExchangeRate is present.
        instrument = {
            "currencies": [
                {"code": "EUR", "baseExchangeRate": 2.0, "exchangeRate": 1.0}
            ]
        }
        assert conversion_rate(instrument, "EUR") == 1.0

    def test_account_currency_ignores_a_bogus_exchange_rate(self):
        # Real IX.D.DOW.IFE.IP payload ("Wall Street Cash (€1)"): IG advertises a
        # 0.9 exchangeRate on a market already quoted in euro. There is nothing to
        # convert, so the only correct rate is 1.0 — taking the 0.9 scaled every
        # euro figure of the epic by 0.9 (a real deal booked 12.7429 points as
        # E-12.74, i.e. 1.00 €/point).
        instrument = {
            "currencies": [
                {
                    "code": "EUR",
                    "symbol": "E",
                    "baseExchangeRate": 1.0,
                    "exchangeRate": 0.9,
                    "isDefault": True,
                }
            ]
        }
        assert conversion_rate(instrument, "EUR") == 1.0

    def test_account_currency_short_circuits_the_default_entry_too(self):
        # Same short-circuit when the entry is reached by the isDefault/first
        # fallback rather than by an explicit currency_code.
        instrument = {
            "currencies": [{"code": "EUR", "exchangeRate": 0.9, "isDefault": True}]
        }
        assert conversion_rate(instrument, None) == 1.0

    def test_placeholder_without_base_keeps_one(self):
        # No baseExchangeRate to recover the real rate: fall back to 1.0 rather
        # than crash — the caller's euro_per_point guard flags the 0-contract case.
        instrument = {"currencies": [{"code": "GBP", "exchangeRate": 1.0}]}
        assert conversion_rate(instrument, "GBP") == 1.0


class TestEuroPerPoint:
    """euro_per_point reproduces the broker's realized P&L exactly.

    Each case is a real trade from the IG statement:
    P&L = (close - open) * euro_per_point.
    """

    @pytest.mark.parametrize(
        "contract_size,currency,rate,size,open_p,close_p,expected_pnl",
        [
            # USD/JPY: 100k contract, JPY quote -> EUR at 0.005454958709088
            (100000, "JPY", 0.005454958709088, 1, 160.239, 160.234, -2.73),
            # GBP/JPY
            (100000, "JPY", 0.005455141741728, 1, 213.831, 213.791, -21.82),
            # EUR/JPY
            (100000, "JPY", 0.005453857819872, 1, 184.856, 184.816, -21.82),
            # GBP/EUR: quote already in EUR, no conversion
            (100000, "EUR", 1.0, 1, 1.15729, 1.15649, -80.00),
            # France 40 cash: €10 per point
            (10, "EUR", 1.0, 1, 8179.3, 8175.3, -40.00),
            # GBP/EUR small moves
            (100000, "EUR", 1.0, 1, 1.15755, 1.15732, -23.00),
            (100000, "EUR", 1.0, 1, 1.15753, 1.15738, -15.00),
        ],
    )
    def test_reproduces_broker_pnl(
        self, contract_size, currency, rate, size, open_p, close_p, expected_pnl
    ):
        market_data = {
            "instrument": {
                "contractSize": str(contract_size),
                "currencies": [{"code": currency, "exchangeRate": rate}],
            }
        }
        epp = euro_per_point(market_data, size, currency)
        pnl = (close_p - open_p) * epp
        assert pnl == pytest.approx(expected_pnl, abs=0.01)

    def test_dow_cash_is_one_euro_per_point(self):
        # The regression: contract size 1, quoted in euro, IG advertising 0.9. The
        # deal that exposed it — BUY 1 at 52505.4, stopped at 52492.6571 — was
        # booked E-12.74 by IG, which only a 1.00 €/point rate reproduces.
        market_data = {
            "instrument": {
                "contractSize": "1",
                "lotSize": 1.0,
                "currencies": [
                    {"code": "EUR", "baseExchangeRate": 1.0, "exchangeRate": 0.9}
                ],
            }
        }
        epp = euro_per_point(market_data, 1, "EUR")
        assert epp == pytest.approx(1.0)
        assert (52492.6571 - 52505.4) * epp == pytest.approx(-12.74, abs=0.01)

    def test_zero_when_contract_size_unknown(self):
        """Returns 0.0 so callers fall back to the legacy estimate."""
        assert euro_per_point({"instrument": {}}, 1, "EUR") == 0.0

    def test_lot_size_fallback(self):
        market_data = {
            "instrument": {
                "lotSize": "10",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            }
        }
        assert euro_per_point(market_data, 1, "EUR") == pytest.approx(10.0)

    def test_scales_with_size(self):
        market_data = {
            "instrument": {
                "contractSize": "100000",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            }
        }
        assert euro_per_point(market_data, 3, "EUR") == pytest.approx(300000.0)


class TestMarginFactorPct:
    """margin_factor_pct reads marginFactor or marginDepositBands."""

    def test_flat_percentage(self):
        instrument = {"marginFactor": "5", "marginFactorUnit": "PERCENTAGE"}
        assert margin_factor_pct(instrument) == pytest.approx(5.0)

    def test_fraction_unit_scaled_to_percent(self):
        instrument = {"marginFactor": "0.05", "marginFactorUnit": "POINTS"}
        assert margin_factor_pct(instrument) == pytest.approx(5.0)

    def test_margin_deposit_bands_fallback(self):
        instrument = {"marginDepositBands": [{"margin": "10"}, {"margin": "20"}]}
        assert margin_factor_pct(instrument) == pytest.approx(10.0)

    def test_none_when_absent(self):
        assert margin_factor_pct({}) is None


class TestFundsNeededForOneBuy:
    """funds = euro_per_point(min_size) * offer * margin_pct / 100."""

    def test_computes_margin_in_eur(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "marginFactor": "10",
                "marginFactorUnit": "PERCENTAGE",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 200.0},
            "dealingRules": {"minDealSize": {"value": 1}},
        }
        # 1 * 200 * 10% = 20€
        assert funds_needed_for_one_buy(market_data) == pytest.approx(20.0)

    def test_uses_min_deal_size(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "marginFactor": "10",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 100.0},
            "dealingRules": {"minDealSize": {"value": 4}},
        }
        # 4 * 100 * 10% = 40€
        assert funds_needed_for_one_buy(market_data) == pytest.approx(40.0)

    def test_none_without_price(self):
        market_data = {
            "instrument": {"contractSize": "1", "marginFactor": "10"},
            "snapshot": {"offer": 0.0},
        }
        assert funds_needed_for_one_buy(market_data) is None

    def test_none_without_margin(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 100.0},
        }
        assert funds_needed_for_one_buy(market_data) is None


class TestStopLossEurForOneBuy:
    """loss = euro_per_point(min_size) * stop_distance (points)."""

    def test_computes_loss_in_eur(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 200.0},
            "dealingRules": {
                "minDealSize": {"value": 1},
                "minNormalStopOrLimitDistance": {"value": 8, "unit": "POINTS"},
            },
        }
        # euro_per_point = 1 * 1 * 1.0 = 1 ; loss = 1 * 8 = 8€
        assert stop_loss_eur_for_one_buy(market_data) == pytest.approx(8.0)

    def test_percentage_stop_uses_offer_price(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 200.0},
            "dealingRules": {
                "minDealSize": {"value": 2},
                "minNormalStopOrLimitDistance": {"value": 5, "unit": "PERCENTAGE"},
            },
        }
        # stop_distance = 5% * 200 = 10 points ; loss = (2 * 1 * 1.0) * 10 = 20€
        assert stop_loss_eur_for_one_buy(market_data) == pytest.approx(20.0)

    def test_points_distance_scaled_by_scaling_factor(self):
        # Forex pairs (e.g. AUD/CAD) quote a large scalingFactor; the points
        # distance must be scaled back to a price distance before being valued,
        # mirroring open_position_manual. Without this the loss is inflated by
        # the scalingFactor (the source of the bogus -275000€ figures).
        market_data = {
            "instrument": {
                "contractSize": "10000",
                "currencies": [{"code": "CAD", "exchangeRate": 0.65}],
            },
            "snapshot": {"offer": 0.9123, "scalingFactor": "10000"},
            "dealingRules": {
                "minDealSize": {"value": 1},
                "minNormalStopOrLimitDistance": {"value": 30, "unit": "POINTS"},
            },
        }
        # stop_price_distance = 30 / 10000 = 0.003
        # euro_per_point = 1 * 10000 * 0.65 = 6500 ; loss = 6500 * 0.003 = 19.5€
        assert stop_loss_eur_for_one_buy(market_data) == pytest.approx(19.5)

    def test_none_without_stop_rule(self):
        market_data = {
            "instrument": {
                "contractSize": "1",
                "currencies": [{"code": "EUR", "exchangeRate": 1.0}],
            },
            "snapshot": {"offer": 100.0},
            "dealingRules": {"minDealSize": {"value": 1}},
        }
        assert stop_loss_eur_for_one_buy(market_data) is None

    def test_none_without_price(self):
        market_data = {
            "instrument": {"contractSize": "1"},
            "snapshot": {"offer": 0.0},
            "dealingRules": {"minNormalStopOrLimitDistance": {"value": 8}},
        }
        assert stop_loss_eur_for_one_buy(market_data) is None
