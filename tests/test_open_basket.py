"""Tests for the 10:00 basket ranker (src/entry/open_basket.py).

``evaluate`` scores one epic's morning (window, cost gate, score, side);
``filter_ranked`` orders the ranking once the candle wave has landed,
``filter_by_risk`` weighs every candidate in euros and ``next_pick`` builds the
basket one market at a time (``plan`` is the same walk with every order
accepted). The selection constants
(``require_flat_book``, ``one_series_per_day``) are exercised against the
scheduler in ``tests/test_scheduler.py`` (``TestOneSeriesPerDay``).
"""

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.entry import OpenBasket, get_entry_strategy
from src.entry.base import EntryIntent
from src.feed.price_buffer import Candle, EpicBuffer

PARIS = ZoneInfo("Europe/Paris")
_MORNING = datetime(2026, 10, 22, 8, 0, tzinfo=PARIS)


def _buffer(
    closes: list[float],
    *,
    epic: str = "TEST.EPIC",
    spread: float = 0.05,
    start: datetime | None = None,
) -> EpicBuffer:
    """One candle per minute from ``start`` (default 08:00 Paris)."""
    buf = EpicBuffer(epic=epic, max_candles=len(closes) + 10)
    stamp = start or _MORNING
    prev = closes[0]
    for close in closes:
        high = max(prev, close) + 0.1
        low = min(prev, close) - 0.1
        buf.add(
            Candle(
                timestamp=stamp,
                bid_open=prev,
                bid_close=close,
                bid_high=high,
                bid_low=low,
                offer_open=prev + spread,
                offer_close=close + spread,
                offer_high=high + spread,
                offer_low=low + spread,
            )
        )
        prev = close
        stamp += timedelta(minutes=1)
    return buf


def _wavy(
    count: int, slope: float, *, period: int = 7, phase: float = 0.0
) -> list[float]:
    """A trend with an oscillation, so ATR15 > 0 and ER < 1."""
    return [
        100.0 + slope * i + 0.4 * math.sin(2 * math.pi * i / period + phase)
        for i in range(count)
    ]


# 08:00 → 10:01 Paris: 122 candles, the last one inside the opening window and
# one minute past its first candle (the basket's settle wait).
_TO_TEN = 122


class TestContract:
    def test_registered(self):
        assert isinstance(get_entry_strategy("open_basket", object()), OpenBasket)

    def test_selection_constants(self):
        strategy = OpenBasket()
        assert strategy.cross_epic_selection
        assert strategy.emits_shorts
        assert strategy.concurrent_positions == 3
        assert strategy.require_flat_book
        assert strategy.one_series_per_day


