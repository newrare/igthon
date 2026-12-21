"""Tests for the 09:45 straight-line ranker (src/entry/open_morningline.py).

``evaluate`` reads one epic's last 105 minutes (window, cost gate, line fit,
side); ``filter_ranked`` waits for the candle wave to land and
``filter_by_risk`` weighs every candidate in euros.
"""

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.entry import ENTRY_STRATEGIES, OpenMorningLine, get_entry_strategy
from src.entry.base import EntryIntent
from src.feed.price_buffer import Candle, EpicBuffer

PARIS = ZoneInfo("Europe/Paris")
_EIGHT = datetime(2026, 12, 2, 8, 0, tzinfo=PARIS)
# 08:00 → 09:45 Paris: 106 candles, the last one stamped 09:45 (settled window).
_TO_DECISION = 106


def _buffer(
    closes: list[float],
    *,
    epic: str = "TEST.EPIC",
    spread: float = 0.05,
    start: datetime = _EIGHT,
) -> EpicBuffer:
    """One candle per minute from ``start`` (default 08:00 Paris)."""
    buf = EpicBuffer(epic=epic, max_candles=len(closes) + 10)
    stamp = start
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


def _line(count: int, slope: float, *, noise: float = 0.2) -> list[float]:
    """A straight line with a small oscillation (ATR15 > 0, R² close to 1)."""
    return [
        100.0 + slope * i + noise * math.sin(2 * math.pi * i / 7) for i in range(count)
    ]


def _chop(count: int) -> list[float]:
    """A market going nowhere: a wide oscillation around 100."""
    return [100.0 + 1.5 * math.sin(2 * math.pi * i / 20) for i in range(count)]


class TestRegistration:
    def test_registered(self):
        assert ENTRY_STRATEGIES["open_morningline"] is OpenMorningLine
        strategy = get_entry_strategy("open_morningline", object())
        assert isinstance(strategy, OpenMorningLine)

    def test_selection_constants(self):
        strategy = OpenMorningLine()
        assert strategy.cross_epic_selection and strategy.emits_shorts
        assert strategy.concurrent_positions == 3
        assert strategy.one_series_per_day and not strategy.require_flat_book
        assert strategy.uses_risk_ladder
        assert strategy.max_position_risk_eur == 400.0


class TestEvaluate:
    def test_buys_a_rising_line(self):
        intent = OpenMorningLine().evaluate("E", _buffer(_line(_TO_DECISION, 0.05)))

        assert intent is not None
        assert intent.direction == "BUY"
        assert intent.score > 0.9  # the score is the R² of the fit

    def test_sells_a_falling_line(self):
        intent = OpenMorningLine().evaluate("E", _buffer(_line(_TO_DECISION, -0.05)))

        assert intent is not None
        assert intent.direction == "SELL"
        assert intent.score > 0.9

    def test_a_market_going_nowhere_is_not_a_line(self):
        assert OpenMorningLine().evaluate("E", _buffer(_chop(_TO_DECISION))) is None

    def test_silent_before_the_window(self):
        # Last candle stamped 09:43: one minute too early.
        closes = _line(_TO_DECISION - 2, 0.05)

        assert OpenMorningLine().evaluate("E", _buffer(closes)) is None

    def test_first_window_candle_is_0944(self):
        closes = _line(_TO_DECISION - 1, 0.05)  # last candle stamped 09:44

        assert OpenMorningLine().evaluate("E", _buffer(closes)) is not None

    def test_silent_after_the_window(self):
        # Last candle stamped 09:47: the day is skipped.
        closes = _line(_TO_DECISION + 2, 0.05)

        assert OpenMorningLine().evaluate("E", _buffer(closes)) is None

    def test_a_dear_market_is_refused(self):
        # Spread 1.0 against an ATR15 of about 1: far above 0.25 ATR15.
        buf = _buffer(_line(_TO_DECISION, 0.05), spread=1.0)

        assert OpenMorningLine().evaluate("E", buf) is None

    def test_a_market_quoted_less_than_an_hour_is_skipped(self):
        # 62 candles pass the warm-up, but a hole leaves only 40 in the window.
        early = _buffer(_line(22, 0.05), start=_EIGHT - timedelta(hours=3))
        late_start = _EIGHT + timedelta(minutes=_TO_DECISION - 40)
        late = _buffer(_line(40, 0.05), start=late_start)
        buf = EpicBuffer(epic="E", max_candles=200)
        for candle in list(early.candles) + list(late.candles):
            buf.add(candle)

        assert OpenMorningLine().evaluate("E", buf) is None

    def test_only_the_last_105_minutes_are_fitted(self):
        # A sharp fall before 08:00 then a clean rise: the fit must see the rise
        # alone, so the side is BUY and the line is straight.
        before = [130.0 - 0.5 * i for i in range(60)]
        rise = _line(_TO_DECISION, 0.05)
        buf = _buffer(before + rise, start=_EIGHT - timedelta(minutes=60))

        intent = OpenMorningLine().evaluate("E", buf)

        assert intent is not None
        assert intent.direction == "BUY"
        assert intent.score > 0.9


