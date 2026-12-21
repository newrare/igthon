"""Tests for the composed close profile ``close_zoneprofit``.

The profile owns nothing about stop placement or per-tick stop moves: it composes
a stop-distance policy (``src/stops/``) at open and delegates each tick to the
per-zone stop updaters (``src/exit/zones/``). These tests cover the composition —
``from_settings`` picking the distance, ``initial_plan`` wiring it and freezing
the break-even/margin references, and ``evaluate`` routing to the right zone —
plus the two hard close triggers it keeps for itself.
"""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from src.core.indicators import adverse_tick_noise, atr
from src.exit import CloseZoneProfit, get_close_profile
from src.exit.base import ACTION_CLOSE, ACTION_HOLD, ACTION_UPDATE_STOP, CloseProfile
from src.exit.stop_watch import TouchWatchParams
from src.exit.zones import SmartGroupParams, SmartGroupStop, StopUpdater
from src.feed.price_buffer import Candle, EpicBuffer
from src.stops import StopAtr, StopSupport

_START = datetime(2024, 1, 1, 9, 0, tzinfo=UTC)


def _settings(**overrides) -> SimpleNamespace:
    base = {
        "stop_strategy": "stop_support",
        "close_zonestart": "hold",
        "close_zonemarge": "hold",
        "close_zonesecure": "hold",
        "close_zoneprofit": "trailing_ratchet",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _buffer(closes: list[float], spread: float = 0.5) -> EpicBuffer:
    buf = EpicBuffer(epic="TEST.EPIC", max_candles=len(closes) + 10)
    prev = closes[0]
    for i, close in enumerate(closes):
        high = max(prev, close) + 0.1
        low = min(prev, close) - 0.1
        buf.add(
            Candle(
                timestamp=_START + timedelta(minutes=i),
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
    return buf


class _FixedStop(StopUpdater):
    """A zone updater that always proposes the same level (deterministic seam)."""

    name = "fixed"

    def __init__(self, level: float) -> None:
        self._level = level

    def propose(self, ctx):
        return self._level


class _BufferProbe(StopUpdater):
    """Records the buffer the composer hands the zone updater; never moves a stop."""

    name = "probe"

    def __init__(self) -> None:
        self.seen: list = []

    def propose(self, ctx):
        self.seen = list(ctx.buf.candles)
        return None


def _position(**overrides) -> SimpleNamespace:
    base = {
        "level_open": 8000.0,
        "level_win": 0.0,
        "level_loose": 0.0,
        "level_zero": 0.0,
        "level_follower": 0.0,
        "level_margin": 0.0,
        "euro_per_point": 0.0,
        "euro_stop": 0.0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class TestCurrentZone:
    """``current_zone`` classifies the live bid using the open-frozen references.

    Break-even=8000, margin=8010 → profit trigger = 2×8010 − 8000 = 8020, so the
    four zones are: <8000 underwater, 8000→8010 break-even band, 8010→8020 secure,
    >8020 profit. Powers the dashboard manual stop-raise "hold" (which zone to pin
    to).
    """

    def _profile(self):
        return get_close_profile(_settings())

    def test_below_break_even_is_underwater(self):
        from src.exit.zones import StopZone

        pos = _position(level_zero=8000.0, level_margin=8010.0)
        zone = self._profile().current_zone(pos, 7999.0, _buffer([8000.0] * 20))
        assert zone is StopZone.UNDERWATER

    def test_between_break_even_and_margin_is_breakeven_band(self):
        from src.exit.zones import StopZone

        pos = _position(level_zero=8000.0, level_margin=8010.0)
        zone = self._profile().current_zone(pos, 8005.0, _buffer([8000.0] * 20))
        assert zone is StopZone.BREAKEVEN_BAND

    def test_between_margin_and_profit_trigger_is_secure(self):
        # The zone that used to be swallowed by the break-even band: past the
        # margin line, short of the profit trigger.
        from src.exit.zones import StopZone

        pos = _position(level_zero=8000.0, level_margin=8010.0)
        zone = self._profile().current_zone(pos, 8015.0, _buffer([8000.0] * 20))
        assert zone is StopZone.SECURE

    def test_on_the_margin_line_is_still_the_breakeven_band(self):
        from src.exit.zones import StopZone

        pos = _position(level_zero=8000.0, level_margin=8010.0)
        zone = self._profile().current_zone(pos, 8010.0, _buffer([8000.0] * 20))
        assert zone is StopZone.BREAKEVEN_BAND

    def test_above_profit_trigger_is_profit(self):
        from src.exit.zones import StopZone

        pos = _position(level_zero=8000.0, level_margin=8010.0)
        zone = self._profile().current_zone(pos, 8025.0, _buffer([8000.0] * 20))
        assert zone is StopZone.PROFIT

    def test_no_candle_returns_none(self):
        pos = _position(level_zero=8000.0, level_margin=8010.0)
        empty = EpicBuffer(epic="TEST.EPIC", max_candles=10)
        assert self._profile().current_zone(pos, 8025.0, empty) is None


class TestComposition:
    def test_get_close_profile_builds_the_composer(self):
        prof = get_close_profile(_settings())
        assert isinstance(prof, CloseZoneProfit)

    def test_is_close_profile_instance(self):
        assert isinstance(CloseZoneProfit(), CloseProfile)

    def test_from_settings_selects_the_stop_distance(self):
        assert isinstance(
            get_close_profile(_settings()).stop_distance,
            StopSupport,
        )
        assert isinstance(
            get_close_profile(_settings(stop_strategy="stop_atr")).stop_distance,
            StopAtr,
        )

    def test_from_settings_selects_each_zone_updater(self):
        from src.exit.zones import (
            BreakevenBandStop,
            SecureHoldStop,
            TrailingRatchetStop,
            UnderwaterStop,
        )

        prof = get_close_profile(_settings())
        assert isinstance(prof.underwater, UnderwaterStop)
        assert isinstance(prof.breakeven_band, BreakevenBandStop)
        assert isinstance(prof.secure, SecureHoldStop)
        assert isinstance(prof.trailing, TrailingRatchetStop)

    def test_from_settings_selects_the_requested_secure_updater(self):
        from src.exit.zones import BreakevenHalfStop

        prof = get_close_profile(_settings(close_zonesecure="breakeven_half"))
        assert isinstance(prof.secure, BreakevenHalfStop)

    def test_unknown_zone_updater_raises(self):
        with pytest.raises(ValueError):
            get_close_profile(_settings(close_zoneprofit="nope"))

    def test_unknown_secure_updater_raises(self):
        with pytest.raises(ValueError):
            get_close_profile(_settings(close_zonesecure="nope"))


class TestInitialPlan:
    def test_delegates_stop_to_the_distance_policy(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        entry = buf.last.bid_close
        dist = StopAtr(stop_atr_k=3.0)
        prof = CloseZoneProfit(stop_distance=dist)
        plan = prof.initial_plan(entry_level=entry, direction="BUY", buf=buf)
        expected = dist.initial_stop(entry_level=entry, direction="BUY", buf=buf)
        assert plan.stop_level == pytest.approx(expected)

    def test_freezes_margin_above_break_even(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        plan = CloseZoneProfit().initial_plan(
            entry_level=buf.last.bid_close, direction="BUY", buf=buf
        )
        assert plan.level_margin > plan.level_zero
        assert plan.level_zero == pytest.approx(buf.last.offer_close)
        assert plan.profile == "close_zoneprofit"


class TestEvaluateZones:
    def _prof(self):
        return CloseZoneProfit()

    def test_underwater_holds_without_lowering(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8030.0, level_zero=8030.0, level_follower=8000.0)
        decision = self._prof().evaluate(
            pos, current_bid=8020.0, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_HOLD
        assert decision.new_stop_level is None

    def test_break_even_band_holds(self):
        # Above break-even but inside the frozen noise band → hold.
        buf = _buffer([8000.0 + i for i in range(40)])
        atr_v = atr(list(buf.candles), 14)
        level_zero = 8000.0
        margin = level_zero + 1.5 * atr_v
        pos = _position(
            level_open=level_zero,
            level_zero=level_zero,
            level_margin=margin,
            level_follower=level_zero - 2.5 * atr_v,
        )
        bid = level_zero + (margin - level_zero) * 0.5  # inside the band
        decision = self._prof().evaluate(
            pos, current_bid=bid, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_HOLD

    def test_profit_zone_ratchets_up(self):
        buf = _buffer([8000.0 + i for i in range(60)])
        atr_v = atr(list(buf.candles), 14)
        level_zero = 8000.0
        bid = buf.last.bid_close  # far above entry, rising tail
        pos = _position(
            level_open=level_zero,
            level_zero=level_zero,
            level_follower=level_zero - 2.5 * atr_v,
        )
        decision = self._prof().evaluate(
            pos, current_bid=bid, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level > pos.level_follower
        assert decision.new_stop_level < bid

    def test_bid_between_margin_and_trigger_secures_the_midpoint(self):
        # Regression (CS.D.CHFJPY.CFD.IP): the bid held just above the MARGIN line
        # for many ticks then collapsed, yet the stop was never raised — anything
        # above the (thin) margin was classified PROFIT while the profit trailing
        # was still suppressed. That region is now its own zone, CLOSE_ZONESECURE,
        # and ``breakeven_half`` secures it at once.
        #
        # level_zero=8000, level_margin=8010 → profit trigger = 8020, so a bid at
        # 8015 is in the secure zone and the stop goes to the midpoint of the
        # break-even→margin band: 8000 + 0.5 × (8010 − 8000) = 8005.
        prof = get_close_profile(_settings(close_zonesecure="breakeven_half"))
        buf = _buffer([8000.0 + i * 0.5 for i in range(30)])  # ends ≈ 8014.5
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=7950.0,
        )
        decision = prof.evaluate(pos, current_bid=8015.0, buf=buf, is_close_hour=False)
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == pytest.approx(8005.0)

    def test_secure_zone_never_gives_back_a_tighter_follower(self):
        prof = get_close_profile(_settings(close_zonesecure="breakeven_half"))
        buf = _buffer([8000.0 + i * 0.5 for i in range(30)])
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=8008.0,  # already past the 8005 midpoint
        )
        decision = prof.evaluate(pos, current_bid=8015.0, buf=buf, is_close_hour=False)
        assert decision.action == ACTION_HOLD

    def test_bid_inside_the_band_moves_the_stop_under_the_market(self):
        # ``limitloose`` in the margin zone: the instant price clears break-even the
        # stop comes up to a double noise band under the live price, with no
        # confirmation streak. Here the bid sits inside the break-even→margin band
        # (8000 → 8010), so the margin-zone updater governs.
        prof = get_close_profile(_settings(close_zonemarge="limitloose"))
        # A rising tape that pulls back 1.0 every other candle, so the epic has a
        # measurable adverse-noise band and the cushion is twice that band.
        buf = _buffer([8000.0 + i * 0.5 - (1.0 if i % 2 else 0.0) for i in range(30)])
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=7950.0,
        )
        decision = prof.evaluate(pos, current_bid=8005.0, buf=buf, is_close_hour=False)
        noise = adverse_tick_noise(buf.bid_closes, 20, 2.0)
        assert noise > 0
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == pytest.approx(8005.0 - 2 * noise)

    def test_flat_tape_holds_instead_of_parking_the_stop_on_the_price(self):
        # No adverse noise and no broker minimum → no cushion. Parking the stop on
        # the live price would have the software backstop close at once, so hold.
        prof = get_close_profile(_settings(close_zonemarge="limitloose"))
        buf = _buffer([8000.0 + i * 0.2 for i in range(30)])  # monotone, no pull-back
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=7950.0,
        )
        decision = prof.evaluate(pos, current_bid=8005.0, buf=buf, is_close_hour=False)
        assert decision.action == ACTION_HOLD

    def test_buffer_is_sliced_at_the_open(self):
        # Regression (IX.D.HSTECH.FWM2.IP): the margin-zone lock armed on a
        # PRE-ENTRY rally. The live EpicBuffer is a rolling window fed continuously,
        # so it still holds candles recorded before the position opened, and every
        # updater that reads price levels against the open-frozen references would
        # judge them on history the position never traded. ``evaluate`` bounds the
        # buffer to the open instant before handing it to the zone updater.
        probe = _BufferProbe()
        prof = CloseZoneProfit(breakeven_band=probe)
        pre_entry = [8011.0 + i for i in range(10)]  # 09:00 → 09:09, before the open
        post_entry = [8004.0, 8005.0] * 10  # 09:10 onward, 20 candles
        buf = _buffer(pre_entry + post_entry)
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=7950.0,
            date=date(2024, 1, 1),
            time_open=time(9, 10),  # cuts the buffer at candle 10
        )
        prof.evaluate(pos, current_bid=8005.0, buf=buf, is_close_hour=False)
        assert len(probe.seen) == len(post_entry)
        opened_at = datetime(2024, 1, 1, 9, 10, tzinfo=UTC)
        assert all(c.timestamp >= opened_at for c in probe.seen)

    def test_buffer_is_not_sliced_without_an_open_time(self):
        # Companion to the regression above: a position with no persisted open
        # instant cannot be sliced, so the whole rolling window stays in scope.
        probe = _BufferProbe()
        prof = CloseZoneProfit(breakeven_band=probe)
        buf = _buffer([8004.0, 8005.0] * 15)
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=7950.0,
        )  # no date / time_open -> no slice
        prof.evaluate(pos, current_bid=8005.0, buf=buf, is_close_hour=False)
        assert len(probe.seen) == 30

    def test_bid_above_profit_trigger_enters_the_profit_zone(self):
        # Same open levels; a bid above the profit trigger (8020) is real profit →
        # the profit-trailing zone governs and ratchets the stop up above the
        # margin, not the flat secure-zone midpoint.
        prof = get_close_profile(_settings(close_zonesecure="breakeven_half"))
        buf = _buffer([8000.0 + i for i in range(60)])  # strong rising trend
        atr_v = atr(list(buf.candles), 14)
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=8000.0 - 2.5 * atr_v,
        )
        bid = buf.last.bid_close  # far above the 8020 trigger
        decision = prof.evaluate(pos, current_bid=bid, buf=buf, is_close_hour=False)
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level > 8010.0  # trailed above the margin
        assert decision.new_stop_level < bid


class TestCloseTriggers:
    def test_end_of_day_forces_close(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        decision = CloseZoneProfit.from_settings(_settings()).evaluate(
            _position(), current_bid=8030.0, buf=buf, is_close_hour=True
        )
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "end_of_day"

    def test_stop_backstop_closes(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8030.0, level_follower=8010.0)
        decision = CloseZoneProfit.from_settings(_settings()).evaluate(
            pos, current_bid=8005.0, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"

    def test_stop_backstop_fires_during_atr_warmup(self):
        # Regression (#9): fewer than atr_period candles -> atr()==0. The backstop
        # must still close a position whose bid has crossed the follower; the old
        # ordering ran the atr<=0 HOLD guard first and disabled it for ~15 min
        # after a restart.
        buf = _buffer([8000.0, 8000.0, 8000.0])  # 3 candles << atr_period(14)
        assert atr(list(buf.candles), 14) == 0.0
        pos = _position(level_open=8030.0, level_follower=8010.0)
        decision = CloseZoneProfit.from_settings(_settings()).evaluate(
            pos, current_bid=8005.0, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"


class TestTouchWatcher:
    """The backstop's touch watcher (pure rule in ``tests/test_stop_watch.py``).

    Here: the composer's seam — that a graze of the follower holds instead of
    closing, that the bounds are measured from the live candle, and that the
    watcher never defers a touch on a stop which locks nothing.
    """

    @staticmethod
    def _buf() -> EpicBuffer:
        """Rising in +3 / −1 steps, so the adverse-noise band is 1.5 points.

        Down-steps over the window are 1 every other candle → mean 0.5, σ 0.5 →
        ``mean + 2σ = 1.5``. The watch band is then ``0.5 × 1.5 = 0.75`` (tighter
        than the 2.0 broker gap and, at 20 points locked, than the 5.0 gain cap).
        """
        closes, value = [8000.0], 8000.0
        for i in range(40):
            value += 3.0 if i % 2 == 0 else -1.0
            closes.append(value)
        return _buffer(closes)

    def _decide(self, bid: float, *, follower: float = 8020.0, **profile_kw):
        buf = self._buf()
        assert adverse_tick_noise(buf.bid_closes, 20, 2.0) == pytest.approx(1.5)
        assert buf.last.bid_close > follower  # the last minute closed above the stop
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=follower,
        )
        profile = CloseZoneProfit.from_settings(_settings())
        for key, value in profile_kw.items():
            setattr(profile, key, value)
        return profile.evaluate(pos, current_bid=bid, buf=buf, is_close_hour=False)

    def test_graze_inside_the_band_holds(self):
        # 0.2 point under the follower, band 0.75, and the last minute closed above
        # it → the touch is watched, not executed. Nothing else is decided either.
        decision = self._decide(8019.8)
        assert decision.action == ACTION_HOLD
        assert decision.new_stop_level is None

    def test_deep_break_closes(self):
        # 1.5 points under the follower, past the 0.75 band → a real move.
        decision = self._decide(8018.5)
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"

    def test_touch_on_a_stop_locking_nothing_closes_at_once(self):
        # A follower 1 point past break-even locks less than one noise band (1.5):
        # there is no acquired gain to risk, so the touch closes as it always did.
        decision = self._decide(8000.9, follower=8001.0)
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"

    def test_touch_below_break_even_closes_at_once(self):
        decision = self._decide(7989.5, follower=7990.0)
        assert decision.action == ACTION_CLOSE

    def test_disabled_watcher_closes_on_the_first_touch(self):
        decision = self._decide(8019.8, touch_watch=TouchWatchParams(band_noise_k=0.0))
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"

    def test_a_minute_closing_beyond_the_follower_ends_the_watch(self):
        # Same graze depth, but the last completed candle closed UNDER the follower:
        # a graze does not survive a minute close.
        buf = self._buf()
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=8010.0,
            level_follower=buf.last.bid_close + 0.5,
        )
        decision = CloseZoneProfit.from_settings(_settings()).evaluate(
            pos, current_bid=buf.last.bid_close + 0.3, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_CLOSE
        assert decision.reason == "stop"

    def test_mirrors_for_a_sell(self):
        # Short: break-even 8000, follower 7980 (20 points locked), the close-out
        # offer rising back through it. Same band, mirrored.
        closes, value = [8000.0], 8000.0
        for i in range(40):
            value -= 3.0 if i % 2 == 0 else -1.0
            closes.append(value)
        buf = _buffer(closes)
        pos = _position(
            level_open=8000.0,
            level_zero=8000.0,
            level_margin=7990.0,
            level_follower=7980.0,
            direction="SELL",
        )
        profile = CloseZoneProfit.from_settings(_settings())
        spread = buf.last.spread
        # ``current_bid`` is the live bid; the close-out price of a short is one
        # spread above it, which is what the watcher compares to the follower.
        graze = profile.evaluate(
            pos, current_bid=7980.2 - spread, buf=buf, is_close_hour=False
        )
        assert graze.action == ACTION_HOLD
        broken = profile.evaluate(
            pos, current_bid=7981.5 - spread, buf=buf, is_close_hour=False
        )
        assert broken.action == ACTION_CLOSE


class TestGroupPrePass:
    """Portfolio pre-pass wiring for the group-aware ``smartgroup`` zone-1 updater.

    The pure group maths is covered in ``tests/test_smartgroup.py``; here we check
    the composer's seam: awareness flag, member extraction, plan delegation, and
    that a pre-resolved ``group_tighten`` becomes an ``UPDATE_STOP`` for an
    underwater position (and ``None`` holds).
    """

    def _smart(self):
        return get_close_profile(_settings(close_zonestart="smartgroup"))

    def test_hold_profile_is_not_group_aware(self):
        assert get_close_profile(_settings()).is_group_aware is False

    def test_smartgroup_profile_is_group_aware(self):
        assert self._smart().is_group_aware is True

    def test_group_member_none_when_not_group_aware(self):
        buf = _buffer([8000.0] * 20)
        pos = _position(id=1, level_follower=7990.0)
        assert get_close_profile(_settings()).group_member(pos, 7995.0, buf) is None

    def test_group_member_signs_a_sell(self):
        # Shorts join the same pot: the member is built with sign −1 and the
        # close-out OFFER (bid + spread), not the bid.
        buf = _buffer([8000.0] * 20, spread=0.5)
        pos = _position(id=1, direction="SELL", level_follower=8010.0)
        m = self._smart().group_member(pos, 7995.0, buf)
        assert m is not None
        assert m.sign == -1.0
        assert m.current_price == 7995.5

    def test_group_member_none_without_candle(self):
        empty = EpicBuffer(epic="TEST.EPIC", max_candles=10)
        pos = _position(id=1, level_follower=7990.0)
        assert self._smart().group_member(pos, 7995.0, empty) is None

    def test_group_member_populated_for_buy(self):
        buf = _buffer([8000.0] * 20)
        pos = _position(
            id=7,
            direction="BUY",
            level_open=8000.0,
            level_zero=8000.5,
            level_follower=7990.0,
            euro_per_point=10.0,
            min_stop_distance=0.3,
        )
        m = self._smart().group_member(pos, 7999.0, buf)
        assert m is not None
        assert m.position_id == 7
        assert m.euro_per_point == 10.0
        assert m.min_stop_distance == 0.3
        assert m.sign == 1.0
        assert m.current_price == 7999.0

    def test_group_member_carries_the_execution_haircut(self):
        # The exit never fills on the stop, so the member ships the distance the
        # book must value it short by: k × (spread + cushion), with the cushion
        # floored at IG's minimum distance exactly like the candidate's.
        buf = _buffer([8000.0] * 20, spread=0.5)
        pos = _position(
            id=7,
            level_open=8000.0,
            level_follower=7990.0,
            euro_per_point=10.0,
            min_stop_distance=2.0,
        )
        m = self._smart().group_member(pos, 7999.0, buf)
        assert m is not None
        expected = SmartGroupParams().exec_slip_k * (0.5 + max(m.noise, 2.0))
        assert m.exec_slip == pytest.approx(expected)
        assert m.exec_slip > 0

    def test_plan_group_empty_when_not_group_aware(self):
        assert get_close_profile(_settings()).plan_group([]) == {}

    def test_plan_group_tightens_the_whole_book(self):
        buf = _buffer([8000.0] * 20)
        prof = self._smart()
        winner = _position(
            id=1,
            level_open=100.0,
            level_zero=100.5,
            level_follower=110.0,
            euro_per_point=10.0,
            min_stop_distance=0.2,
        )
        loser = _position(
            id=2,
            level_open=50.0,
            level_zero=50.5,
            level_follower=30.0,
            euro_per_point=10.0,
            min_stop_distance=0.2,
        )
        members = [
            prof.group_member(winner, 111.0, buf),
            prof.group_member(loser, 49.0, buf),
        ]
        plan = prof.plan_group(members)
        # The winner (+110 € at its candidate) carries the loser (−12 €), so the
        # book is green and BOTH stops are raised onto their noise band.
        assert set(plan) == {1, 2}
        assert 110.0 < plan[1] < 111.0
        assert 30.0 < plan[2] < 49.0

    def test_evaluate_applies_group_tighten_underwater(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8030.0, level_zero=8030.0, level_follower=8000.0)
        decision = self._smart().evaluate(
            pos, current_bid=8020.0, buf=buf, is_close_hour=False, group_tighten=8015.0
        )
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == 8015.0

    def test_evaluate_holds_without_group_tighten(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8030.0, level_zero=8030.0, level_follower=8000.0)
        decision = self._smart().evaluate(
            pos, current_bid=8020.0, buf=buf, is_close_hour=False
        )
        assert decision.action == ACTION_HOLD

    def test_evaluate_applies_group_tighten_in_the_breakeven_band(self):
        # The group decision is book-wide: a position that has cleared break-even
        # is tightened too, even though ``smartgroup`` is selected in zone 1.
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8000.0, level_zero=8000.0, level_margin=8010.0)
        pos.level_follower = 8002.0
        decision = self._smart().evaluate(
            pos, current_bid=8005.0, buf=buf, is_close_hour=False, group_tighten=8004.0
        )
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == 8004.0

    def test_evaluate_applies_group_tighten_in_the_secure_zone(self):
        # Same rule between the margin line (8010) and the profit trigger (8020).
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8000.0, level_zero=8000.0, level_margin=8010.0)
        pos.level_follower = 8002.0
        decision = self._smart().evaluate(
            pos, current_bid=8015.0, buf=buf, is_close_hour=False, group_tighten=8012.0
        )
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == 8012.0

    def test_evaluate_applies_group_tighten_in_the_profit_zone(self):
        # Profit trigger = 2×8010 − 8000 = 8020, so a bid at 8030 is in zone 3 and
        # still takes the (tighter) group level, above the margin line.
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8000.0, level_zero=8000.0, level_margin=8010.0)
        pos.level_follower = 8005.0
        decision = self._smart().evaluate(
            pos, current_bid=8030.0, buf=buf, is_close_hour=False, group_tighten=8029.0
        )
        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == 8029.0

    def test_zone_proposal_wins_when_tighter_than_the_group_level(self):
        # The group level never loosens what a zone updater already secured.
        prof = CloseZoneProfit(underwater=SmartGroupStop(), trailing=_FixedStop(8028.0))
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8000.0, level_zero=8000.0, level_margin=8010.0)
        pos.level_follower = 8005.0
        decision = prof.evaluate(
            pos, current_bid=8030.0, buf=buf, is_close_hour=False, group_tighten=8025.0
        )
        assert decision.new_stop_level == 8028.0

    def test_group_level_is_ignored_by_a_non_group_profile(self):
        # ``hold`` in zone 1: the profile is not group-aware, so a stray group
        # level must not leak into the decision.
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=8030.0, level_zero=8030.0, level_follower=8000.0)
        decision = get_close_profile(_settings()).evaluate(
            pos, current_bid=8020.0, buf=buf, is_close_hour=False, group_tighten=8015.0
        )
        assert decision.action == ACTION_HOLD