class TestEvaluate:
    def test_rising_morning_is_bought(self):
        intent = OpenBasket().evaluate("E", _buffer(_wavy(_TO_TEN, 0.05)))

        assert intent is not None
        assert intent.direction == "BUY"
        assert intent.score > 0

    def test_falling_morning_is_sold(self):
        intent = OpenBasket().evaluate("E", _buffer(_wavy(_TO_TEN, -0.05)))

        assert intent is not None
        assert intent.direction == "SELL"

    def test_cleaner_move_scores_higher(self):
        clean = OpenBasket().evaluate("E", _buffer(_wavy(_TO_TEN, 0.05)))
        choppy = OpenBasket().evaluate("E", _buffer(_wavy(_TO_TEN, 0.01)))

        assert clean.score > choppy.score

    def test_flat_outside_the_opening_window(self):
        strategy = OpenBasket()
        # 08:00 → 09:59: one minute before the window.
        assert strategy.evaluate("E", _buffer(_wavy(119, 0.05))) is None
        # 08:00 → 11:01: past the 11:00 end of the window.
        assert strategy.evaluate("E", _buffer(_wavy(182, 0.05))) is None

    def test_a_late_start_still_opens_before_eleven(self):
        # 08:00 → 10:40: the bot came up late, the basket is still due.
        assert OpenBasket().evaluate("E", _buffer(_wavy(161, 0.05))) is not None

    def test_a_short_session_is_still_scored(self):
        # Bot started at 08:27 (2026-10-26): 95 candles at 10:01, six
        # quarter-hour bars — fewer than the 14-bar ATR would want.
        start = _MORNING + timedelta(minutes=27)

        intent = OpenBasket().evaluate("E", _buffer(_wavy(95, 0.05), start=start))

        assert intent is not None

    def test_too_short_a_morning_is_skipped(self):
        # Opened at 09:10: 51 candles by 10:00.
        start = _MORNING + timedelta(minutes=70)
        buf = _buffer(_wavy(51, 0.05), start=start)

        assert OpenBasket().evaluate("E", buf) is None

    def test_a_dear_market_is_still_scored(self):
        # Spread 0.36 ATR15: above the preferred 0.25, under the hard ceiling.
        buf = _buffer(_wavy(_TO_TEN, 0.05), spread=0.5)

        assert OpenBasket().evaluate("E", buf) is not None
        assert not OpenBasket().is_cheap(buf)

    def test_a_market_above_the_hard_spread_ceiling_is_not_a_candidate(self):
        # 2026-12-14: Crypto 10 (spread 2.6 ATR15) was the third leg, sold in
        # the right direction and closed 55 EUR down on its spread alone.
        buf = _buffer(_wavy(_TO_TEN, 0.05), spread=5.0)  # 3.6 ATR15

        assert OpenBasket().evaluate("E", buf) is None

    def test_the_hard_spread_ceiling_is_read_in_quarter_hour_atrs(self):
        strategy = OpenBasket()
        buf = _buffer(_wavy(_TO_TEN, 0.05), spread=1.0)  # 0.72 ATR15
        assert strategy.evaluate("E", buf) is not None

        strategy.max_candidate_spread_atr = 0.5
        assert strategy.evaluate("E", buf) is None


class TestFilterRanked:
    @staticmethod
    def _ranked(*buffers: tuple[str, EpicBuffer]) -> list:
        return [
            (EntryIntent(epic=epic, direction="BUY", score=10.0 - i), buf)
            for i, (epic, buf) in enumerate(buffers)
        ]

    def test_waits_on_the_first_in_window_candle(self):
        # 2026-10-29: at 10:01:00 only the Nikkei held its 10:00 candle, the
        # other markets' 10:00 candles landed just after the selection tick.
        first = _buffer(_wavy(121, 0.05), epic="FIRST")

        assert OpenBasket().filter_ranked(self._ranked(("FIRST", first))) == []

    def test_chooses_once_a_candidate_holds_the_next_minute(self):
        late = _buffer(_wavy(121, 0.05), epic="LATE")  # last candle 10:00
        ahead = _buffer(_wavy(_TO_TEN, 0.05, period=11, phase=1.3), epic="AHEAD")

        kept = OpenBasket().filter_ranked(
            self._ranked(("LATE", late), ("AHEAD", ahead))
        )

        assert [intent.epic for intent, _ in kept] == ["LATE", "AHEAD"]

    def test_a_late_start_chooses_on_its_first_pass(self):
        buf = _buffer(_wavy(161, 0.05), epic="E")  # 08:00 → 10:40

        assert len(OpenBasket().filter_ranked(self._ranked(("E", buf)))) == 1

    def test_cheap_markets_rank_ahead_of_dear_ones(self):
        dear = _buffer(_wavy(_TO_TEN, 0.05), epic="DEAR", spread=0.5)
        cheap = _buffer(_wavy(_TO_TEN, 0.05, period=11, phase=1.3), epic="CHEAP")

        kept = OpenBasket().filter_ranked(
            self._ranked(("DEAR", dear), ("CHEAP", cheap))
        )

        assert [intent.epic for intent, _ in kept] == ["CHEAP", "DEAR"]

    def test_every_candidate_stays_available_as_a_spare(self):
        a = _buffer(_wavy(_TO_TEN, 0.05), epic="A")
        twin = _buffer(_wavy(_TO_TEN, 0.05), epic="TWIN")

        kept = OpenBasket().filter_ranked(self._ranked(("A", a), ("TWIN", twin)))

        assert [intent.epic for intent, _ in kept] == ["A", "TWIN"]