class TestFilterRanked:
    @staticmethod
    def _item(count: int, epic: str = "E") -> tuple[EntryIntent, EpicBuffer]:
        buf = _buffer(_line(count, 0.05), epic=epic)
        return EntryIntent(epic=epic, direction="BUY", score=0.9), buf

    def test_waits_while_every_candidate_is_on_the_first_candle(self):
        ranked = [self._item(_TO_DECISION - 1, "A"), self._item(_TO_DECISION - 1, "B")]

        assert OpenMorningLine().filter_ranked(ranked) == []

    def test_keeps_the_ranking_once_one_candidate_holds_the_next_minute(self):
        ranked = [self._item(_TO_DECISION, "A"), self._item(_TO_DECISION - 1, "B")]

        assert OpenMorningLine().filter_ranked(ranked) == ranked


class TestFilterByRisk:
    @staticmethod
    def _ranked(*epics: str) -> list[tuple[EntryIntent, EpicBuffer]]:
        return [
            (EntryIntent(epic=e, direction="BUY", score=0.9), _buffer([100.0], epic=e))
            for e in epics
        ]

    def test_every_trade_is_brought_to_the_same_euro_risk(self):
        ranked = self._ranked("GOLD", "DAX", "YEN")

        kept = OpenMorningLine().filter_by_risk(
            ranked,
            risks={"GOLD": 15.0, "DAX": 100.0, "YEN": 250.0},
            realised_today=0.0,
        )

        assert [i.epic for i, _ in kept] == ["GOLD", "DAX", "YEN"]
        assert [i.size_hint for i, _ in kept] == [13.0, 2.0, 1.0]
        for intent, risk in zip([i for i, _ in kept], (15.0, 100.0, 250.0)):
            assert 200 / 1.5 <= intent.size_hint * risk <= 200 * 1.5

    def test_a_market_too_heavy_at_the_minimum_size_is_left_out(self):
        kept = OpenMorningLine().filter_by_risk(
            self._ranked("ASX", "DAX"),
            risks={"ASX": 450.0, "DAX": 100.0},
            realised_today=0.0,
        )

        assert [i.epic for i, _ in kept] == ["DAX"]

    def test_a_market_too_small_to_multiply_is_left_out(self):
        kept = OpenMorningLine().filter_by_risk(
            self._ranked("TINY", "DAX"),
            risks={"TINY": 5.0, "DAX": 100.0},
            realised_today=0.0,
        )

        assert [i.epic for i, _ in kept] == ["DAX"]

    def test_an_unpriced_market_is_left_out(self):
        kept = OpenMorningLine().filter_by_risk(
            self._ranked("UNKNOWN", "DAX"),
            risks={"UNKNOWN": None, "DAX": 100.0},
            realised_today=0.0,
        )

        assert [i.epic for i, _ in kept] == ["DAX"]

    def test_the_ranking_order_is_kept(self):
        kept = OpenMorningLine().filter_by_risk(
            self._ranked("B", "A", "C"),
            risks={"A": 100.0, "B": 100.0, "C": 100.0},
            realised_today=0.0,
        )

        assert [i.epic for i, _ in kept] == ["B", "A", "C"]
        assert all(i.size_hint == pytest.approx(2.0) for i, _ in kept)