class TestBasketGroupClose:
    """``CLOSE_ZONESTART=basket``: a whole-book close, applied in every zone."""

    @staticmethod
    def _basket():
        return get_close_profile(
            _settings(
                stop_strategy="stop_far",
                close_zonestart="basket",
                close_zoneprofit="basket",
            )
        )

    def test_is_group_aware_and_plans_no_stop(self):
        prof = self._basket()
        assert prof.is_group_aware
        assert prof.plan_group([]) == {}

    def test_member_carries_the_open_euro_risk(self):
        buf = _buffer([100.0] * 20, spread=0.5)
        pos = _position(
            id=7,
            direction="SELL",
            level_open=101.0,
            level_follower=110.0,
            euro_per_point=2.0,
            euro_stop=80.0,
        )

        member = self._basket().group_member(pos, 100.0, buf)

        assert member.euro_risk == 80.0
        assert member.sign == -1.0
        assert member.current_price == 100.5  # a short closes at the offer
        assert member.target_override is None

    def test_member_carries_the_manual_target(self):
        buf = _buffer([100.0] * 20, spread=0.5)
        pos = _position(
            id=7, level_open=99.0, euro_per_point=2.0, basket_target_euro=10
        )
        member = self._basket().group_member(pos, 100.0, buf)
        assert member.target_override == 10.0
        assert self._basket().has_basket_target
        assert member.noise == 0.0

    def test_explain_group_counts_the_banked_day(self):
        from src.exit.zones.base import DayBook

        buf = _buffer([100.0] * 20)
        pos = _position(id=1, level_open=100.0, euro_per_point=1.0, euro_stop=80.0)
        prof = self._basket()
        members = [prof.group_member(pos, 115.0, buf)]
        noon = datetime(2026, 10, 22, 10, 0, tzinfo=UTC)

        green = prof.explain_group(members, now=noon, day_book=DayBook())
        dragged = prof.explain_group(
            members, now=noon, day_book=DayBook(realized_euro=-20.0)
        )

        assert green.close_reason == "basket_win"
        assert dragged.close_reason is None

    def test_group_close_closes_in_any_zone(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        # Far into profit: without the group close the profit zone would hold.
        pos = _position(level_open=7900.0, level_zero=7900.0, level_follower=7800.0)

        decision = self._basket().evaluate(
            pos,
            current_bid=8039.0,
            buf=buf,
            is_close_hour=False,
            group_close="basket_win",
        )

        assert decision.action == ACTION_CLOSE
        assert decision.reason == "basket_win"

    def test_profit_zone_holds_without_a_group_close(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=7900.0, level_zero=7900.0, level_follower=7800.0)

        decision = self._basket().evaluate(
            pos, current_bid=8039.0, buf=buf, is_close_hour=False
        )

        assert decision.action == ACTION_HOLD


class TestBasketLock:
    """``CLOSE_ZONESTART=basketlock``: per-leg closes and stops from the pre-pass."""

    @staticmethod
    def _lock():
        return get_close_profile(
            _settings(
                stop_strategy="stop_far",
                close_zonestart="basketlock",
                close_zoneprofit="basket",
            )
        )

    def test_is_group_aware(self):
        assert self._lock().is_group_aware

    def test_member_carries_a_noise_band_and_an_execution_slip(self):
        # A choppy series: the adverse-tick band is what the tight stop steps back.
        buf = _buffer([100.0, 99.0] * 15, spread=0.5)
        pos = _position(
            id=7,
            level_open=101.0,
            level_follower=60.0,
            euro_per_point=2.0,
            euro_stop=80.0,
            min_stop_distance=0.2,
        )

        member = self._lock().group_member(pos, 99.0, buf)

        assert member.euro_risk == 80.0
        assert member.noise > 0.2
        # Half the follower→broker gap: one spread plus the cushion.
        assert member.exec_slip == pytest.approx(0.5 * (0.5 + member.noise))

    def test_explain_group_latches_the_bank_mode_from_the_day_book(self):
        from src.exit.zones.base import DayBook

        buf = _buffer([100.0, 99.0] * 15)
        pos = _position(
            id=1,
            level_open=100.0,
            level_follower=98.0,
            euro_per_point=1.0,
            euro_stop=80.0,
        )
        prof = self._lock()
        members = [prof.group_member(pos, 100.5, buf)]
        now = datetime(2026, 11, 20, 10, 30, tzinfo=UTC)

        report = prof.explain_group(
            members, now=now, day_book=DayBook.from_closes([("basket_bank", 30.0)])
        )

        assert report.phase == "bank"
        assert report.close_plan == {1: "basket_recover"}

    def test_group_tighten_moves_the_stop_in_the_underwater_zone(self):
        buf = _buffer([8000.0 - i for i in range(40)])
        pos = _position(level_open=8050.0, level_zero=8050.0, level_follower=7700.0)

        decision = self._lock().evaluate(
            pos,
            current_bid=7961.0,
            buf=buf,
            is_close_hour=False,
            group_tighten=7950.0,
        )

        assert decision.action == ACTION_UPDATE_STOP
        assert decision.new_stop_level == 7950.0

    def test_a_leg_close_closes_that_leg(self):
        buf = _buffer([8000.0 + i for i in range(40)])
        pos = _position(level_open=7900.0, level_zero=7900.0, level_follower=7800.0)

        decision = self._lock().evaluate(
            pos,
            current_bid=8039.0,
            buf=buf,
            is_close_hour=False,
            group_close="basket_bank",
        )

        assert decision.action == ACTION_CLOSE
        assert decision.reason == "basket_bank"


class TestBasketGuard:
    """``CLOSE_ZONESTART=basketguard``: what the limiter is told about a leg."""

    @staticmethod
    def _guard(**overrides):
        return get_close_profile(
            _settings(
                stop_strategy="stop_far",
                close_zonestart="basketguard",
                close_zoneprofit="basket",
                **overrides,
            )
        )

    @staticmethod
    def _leg(**overrides):
        # Opened at 10:02 Paris (09:02 UTC) on a winter day, stop 40 points away.
        base = {
            "id": 7,
            "date": date(2026, 12, 3),
            "time_open": time(9, 2),
            "direction": "BUY",
            "level_open": 100.0,
            "level_zero": 100.0,
            "level_loose": 59.5,
            "pip_spread": 0.5,
            "level_follower": 59.5,
            "euro_per_point": 2.0,
            "euro_stop": 80.0,
            "euro_min": -22.5,
            "euro_max": 4.0,
            "reason_open": "auto",
            "basket_guard": None,
            "basket_guard_stop": None,
        }
        base.update(overrides)
        return _position(**base)

    def test_is_group_aware_with_a_book_target(self):
        prof = self._guard()

        assert prof.is_group_aware
        assert prof.has_basket_target

    def test_member_carries_what_the_leg_is_judged_on(self):
        buf = _buffer([100.0, 99.0] * 15, spread=0.5)

        member = self._guard().group_member(self._leg(), 99.0, buf, trend=-0.02)

        assert member.open_stop_distance == pytest.approx(40.0)
        assert member.euro_min == -22.5
        assert member.euro_max == 4.0
        assert member.opened_at == datetime(2026, 12, 3, 9, 2, tzinfo=UTC)
        assert member.trend == -0.02
        assert member.guard is None
        # Still a ``basketlock`` member: the tight stop needs its noise band.
        assert member.noise > 0

    def test_member_carries_the_decision_already_taken(self):
        buf = _buffer([100.0, 99.0] * 15)

        leg = self._leg(basket_guard="stop", basket_guard_stop=87.5)

        member = self._guard().group_member(leg, 99.0, buf)

        assert member.guard == "stop"
        assert member.guard_stop == 87.5
        assert member.trend is None

    def test_an_adopted_position_is_never_judged(self):
        # Opened outside the bot: its stop is the user's, not eight ATR15.
        buf = _buffer([100.0, 99.0] * 15)
        prof = self._guard()
        adopted = self._leg(reason_open="adopted")
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

        member = prof.group_member(adopted, 90.0, buf, trend=-0.02)
        report = prof.explain_group([member], now=now)

        assert member.opened_at is None
        assert not prof.wants_trend(adopted, now)
        assert report.guard_marks == {}
        assert report.plan == {} and report.close_plan == {}

    def test_the_trend_is_wanted_only_for_a_leg_about_to_be_judged(self):
        prof = self._guard()
        before = datetime(2026, 12, 3, 11, 59, tzinfo=UTC)  # 12:59 Paris
        after = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)  # 13:00 Paris

        assert not prof.wants_trend(self._leg(), before)
        assert prof.wants_trend(self._leg(), after)
        assert not prof.wants_trend(self._leg(basket_guard="stop"), after)

    def test_the_switch_hour_is_read_from_the_settings(self):
        prof = self._guard(basket_guard_switch="14:00")
        at_13 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        at_14 = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)

        assert not prof.wants_trend(self._leg(), at_13)
        assert prof.wants_trend(self._leg(), at_14)

    def test_the_trend_lookup_is_the_instants_and_a_tolerance(self):
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

        recent, earlier, tolerance = self._guard().trend_lookup(now)

        assert recent == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
        assert earlier[0] == datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
        assert len(earlier) == 3
        assert tolerance == timedelta(minutes=30)
        assert self._guard().market_trend(102.0, 100.0) == pytest.approx(0.02)

    def test_other_profiles_read_no_trend(self):
        prof = TestBasketLock._lock()
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

        assert not prof.wants_trend(self._leg(), now)
        assert prof.trend_lookup(now) is None
        assert prof.market_trend(102.0, 100.0) is None

    def test_explain_group_judges_the_leg_at_the_switch_hour(self):
        buf = _buffer([100.0, 99.0] * 15)
        prof = self._guard()
        # −1 point now (−0.2 ATR), low −22.5 € = −11.25 points (−2.25 ATR).
        members = [prof.group_member(self._leg(), 99.0, buf)]
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

        report = prof.explain_group(members, now=now)

        assert report.guard_marks == {7: "stop"}
        # 0.25 ATR (1.25 points) under the low at 88.75.
        assert report.plan == {7: pytest.approx(87.5)}
        assert report.guard_stops == {7: pytest.approx(87.5)}

    def test_a_guard_close_closes_that_leg(self):
        buf = _buffer([8000.0 - i for i in range(40)])
        pos = _position(level_open=8050.0, level_zero=8050.0, level_follower=7700.0)

        decision = self._guard().evaluate(
            pos,
            current_bid=7961.0,
            buf=buf,
            is_close_hour=False,
            group_close="basket_guard",
        )

        assert decision.action == ACTION_CLOSE
        assert decision.reason == "basket_guard"