def _ranked_epics(*epics: str) -> list:
    """Unrelated morning curves on real epics: only the instruments link them."""
    shapes = (
        _wavy(_TO_TEN, 0.05),
        _wavy(_TO_TEN, 0.05, period=11, phase=1.3),
        _wavy(_TO_TEN, 0.02, period=13, phase=2.1),
        _wavy(_TO_TEN, -0.03, period=5, phase=0.4),
        _wavy(_TO_TEN, 0.04, period=17, phase=0.9),
    )
    return [
        (
            EntryIntent(epic=epic, direction="BUY", score=float(len(epics) - i)),
            _buffer(shapes[i], epic=epic),
        )
        for i, epic in enumerate(epics)
    ]


def _epics(items: list) -> list[str]:
    return [intent.epic for intent, _ in items]


class TestPlan:
    _ranked = staticmethod(TestFilterRanked._ranked)

    def test_drops_a_market_correlated_with_a_better_one(self):
        a = _buffer(_wavy(_TO_TEN, 0.05), epic="A")
        twin = _buffer(_wavy(_TO_TEN, 0.05), epic="TWIN")
        other = _buffer(_wavy(_TO_TEN, 0.05, period=11, phase=1.3), epic="OTHER")

        kept = OpenBasket().plan(
            self._ranked(("A", a), ("TWIN", twin), ("OTHER", other))
        )

        assert _epics(kept) == ["A", "OTHER"]

    def test_anti_correlated_market_is_refused_too(self):
        a = _buffer(_wavy(_TO_TEN, 0.05), epic="A")
        mirror = _buffer([200.0 - c for c in _wavy(_TO_TEN, 0.05)], epic="MIRROR")

        kept = OpenBasket().plan(self._ranked(("A", a), ("MIRROR", mirror)))

        assert _epics(kept) == ["A"]

    def test_a_short_basket_is_filled_with_a_moderately_related_market(self):
        a_closes = _wavy(_TO_TEN, 0.05)
        b_closes = _wavy(_TO_TEN, 0.05, period=11, phase=1.3)
        # 30 % of A blended into B: |corr| with A ≈ 0.57, between the 0.3
        # preference and the 0.6 ceiling.
        blend = [0.7 * y + 0.3 * x for x, y in zip(a_closes, b_closes)]
        a = _buffer(a_closes, epic="A")
        near = _buffer(blend, epic="NEAR")

        kept = OpenBasket().plan(self._ranked(("A", a), ("NEAR", near)))

        assert _epics(kept) == ["A", "NEAR"]

    def test_a_full_basket_does_not_take_the_related_market(self):
        a_closes = _wavy(_TO_TEN, 0.05)
        blend = [
            0.7 * y + 0.3 * x
            for x, y in zip(a_closes, _wavy(_TO_TEN, 0.05, period=11, phase=1.3))
        ]
        ranked = self._ranked(
            ("A", _buffer(a_closes, epic="A")),
            ("NEAR", _buffer(blend, epic="NEAR")),
            ("B", _buffer(_wavy(_TO_TEN, -0.03, period=5, phase=0.4), epic="B")),
            ("C", _buffer(_wavy(_TO_TEN, 0.02, period=13, phase=2.1), epic="C")),
        )

        assert _epics(OpenBasket().plan(ranked)) == ["A", "B", "C"]

    def test_the_basket_stops_at_three(self):
        ranked = _ranked_epics(
            "CS.D.EURJPY.CFD.IP",
            "IX.D.DOW.IFE.IP",
            "CC.D.CL.UEF.IP",
            "CO.D.BO.FWM4.IP",
        )

        assert len(OpenBasket().plan(ranked)) == 3

    def test_two_pairs_sharing_a_currency_are_never_both_taken(self):
        ranked = _ranked_epics("CS.D.EURJPY.CFD.IP", "CS.D.EURGBP.CFD.IP")

        assert _epics(OpenBasket().plan(ranked)) == ["CS.D.EURJPY.CFD.IP"]

    def test_two_indices_are_one_bet_whatever_their_region(self):
        # Measured: the Dow and the DAX co-move as much as two pairs sharing a
        # currency (mean |r| 0.52 against 0.50).
        ranked = _ranked_epics("IX.D.DOW.IFE.IP", "IX.D.DAX.IFMM.IP")

        assert _epics(OpenBasket().plan(ranked)) == ["IX.D.DOW.IFE.IP"]

    def test_gold_and_silver_are_one_bet(self):
        ranked = _ranked_epics("CS.D.CFEGOLD.CFE.IP", "CS.D.CFDSILVER.CFDSI.IP")

        assert _epics(OpenBasket().plan(ranked)) == ["CS.D.CFEGOLD.CFE.IP"]

    def test_a_new_asset_class_outranks_a_better_scored_same_class(self):
        ranked = _ranked_epics(
            "CS.D.EURJPY.CFD.IP", "CS.D.GBPUSD.CFD.IP", "CO.D.BO.FWM4.IP"
        )

        # Soybean oil (agri) comes before the second forex pair.
        assert _epics(OpenBasket().plan(ranked)) == [
            "CS.D.EURJPY.CFD.IP",
            "CO.D.BO.FWM4.IP",
            "CS.D.GBPUSD.CFD.IP",
        ]

    def test_an_unlinked_market_outranks_a_better_scored_linked_one(self):
        # Gold beside a dollar pair is a linked bet (mean |r| 0.40): crude oil,
        # ranked below it, is taken first; gold only fills the third slot.
        ranked = _ranked_epics(
            "CS.D.USDJPY.CFD.IP", "CS.D.CFEGOLD.CFE.IP", "CC.D.CL.UEF.IP"
        )

        assert _epics(OpenBasket().plan(ranked)) == [
            "CS.D.USDJPY.CFD.IP",
            "CC.D.CL.UEF.IP",
            "CS.D.CFEGOLD.CFE.IP",
        ]

    def test_an_index_and_a_metal_are_linked(self):
        ranked = _ranked_epics(
            "IX.D.DOW.IFE.IP", "CS.D.CFEGOLD.CFE.IP", "CS.D.EURGBP.CFD.IP"
        )

        assert _epics(OpenBasket().plan(ranked)) == [
            "IX.D.DOW.IFE.IP",
            "CS.D.EURGBP.CFD.IP",
            "CS.D.CFEGOLD.CFE.IP",
        ]


class TestNextPick:
    def test_a_refused_market_is_replaced_by_one_that_fits_the_others(self):
        # 2026-11-18: GBP/USD was refused by the broker and the basket stayed
        # at two. EUR/USD shares the dollar with it, but GBP/USD never opened:
        # it is the best market left beside the Dow and crude oil.
        ranked = _ranked_epics(
            "CS.D.GBPUSD.CFD.IP",
            "IX.D.DOW.IFE.IP",
            "CC.D.CL.UEF.IP",
            "CS.D.EURUSD.CEF.IP",
        )
        strategy = OpenBasket()
        refused, dow, crude, eurusd = ranked

        first = strategy.next_pick(ranked, [])
        assert first is refused
        second = strategy.next_pick([dow, crude, eurusd], [])
        third = strategy.next_pick([crude, eurusd], [second])
        fourth = strategy.next_pick([eurusd], [second, third])

        assert _epics([second, third, fourth]) == [
            "IX.D.DOW.IFE.IP",
            "CC.D.CL.UEF.IP",
            "CS.D.EURUSD.CEF.IP",
        ]

    def test_the_spare_must_fit_what_was_really_opened(self):
        ranked = _ranked_epics("CS.D.GBPUSD.CFD.IP", "CS.D.EURUSD.CEF.IP")
        strategy = OpenBasket()

        assert strategy.next_pick([ranked[1]], [ranked[0]]) is None

    def test_a_full_basket_asks_for_nothing_more(self):
        ranked = _ranked_epics(
            "CS.D.EURJPY.CFD.IP",
            "IX.D.DOW.IFE.IP",
            "CC.D.CL.UEF.IP",
            "CO.D.BO.FWM4.IP",
        )

        assert OpenBasket().next_pick(ranked[3:], ranked[:3]) is None


class TestFilterByRisk:
    @staticmethod
    def _weigh(risks: dict[str, float | None]) -> dict[str, float]:
        ranked = _ranked_epics(*risks)
        kept = OpenBasket().filter_by_risk(ranked, risks=risks, realised_today=0.0)
        return {intent.epic: intent.size_hint for intent, _ in kept}

    def test_a_light_market_is_scaled_up_to_the_target(self):
        # 2026-11-20: TOPIX carried 68 € beside 367 € on EUR/USD.
        hints = self._weigh({"IX.D.TOPIX.IFU.IP": 68.0, "CS.D.EURUSD.CEF.IP": 367.0})

        assert hints == {"IX.D.TOPIX.IFU.IP": 6.0, "CS.D.EURUSD.CEF.IP": 1.0}

    def test_every_leg_ends_within_the_rounding_band(self):
        strategy = OpenBasket()
        low = strategy.leg_risk_eur / strategy.max_leg_risk_ratio
        high = strategy.leg_risk_eur * strategy.max_leg_risk_ratio
        for risk in (34.0, 48.0, 133.0, 160.0, 267.0, 399.0, 600.0):
            hint = self._weigh({"CC.D.CL.UEF.IP": risk})["CC.D.CL.UEF.IP"]
            assert low <= hint * risk <= high, risk

    def test_a_market_too_heavy_at_the_minimum_size_is_left_out(self):
        # The Nikkei future carried 1 150 € on 2026-11-19: nothing can match it.
        hints = self._weigh({"IX.D.NIKFUT.FWM1.IP": 1150.0, "CC.D.CL.UEF.IP": 260.0})

        assert list(hints) == ["CC.D.CL.UEF.IP"]

    def test_a_market_that_cannot_be_priced_is_left_out(self):
        hints = self._weigh({"CC.D.CL.UEF.IP": None, "CO.D.BO.FWM4.IP": 0.0})

        assert hints == {}

    def test_the_ranking_order_is_kept(self):
        risks = {"CC.D.CL.UEF.IP": 300.0, "CO.D.BO.FWM4.IP": 50.0}

        assert list(self._weigh(risks)) == list(risks)

    def test_the_strategy_opts_into_the_money_side_hook(self):
        assert OpenBasket().uses_risk_ladder is True

    def test_a_market_needing_too_many_sizes_is_left_out(self):
        # A risk estimate that small is not one to multiply on.
        strategy = OpenBasket()
        tiny = strategy.leg_risk_eur / (strategy.max_size_multiple + 1)

        hints = self._weigh({"CC.D.CL.UEF.IP": tiny, "CO.D.BO.FWM4.IP": 50.0})

        assert hints == {"CO.D.BO.FWM4.IP": 8.0}

    def test_the_order_ceiling_covers_the_heaviest_leg_kept(self):
        strategy = OpenBasket()

        assert strategy.max_position_risk_eur == 800.0
        assert (
            strategy.max_position_risk_eur
            > strategy.max_leg_risk_ratio * strategy.leg_risk_eur
        )
